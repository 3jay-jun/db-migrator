from __future__ import annotations

import json
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from queue import Queue
from typing import Any, Iterator

from db_migrator.adapters.base import SourceAdapter, TargetAdapter
from db_migrator.adapters.mysql import MySqlAdapterError
from db_migrator.adapters.postgres import PostgresAdapterError
from db_migrator.adapters.registry import AdapterRegistryError, DbmsAdapterRegistry, default_adapter_registry
from db_migrator.config.loader import ConfigLoadError, load_config
from db_migrator.config.models import AppConfig, ColumnTransformConfig, Dbms, ExistingTablePolicy, IndexApplyTiming, SourceConfig, SourceOnlyColumnAction, TableRunConfig
from db_migrator.connection import ResolvedAppConfig, TunnelError, TunnelFactory, TunnelManager
from db_migrator.core.cancellation import CancellationToken, check_cancellation
from db_migrator.core.checkpoint import CheckpointStore
from db_migrator.core.ddl_execution import DdlExecutionBlocked, execute_schema_ddl
from db_migrator.core.dml_migration import DmlRollbackError, build_resume_plan, build_retry_failed_plan, migrate_tables
from db_migrator.core.engine import MigrationEngine
from db_migrator.core.events import EventPublisher, MigrationEvent, QueueEventPublisher
from db_migrator.core.existing_table_policy import build_existing_table_execution_plan
from db_migrator.core.health import run_health_checks
from db_migrator.core.incremental import IncrementalRollbackError, migrate_incremental_tables
from db_migrator.core.indexes import execute_index_ddls, plan_index_migration
from db_migrator.core.foreign_keys import execute_foreign_key_ddls, generate_foreign_key_ddls
from db_migrator.core.manual_migration import export_manual_migration_files
from db_migrator.core.safety_guard import TargetSafetyGuard
from db_migrator.core.validation import ValidationEndpoint, ValidationMetadata, ValidationStatus, validate_tables
from db_migrator.core.validation_readers import SourceTargetValidationReader
from db_migrator.application.table_mapping import ColumnPlanTargetAdapter
from db_migrator.reports.dry_run import DryRunMetadata, build_dry_run_report, write_dry_run_report
from db_migrator.reports.execution_artifacts import load_data_sync_artifacts, load_execution_artifacts
from db_migrator.reports.final_report import write_validation_report
from db_migrator.reports.incremental_report import write_incremental_report
from db_migrator.reports.metadata import ReportEndpoint
from db_migrator.reports.output import ReportWriteError, report_run_directory
from db_migrator.schema.common_types import CommonType
from db_migrator.schema.models import SamplePosition, SchemaSnapshot, TableRef, TableSchema
from db_migrator.schema.object_checks import pending_schema_objects
from db_migrator.schema.schema_pair import SchemaPairPlan, SchemaPairResolver
from db_migrator.schema.snapshot_io import SchemaSnapshotLoadError, load_schema_snapshot_from_json
from db_migrator.schema.table_mapping import TableMappingError, TableMappingResolver, default_target_schema_name
from db_migrator.schema.table_selection import stable_order_columns
from db_migrator.schema.type_mapping import expected_target_column_type


@dataclass(frozen=True)
class CommandResult:
    command: str
    success: bool
    message: str
    job_id: str | None = None
    status: str | None = None
    output_dir: Path | None = None
    output_file: Path | None = None
    report_html: Path | None = None
    table_count: int | None = None
    warning_count: int | None = None
    rows_written: int | None = None
    rows_upserted: int | None = None
    events: tuple[MigrationEvent, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ColumnSelection:
    name: str
    source_type: str
    common_type: CommonType
    nullable: bool
    primary_key: bool


@dataclass(frozen=True)
class TableSelection:
    identifier: str
    schema: str
    table: str
    column_count: int
    estimated_rows: int | None
    has_primary_key: bool
    columns: tuple[ColumnSelection, ...] = ()


@dataclass(frozen=True)
class CommandRuntime:
    config: ResolvedAppConfig
    source: SourceAdapter | None = None
    target: TargetAdapter | None = None

    @property
    def original(self) -> AppConfig:
        return self.config.original

    @property
    def resolved(self) -> AppConfig:
        return self.config.resolved


class MigrationApplicationService:
    def __init__(self, registry: DbmsAdapterRegistry | None = None, tunnel_factory: TunnelFactory | None = None) -> None:
        self._registry = registry or default_adapter_registry()
        self._tunnel_manager = TunnelManager(tunnel_factory)

    def run_bootstrap(self, config: Path | None = None) -> CommandResult:
        try:
            app_config = load_config(config)
            event_queue: Queue[MigrationEvent] = Queue()
            result = MigrationEngine(QueueEventPublisher(event_queue)).run_dry_bootstrap(app_config)
            events = _drain_events(event_queue)
            return CommandResult(
                command="bootstrap",
                success=True,
                message=f"job_id={result.job_id} status={result.status}",
                job_id=result.job_id,
                status=result.status,
                events=events,
            )
        except _KNOWN_ERRORS as exc:
            return _failure("bootstrap", exc)

    def run_doctor(self, project_root: Path = Path(".")) -> CommandResult:
        report = run_health_checks(project_root.resolve())
        return CommandResult(
            command="doctor",
            success=report.ok,
            message="Health checks passed." if report.ok else "Health checks failed.",
            details={"checks": report.checks},
        )

    def run_test_source_connection(self, *, config: Path) -> CommandResult:
        try:
            with self._command_runtime(config, include_source=True, include_target=True) as runtime:
                assert runtime.source is not None
                connected = runtime.source.test_connection()
            return CommandResult(
                command="test-source",
                success=connected,
                message=_connection_test_message("Source", runtime, "source", connected),
            )
        except _KNOWN_ERRORS as exc:
            return _failure("test-source", exc)

    def run_test_target_connection(self, *, config: Path) -> CommandResult:
        try:
            with self._command_runtime(config, include_source=False, include_target=True) as runtime:
                assert runtime.target is not None
                connected = runtime.target.test_connection()
            return CommandResult(
                command="test-target",
                success=connected,
                message=_connection_test_message("Target", runtime, "target", connected),
            )
        except _KNOWN_ERRORS as exc:
            return _failure("test-target", exc)

    def run_scan_tables(self, *, config: Path, schema_file: Path | None = None) -> CommandResult:
        try:
            with self._command_runtime(config, include_source=True, include_target=False) as runtime:
                assert runtime.source is not None
                app_config = runtime.resolved
                original_config = runtime.original
                snapshot = self._load_snapshot(app_config.source.schema_name, runtime.source, schema_file, source_dbms=app_config.source.dbms)
                target_snapshot = self._load_target_snapshot(app_config, original_config, snapshot)
            tables = tuple(_table_selection(table) for table in snapshot.tables)
            target_tables = tuple(_table_selection(table) for table in target_snapshot.tables)
            return CommandResult(
                command="scan-tables",
                success=True,
                message=f"tables={len(tables)}",
                table_count=len(tables),
                details={"tables": tables, "target_tables": target_tables},
            )
        except _KNOWN_ERRORS as exc:
            return _failure("scan-tables", exc)

    def run_scan_target_tables(self, *, config: AppConfig, source_tables: tuple[TableRef, ...]) -> CommandResult:
        try:
            with self._tunnel_manager.open(config, include_source=False, include_target=True) as resolved:
                snapshot = self._scan_target_snapshot(resolved.resolved, resolved.original, source_tables)
            target_tables = tuple(_table_selection(table) for table in snapshot.tables)
            return CommandResult(
                command="scan-target-tables",
                success=True,
                message=f"target_tables={len(target_tables)}",
                table_count=len(target_tables),
                details={"target_tables": target_tables},
            )
        except _KNOWN_ERRORS as exc:
            return _failure("scan-target-tables", exc)

    def run_table_preview(
        self,
        *,
        config: Path,
        table_identifier: str,
        schema_file: Path | None = None,
        target_schema: str | None = None,
        target_table: str | None = None,
        column_mappings: dict[str, str] | None = None,
        type_overrides: dict[str, str] | None = None,
        source_only_actions: dict[str, SourceOnlyColumnAction] | None = None,
        sample_size: int = 30,
        cancellation: CancellationToken | None = None,
    ) -> CommandResult:
        try:
            with self._command_runtime(config, include_source=True, include_target=True) as runtime:
                check_cancellation(cancellation)
                assert runtime.source is not None
                app_config = runtime.resolved
                original_config = runtime.original
                source_snapshot = self._load_snapshot(app_config.source.schema_name, runtime.source, schema_file, source_dbms=app_config.source.dbms)
                check_cancellation(cancellation)
                preview_config = original_config.model_copy(deep=True)
                table_config = preview_config.tables.get(table_identifier, TableRunConfig())
                table_config.target_schema = target_schema or table_config.target_schema
                table_config.target_table = target_table or table_config.target_table
                _apply_preview_column_mappings(table_config, column_mappings or {}, type_overrides or {})
                table_config.source_only_columns = source_only_actions or table_config.source_only_columns
                preview_config.tables[table_identifier] = table_config
                selected_snapshot = _filter_snapshot(source_snapshot, {table_identifier})
                target_snapshot = self._load_target_snapshot(app_config, preview_config, selected_snapshot)
                check_cancellation(cancellation)
                schema_plan = self._resolve_schema_plan(preview_config, source_snapshot=selected_snapshot, target_snapshot=target_snapshot)
                if not schema_plan.pairs:
                    return CommandResult(command="table-preview", success=False, message=f"table not found: {table_identifier}")
                plan = schema_plan.pairs[0].column_plan
                read_columns = plan.read_columns or tuple(column.name for column in plan.source_table.columns if not column.is_generated)
                order_by = stable_order_columns(plan.source_table, read_columns)
                rows = plan.transform_rows(
                    runtime.source.sample_rows(plan.source_table.ref, read_columns, sample_size, order_by, SamplePosition.FIRST)
                )
                columns = plan.write_columns or tuple(rows[0].keys() if rows else ())
            check_cancellation(cancellation)
            return CommandResult(
                command="table-preview",
                success=True,
                message=f"preview_rows={len(rows)}",
                details={
                    "columns": columns,
                    "rows": rows,
                    "schema_origin": schema_plan.pairs[0].schema_origin.value,
                    "target_table": schema_plan.pairs[0].target_table.ref,
                },
            )
        except _KNOWN_ERRORS as exc:
            return _failure("table-preview", exc)

    def run_dry_run(
        self,
        *,
        config: Path | AppConfig | None = None,
        schema_file: Path | SchemaSnapshot | None = None,
        output_dir: Path | None = None,
        selected_tables: set[str] | None = None,
        cancellation: CancellationToken | None = None,
    ) -> CommandResult:
        command = "dry-run"
        try:
            check_cancellation(cancellation)
            with self._command_runtime(config, include_source=True, include_target=True) as runtime:
                assert runtime.source is not None
                app_config = runtime.resolved
                report_config = runtime.original
                check_cancellation(cancellation)
                snapshot = self._load_snapshot(app_config.source.schema_name, runtime.source, schema_file, source_dbms=app_config.source.dbms)
                check_cancellation(cancellation)
                snapshot = _filter_snapshot(snapshot, selected_tables)
                target_snapshot = self._load_target_snapshot(app_config, report_config, snapshot)
            check_cancellation(cancellation)
            schema_plan = self._resolve_schema_plan(report_config, source_snapshot=snapshot, target_snapshot=target_snapshot)
            policy = report_config.migration.existing_table_policy
            execution_plan = build_existing_table_execution_plan(
                schema_plan, policy, include_target_only_sync=selected_tables is None
            )
            target_snapshot = SchemaSnapshot(tables=tuple(
                pair.target_table if pair.target_exists else pair.column_plan.target_table for pair in schema_plan.pairs
            ))
            column_plans = schema_plan.column_plans
            if policy is ExistingTablePolicy.OVERWRITE:
                target_snapshot = execution_plan.ddl_snapshot
                column_plans = execution_plan.column_plans
            check_cancellation(cancellation)
            report = build_dry_run_report(
                target_snapshot,
                source_snapshot=schema_plan.source_snapshot,
                source_dbms=report_config.source.dbms,
                target_dbms=report_config.target.dbms,
                metadata=_dry_run_metadata(report_config),
                registry=self._registry,
                app_config=report_config,
                column_plans={_table_identifier(plan.source_table): plan for plan in column_plans.values()},
                schema_origins=_schema_origin_by_source_key(schema_plan),
                blocking_reasons=execution_plan.blocking_reasons,
            )
            check_cancellation(cancellation)
            output_root = output_dir or Path(report_config.report.output_dir)
            with report_run_directory(output_root, command) as run:
                report_dir = run.directory
                write_dry_run_report(report, report_dir, cancellation=cancellation)
                check_cancellation(cancellation)
            return CommandResult(
                command=command,
                success=True,
                message=f"dry_run_report={report_dir} tables={report.table_count} warnings={report.warning_count}",
                output_dir=report_dir,
                report_html=report_dir / "summary.html",
                table_count=report.table_count,
                warning_count=report.warning_count,
                details={"blocking_reasons": report.blocking_reasons, "report_run": run},
            )
        except _KNOWN_ERRORS + (ReportWriteError,) as exc:
            return _failure(command, exc)

    def run_apply_ddl(
        self,
        *,
        config: Path | AppConfig,
        schema_file: Path | SchemaSnapshot | None = None,
        output_file: Path | None = None,
        dry_run_report_path: Path | None = None,
        selected_tables: set[str] | None = None,
        event_publisher: EventPublisher | None = None,
        cancellation: CancellationToken | None = None,
    ) -> CommandResult:
        try:
            with self._command_runtime(config, include_source=True, include_target=True) as runtime:
                assert runtime.source is not None
                assert runtime.target is not None
                app_config = runtime.resolved
                safety_config = runtime.original
                snapshot = self._load_snapshot(app_config.source.schema_name, runtime.source, schema_file, source_dbms=app_config.source.dbms)
                snapshot = _filter_snapshot(snapshot, selected_tables)
                target_scan_snapshot = self._load_target_snapshot(app_config, safety_config, snapshot)
                schema_plan = self._resolve_schema_plan(safety_config, source_snapshot=snapshot, target_snapshot=target_scan_snapshot)
                execution_plan = build_existing_table_execution_plan(
                    schema_plan,
                    safety_config.migration.existing_table_policy,
                    include_target_only_sync=selected_tables is None,
                )
                resolved_output_file = output_file or Path(safety_config.report.output_dir) / "ddl-execution.json"
                summary = execute_schema_ddl(
                    config=safety_config,
                    snapshot=execution_plan.ddl_snapshot,
                    executor=runtime.target,
                    report_output_path=resolved_output_file,
                    registry=self._registry,
                    column_plans=execution_plan.column_plans,
                    execution_plan=execution_plan,
                    event_publisher=event_publisher,
                    dry_run_report_path=dry_run_report_path,
                    cancellation=cancellation,
                )
            failed_count = sum(1 for table in summary.tables if not table.success)
            return CommandResult(
                command="apply-ddl",
                success=failed_count == 0,
                message=f"ddl_execution_report={resolved_output_file} tables={len(summary.tables)} warnings={len(summary.warnings)} failed={failed_count}",
                output_file=resolved_output_file,
                table_count=len(summary.tables),
                warning_count=len(summary.warnings) + failed_count,
                details={"allowed": summary.allowed, "blocking_reasons": summary.blocking_reasons},
            )
        except _KNOWN_ERRORS as exc:
            return _failure("apply-ddl", exc)

    def run_apply_indexes(
        self,
        *,
        config: Path | AppConfig,
        schema_file: Path | SchemaSnapshot | None = None,
        output_file: Path | None = None,
        phase: IndexApplyTiming = IndexApplyTiming.POST_DATA,
        selected_tables: set[str] | None = None,
    ) -> CommandResult:
        try:
            with self._command_runtime(config, include_source=True, include_target=True) as runtime:
                assert runtime.source is not None
                assert runtime.target is not None
                app_config = runtime.resolved
                original_config = runtime.original
                snapshot = self._load_snapshot(app_config.source.schema_name, runtime.source, schema_file, source_dbms=app_config.source.dbms)
                snapshot = _filter_snapshot(snapshot, selected_tables)
                target_scan_snapshot = self._load_target_snapshot(app_config, original_config, snapshot)
                schema_plan = self._resolve_schema_plan(original_config, source_snapshot=snapshot, target_snapshot=target_scan_snapshot)
                pending = pending_schema_objects(schema_plan.expected_target_snapshot, target_scan_snapshot)
                resolved_output_file = output_file or Path(original_config.report.output_dir) / f"index-execution-{phase.value}.json"
                summary = execute_index_ddls(
                    config=original_config,
                    snapshot=pending,
                    executor=runtime.target,
                    phase=phase,
                    report_output_path=resolved_output_file,
                )
            failed_count = sum(1 for result in summary.indexes if not result.success)
            return CommandResult(
                command="apply-indexes",
                success=failed_count == 0,
                message=(
                    f"index_execution_report={resolved_output_file} phase={phase.value} "
                    f"indexes={len(summary.indexes)} failed={failed_count}"
                ),
                output_file=resolved_output_file,
                table_count=len({(result.schema, result.table) for result in summary.indexes}),
                warning_count=failed_count,
                details={"phase": phase.value, "decisions": summary.decisions, "indexes": summary.indexes},
            )
        except _KNOWN_ERRORS as exc:
            return _failure("apply-indexes", exc)

    def run_apply_foreign_keys(
        self,
        *,
        config: Path | AppConfig,
        schema_file: Path | SchemaSnapshot | None = None,
        output_file: Path | None = None,
        selected_tables: set[str] | None = None,
    ) -> CommandResult:
        try:
            with self._command_runtime(config, include_source=True, include_target=True) as runtime:
                assert runtime.source is not None
                assert runtime.target is not None
                app_config = runtime.resolved
                original_config = runtime.original
                snapshot = self._load_snapshot(app_config.source.schema_name, runtime.source, schema_file, source_dbms=app_config.source.dbms)
                snapshot = _filter_snapshot(snapshot, selected_tables)
                target_scan_snapshot = self._load_target_snapshot(app_config, original_config, snapshot)
                schema_plan = self._resolve_schema_plan(original_config, source_snapshot=snapshot, target_snapshot=target_scan_snapshot)
                pending = pending_schema_objects(schema_plan.expected_target_snapshot, target_scan_snapshot)
                foreign_key_ddls = (
                    generate_foreign_key_ddls(pending, target_dbms=original_config.target.dbms)
                    if original_config.migration.apply_foreign_keys
                    else ()
                )
                results = execute_foreign_key_ddls(ddls=foreign_key_ddls, executor=runtime.target)
                resolved_output_file = output_file or Path(original_config.report.output_dir) / "foreign-key-execution.json"
                _write_foreign_key_execution_report(foreign_key_ddls, results, resolved_output_file)
            failed_count = sum(1 for result in results if not result.success)
            return CommandResult(
                command="apply-foreign-keys",
                success=failed_count == 0,
                message=f"foreign_key_execution_report={resolved_output_file} foreign_keys={len(results)} failed={failed_count}",
                output_file=resolved_output_file,
                table_count=len({result.table for result in results}),
                warning_count=failed_count,
                details={"foreign_keys": results},
            )
        except _KNOWN_ERRORS + (ValueError, OSError) as exc:
            return _failure("apply-foreign-keys", exc)

    def run_generate_manual_ddl(
        self,
        *,
        config: Path,
        schema_file: Path | None = None,
        output_dir: Path | None = None,
        selected_tables: set[str] | None = None,
    ) -> CommandResult:
        try:
            with self._command_runtime(config, include_source=True, include_target=True) as runtime:
                assert runtime.source is not None
                app_config = runtime.resolved
                original_config = runtime.original
                snapshot = self._load_snapshot(app_config.source.schema_name, runtime.source, schema_file, source_dbms=app_config.source.dbms)
                snapshot = _filter_snapshot(snapshot, selected_tables)
                target_scan_snapshot = self._load_target_snapshot(app_config, original_config, snapshot)
            schema_plan = self._resolve_schema_plan(original_config, source_snapshot=snapshot, target_snapshot=target_scan_snapshot)
            generator = self._registry.create_ddl_generator(original_config.target.dbms)
            statements = tuple(generator.generate_create_table(table).ddl for table in schema_plan.target_snapshot.tables)
            sql = "\n\n".join(statements)
            resolved_output_dir = output_dir or Path(original_config.report.output_dir)
            output_file = resolved_output_dir / "manual-ddl.sql"
            output_file.parent.mkdir(parents=True, exist_ok=True)
            output_file.write_text(sql, encoding="utf-8")
            return CommandResult(
                command="generate-manual-ddl",
                success=True,
                message=f"manual_ddl={output_file} tables={len(statements)}",
                output_file=output_file,
                table_count=len(statements),
                details={"sql": sql},
            )
        except _KNOWN_ERRORS + (OSError,) as exc:
            return _failure("generate-manual-ddl", exc)

    def run_generate_manual_migration(
        self,
        *,
        config: Path,
        schema_file: Path | None = None,
        output_dir: Path | None = None,
        selected_tables: set[str] | None = None,
    ) -> CommandResult:
        try:
            with self._command_runtime(config, include_source=True, include_target=True) as runtime:
                assert runtime.source is not None
                app_config = runtime.resolved
                original_config = runtime.original
                snapshot = self._load_snapshot(app_config.source.schema_name, runtime.source, schema_file, source_dbms=app_config.source.dbms)
                snapshot = _filter_snapshot(snapshot, selected_tables)
                target_scan_snapshot = self._load_target_snapshot(app_config, original_config, snapshot)
                schema_plan = self._resolve_schema_plan(original_config, source_snapshot=snapshot, target_snapshot=target_scan_snapshot)
                generator = self._registry.create_ddl_generator(original_config.target.dbms)
                statements = tuple(generator.generate_create_table(table).ddl for table in schema_plan.target_snapshot.tables)
                ddl_sql = "\n\n".join(statements)
                resolved_output_dir = output_dir or Path(original_config.report.output_dir)
                export = export_manual_migration_files(
                    source=runtime.source,
                    source_tables=schema_plan.source_snapshot.tables,
                    target_tables=schema_plan.target_snapshot.tables,
                    target_dbms=original_config.target.dbms,
                    target_database=original_config.target.database,
                    migration_config=original_config.migration,
                    ddl_sql=ddl_sql,
                    output_dir=resolved_output_dir,
                    column_plans=schema_plan.column_plans,
                )
            return CommandResult(
                command="generate-manual-migration",
                success=True,
                message=(
                    f"manual_migration={export.ddl_file.parent} tables={len(export.tables)} "
                    f"rows_exported={export.rows_exported}"
                ),
                output_dir=export.ddl_file.parent,
                output_file=export.load_sql_file,
                table_count=len(export.tables),
                rows_written=export.rows_exported,
                details={"ddl_file": export.ddl_file, "load_sql_file": export.load_sql_file, "tables": export.tables},
            )
        except _KNOWN_ERRORS + (OSError, ValueError) as exc:
            return _failure("generate-manual-migration", exc)

    def run_migrate_data(
        self,
        *,
        config: Path | AppConfig,
        schema_file: Path | SchemaSnapshot | None = None,
        checkpoint_db: Path = Path("checkpoints/migration.sqlite"),
        event_publisher: EventPublisher,
        selected_tables: set[str] | None = None,
        output_dir: Path | None = None,
        dry_run_report_path: Path | None = None,
        cancellation: CancellationToken | None = None,
    ) -> CommandResult:
        return self._run_checkpointed_migration(
            command="migrate-data",
            config=config,
            schema_file=schema_file,
            checkpoint_db=checkpoint_db,
            event_publisher=event_publisher,
            retry_failed_only=None,
            selected_tables=selected_tables,
            output_dir=output_dir,
            dry_run_report_path=dry_run_report_path,
            cancellation=cancellation,
        )

    def run_resume(
        self,
        *,
        config: Path | AppConfig,
        schema_file: Path | SchemaSnapshot | None = None,
        checkpoint_db: Path = Path("checkpoints/migration.sqlite"),
        event_publisher: EventPublisher,
        selected_tables: set[str] | None = None,
        dry_run_report_path: Path | None = None,
        cancellation: CancellationToken | None = None,
    ) -> CommandResult:
        return self._run_checkpointed_migration(
            command="resume",
            config=config,
            schema_file=schema_file,
            checkpoint_db=checkpoint_db,
            event_publisher=event_publisher,
            retry_failed_only=False,
            selected_tables=selected_tables,
            dry_run_report_path=dry_run_report_path,
            cancellation=cancellation,
        )

    def run_retry_failed(
        self,
        *,
        config: Path | AppConfig,
        schema_file: Path | SchemaSnapshot | None = None,
        checkpoint_db: Path = Path("checkpoints/migration.sqlite"),
        event_publisher: EventPublisher,
        selected_tables: set[str] | None = None,
        dry_run_report_path: Path | None = None,
        cancellation: CancellationToken | None = None,
    ) -> CommandResult:
        return self._run_checkpointed_migration(
            command="retry-failed",
            config=config,
            schema_file=schema_file,
            checkpoint_db=checkpoint_db,
            event_publisher=event_publisher,
            retry_failed_only=True,
            selected_tables=selected_tables,
            dry_run_report_path=dry_run_report_path,
            cancellation=cancellation,
        )

    def run_validate(
        self,
        *,
        config: Path | AppConfig,
        schema_file: Path | SchemaSnapshot | None = None,
        output_dir: Path | None = None,
        selected_tables: set[str] | None = None,
    ) -> CommandResult:
        command = "validate"
        try:
            with self._command_runtime(config, include_source=True, include_target=True) as runtime:
                assert runtime.source is not None
                assert runtime.target is not None
                app_config = runtime.resolved
                original_config = runtime.original
                snapshot = self._load_snapshot(app_config.source.schema_name, runtime.source, schema_file, source_dbms=app_config.source.dbms)
                snapshot = _filter_snapshot(snapshot, selected_tables)
                actual_target_snapshot = self._load_target_snapshot(app_config, original_config, snapshot)
                schema_plan = self._resolve_schema_plan(original_config, source_snapshot=snapshot, target_snapshot=actual_target_snapshot)
                expected_structure = _expected_validation_snapshot(schema_plan.expected_target_snapshot, original_config)
                validation_target = _validation_target_snapshot(actual_target_snapshot, schema_plan, original_config)
                output_root = output_dir or Path(original_config.report.output_dir)
                report = validate_tables(
                    job_id=original_config.job.name,
                    tables=schema_plan.source_snapshot.tables,
                    reader=SourceTargetValidationReader(runtime.source, runtime.target, schema_plan.column_plans),
                    verification=original_config.verification,
                    metadata=_validation_metadata(original_config),
                    target_table_resolver=lambda table: schema_plan.column_plans[table].target_table.ref,
                    source_snapshot=expected_structure,
                    target_snapshot=validation_target,
                    execution_artifacts=load_execution_artifacts(output_root),
                    data_sync_artifacts=load_data_sync_artifacts(output_root),
                    range_batch_size=original_config.migration.batch_size,
                )
                with report_run_directory(output_root, command) as run:
                    report_dir = run.directory
                    write_validation_report(report, report_dir)
            return CommandResult(
                command=command,
                success=report.status == ValidationStatus.MATCHED,
                message=f"validation_report={report_dir} status={report.status} tables={len(report.tables)}",
                job_id=app_config.job.name,
                status=report.status,
                output_dir=report_dir,
                report_html=report_dir / "summary.html",
                table_count=len(report.tables),
            )
        except _KNOWN_ERRORS + (ReportWriteError,) as exc:
            return _failure(command, exc)

    def run_incremental(
        self,
        *,
        config: Path | AppConfig,
        schema_file: Path | SchemaSnapshot | None = None,
        output_dir: Path | None = None,
        selected_tables: set[str] | None = None,
        repair_watermark_gaps: bool = False,
        cancellation: CancellationToken | None = None,
    ) -> CommandResult:
        command = "migrate-incremental"
        try:
            with self._command_runtime(config, include_source=True, include_target=True) as runtime:
                assert runtime.source is not None
                assert runtime.target is not None
                app_config = runtime.resolved
                original_config = runtime.original
                if not original_config.incremental.enabled:
                    return CommandResult(
                        command=command,
                        success=False,
                        message="incremental.enabled must be true to run migrate-incremental.",
                    )
                resolver = TableMappingResolver(original_config)
                incremental_config = original_config.incremental.model_copy(update={"watermarks": resolver.incremental_watermarks()})
                snapshot = self._load_snapshot(app_config.source.schema_name, runtime.source, schema_file, source_dbms=app_config.source.dbms)
                snapshot = _filter_snapshot(snapshot, selected_tables)
                target_snapshot = self._load_target_snapshot(app_config, original_config, snapshot)
                schema_plan = self._resolve_schema_plan(original_config, source_snapshot=snapshot, target_snapshot=target_snapshot)
                column_plans = schema_plan.column_plans
                report = migrate_incremental_tables(
                    job_id=original_config.job.name,
                    tables=snapshot.tables,
                    source=runtime.source,
                    target=runtime.target,
                    migration_config=original_config.migration,
                    incremental_config=incremental_config,
                    column_plans=column_plans,
                    repair_watermark_gaps=repair_watermark_gaps,
                    cancellation=cancellation,
                )
                output_root = output_dir or Path(original_config.report.output_dir)
                with report_run_directory(output_root, command) as run:
                    report_dir = run.directory
                    write_incremental_report(report, report_dir)
            return CommandResult(
                command=command,
                success=report.status in {"completed", "skipped"},
                details={"tables": report.tables},
                message=(f"incremental_report={report_dir} status={report.status} tables={len(report.tables)} "
                         f"rows_upserted={report.rows_upserted} watermark_gaps={report.watermark_gaps}"),
                job_id=original_config.job.name,
                status=report.status,
                output_dir=report_dir,
                report_html=report_dir / "summary.html",
                table_count=len(report.tables),
                rows_upserted=report.rows_upserted,
            )
        except _KNOWN_ERRORS + (IncrementalRollbackError, ReportWriteError) as exc:
            return _failure(command, exc)

    def _run_checkpointed_migration(
        self,
        *,
        command: str,
        config: Path | AppConfig,
        schema_file: Path | SchemaSnapshot | None,
        checkpoint_db: Path,
        event_publisher: EventPublisher,
        retry_failed_only: bool | None,
        selected_tables: set[str] | None,
        output_dir: Path | None = None,
        dry_run_report_path: Path | None = None,
        cancellation: CancellationToken | None = None,
    ) -> CommandResult:
        try:
            with self._command_runtime(config, include_source=True, include_target=True) as runtime:
                assert runtime.source is not None
                assert runtime.target is not None
                app_config = runtime.resolved
                original_config = runtime.original
                checkpoint_store = CheckpointStore(checkpoint_db)
                snapshot = self._load_snapshot(app_config.source.schema_name, runtime.source, schema_file, source_dbms=app_config.source.dbms)
                snapshot = _filter_snapshot(snapshot, selected_tables)
                target_scan_snapshot = self._load_target_snapshot(app_config, original_config, snapshot)
                schema_plan = self._resolve_schema_plan(original_config, source_snapshot=snapshot, target_snapshot=target_scan_snapshot)
                execution_plan = build_existing_table_execution_plan(
                    schema_plan,
                    original_config.migration.existing_table_policy,
                )
                target = ColumnPlanTargetAdapter(runtime.target, execution_plan.column_plans, config=original_config)
                target_factory = None
                if original_config.migration.parallel_table_count > 1:
                    target_factory = lambda: ColumnPlanTargetAdapter(
                        self._registry.create_target(app_config.target),
                        execution_plan.column_plans,
                        config=original_config,
                    )
                resume_plan = None
                if retry_failed_only is not None:
                    resume_plan = (
                        build_retry_failed_plan(original_config.job.name, checkpoint_store)
                        if retry_failed_only
                        else build_resume_plan(original_config.job.name, execution_plan.dml_source_tables, checkpoint_store)
                    )
                if original_config.migration.existing_table_policy is ExistingTablePolicy.SYNC:
                    resume_tables = resume_plan.selected_tables if resume_plan is not None else None
                    table_count = len(execution_plan.dml_source_tables)
                    if resume_tables is not None:
                        table_count = len(set(resume_tables) & execution_plan.column_plans.keys())
                    decision = TargetSafetyGuard().evaluate_config(
                        original_config,
                        table_count=table_count,
                        destructive_table_count=table_count,
                        dry_run_report_path=dry_run_report_path,
                    )
                    if not decision.allowed:
                        reasons = ", ".join(decision.blocking_reasons)
                        return CommandResult(
                            command=command,
                            success=False,
                            status="blocked",
                            message=f"Sync data migration blocked by Safety Guard: {reasons}",
                            details={"blocking_reasons": decision.blocking_reasons},
                        )
                result = migrate_tables(
                    job_id=original_config.job.name,
                    tables=execution_plan.dml_source_tables,
                    source=runtime.source,
                    target=target,
                    checkpoint_store=checkpoint_store,
                    event_publisher=event_publisher,
                    migration_config=original_config.migration,
                    resume_plan=resume_plan,
                    column_plans=execution_plan.column_plans,
                    data_execution_report=(output_dir / "data-sync-execution.json") if output_dir is not None else None,
                    target_factory=target_factory,
                    cancellation=cancellation,
                )
            return CommandResult(
                command=command,
                success=result.status == "completed",
                details={"tables": result.tables},
                message=(
                    f"job_id={result.job_id} status={result.status} tables={len(result.tables)} "
                    f"rows_written={result.rows_written} checkpoint={checkpoint_db}"
                ),
                job_id=result.job_id,
                status=result.status,
                table_count=len(result.tables),
                rows_written=result.rows_written,
                output_file=checkpoint_db,
            )
        except _KNOWN_ERRORS + (DmlRollbackError,) as exc:
            return _failure(command, exc)

    def _load_snapshot(
        self,
        schema_name: str,
        source: SourceAdapter,
        schema_file: Path | SchemaSnapshot | None,
        *,
        source_dbms: Dbms,
    ) -> SchemaSnapshot:
        if isinstance(schema_file, SchemaSnapshot):
            return schema_file
        if schema_file is not None:
            return load_schema_snapshot_from_json(schema_file, source_dbms=source_dbms)
        return source.scan_schema(schema_name)

    def _load_target_snapshot(
        self, app_config: AppConfig, original_config: AppConfig, source_snapshot: SchemaSnapshot,
    ) -> SchemaSnapshot:
        return self._scan_target_snapshot(app_config, original_config, (table.ref for table in source_snapshot.tables))

    def _scan_target_snapshot(
        self, app_config: AppConfig, original_config: AppConfig, source_tables: Iterable[TableRef],
    ) -> SchemaSnapshot:
        mapper = TableMappingResolver(original_config)
        default_schema = default_target_schema_name(original_config)
        mapped_refs = {mapper.target_ref_for(ref) for ref in source_tables}
        target_schema_reader = self._registry.create_source(_target_schema_scan_config(app_config, original_config))
        try:
            default_snapshot = target_schema_reader.scan_schema(default_schema)
            tables = list(default_snapshot.tables)
            for schema in sorted({ref.schema for ref in mapped_refs} - {default_schema}):
                snapshot = target_schema_reader.scan_schema(schema)
                # Mappings authorize only the named tables outside the default sync scope.
                tables.extend(table for table in snapshot.tables if table.ref in mapped_refs)
            return SchemaSnapshot(tables=tuple(tables), non_table_objects=default_snapshot.non_table_objects)
        finally:
            _close_adapter(target_schema_reader)

    def _resolve_schema_plan(
        self,
        config: AppConfig,
        *,
        source_snapshot: SchemaSnapshot,
        target_snapshot: SchemaSnapshot | None,
    ) -> SchemaPairPlan:
        return SchemaPairResolver(config).resolve(
            source_snapshot=source_snapshot,
            target_snapshot=target_snapshot,
        )

    @contextmanager
    def _command_runtime(
        self,
        config_path: Path | AppConfig | None,
        *,
        include_source: bool,
        include_target: bool,
    ) -> Iterator[CommandRuntime]:
        app_config = config_path if isinstance(config_path, AppConfig) else load_config(config_path)
        source: SourceAdapter | None = None
        target: TargetAdapter | None = None
        with self._tunnel_manager.open(app_config, include_source=include_source, include_target=include_target) as resolved_config:
            try:
                if include_source:
                    source = self._registry.create_source(resolved_config.resolved.source)
                if include_target:
                    target = self._registry.create_target(resolved_config.resolved.target)
                yield CommandRuntime(config=resolved_config, source=source, target=target)
            finally:
                _close_adapter(source)
                _close_adapter(target)


_KNOWN_ERRORS = (
    TableMappingError,
    ConfigLoadError,
    SchemaSnapshotLoadError,
    PostgresAdapterError,
    MySqlAdapterError,
    AdapterRegistryError,
    DdlExecutionBlocked,
    TunnelError,
)


def _failure(command: str, exc: Exception) -> CommandResult:
    return CommandResult(command=command, success=False, message=str(exc))


def _connection_test_message(label: str, runtime: CommandRuntime, side: str, connected: bool) -> str:
    config = runtime.resolved.source if side == "source" else runtime.resolved.target
    original = runtime.original.source if side == "source" else runtime.original.target
    status = "succeeded" if connected else "failed"
    if original.tunnel.enabled:
        remote_host = original.tunnel.remote_host or original.host
        remote_port = original.tunnel.remote_port or original.port
        return (
            f"{label} connection {status}. "
            f"db_endpoint={remote_host}:{remote_port} "
            f"tunnel_local_endpoint={config.host}:{config.port}."
        )
    return f"{label} connection {status}. db_endpoint={config.host}:{config.port}."


def _close_adapter(adapter: object | None) -> None:
    close = getattr(adapter, "close", None)
    if callable(close):
        close()


def _filter_snapshot(snapshot: SchemaSnapshot, selected_tables: set[str] | None) -> SchemaSnapshot:
    if selected_tables is None:
        return snapshot
    return SchemaSnapshot(tables=tuple(table for table in snapshot.tables if _table_identifier(table) in selected_tables))


def _expected_validation_snapshot(snapshot: SchemaSnapshot, config: AppConfig) -> SchemaSnapshot:
    decisions = plan_index_migration(snapshot, config=config, target_dbms=config.target.dbms)
    retained_indexes = {
        (decision.schema, decision.table, decision.index)
        for decision in decisions if config.migration.apply_indexes and decision.timing != IndexApplyTiming.SKIP.value
    }
    tables = []
    for table in snapshot.tables:
        columns = []
        for column in table.columns:
            target_type = expected_target_column_type(config.target.dbms, column)
            columns.append(replace(column, source_type=target_type.source_type or column.source_type, common_type=target_type))
        tables.append(replace(
            table,
            columns=tuple(columns),
            indexes=tuple(index for index in table.indexes if (table.ref.schema, table.ref.name, index.name) in retained_indexes),
            foreign_keys=table.foreign_keys if config.migration.apply_foreign_keys else (),
        ))
    return replace(snapshot, tables=tuple(tables))


def _validation_target_snapshot(snapshot: SchemaSnapshot, plan: SchemaPairPlan, config: AppConfig) -> SchemaSnapshot:
    allowed_extras: dict[TableRef, set[str]] = {}
    for pair in plan.pairs:
        table_config = config.tables.get(_table_identifier(pair.source_table))
        if table_config is None or pair.create_column_plan is None:
            continue
        expected_names = {column.name for column in pair.create_column_plan.target_table.columns}
        allowed_extras[pair.target_table.ref] = {
            name for name, rule in table_config.columns.items()
            if name not in expected_names and (rule.skip or rule.null or rule.default is not None)
        }
    return replace(snapshot, tables=tuple(
        replace(table, columns=tuple(column for column in table.columns if column.name not in allowed_extras[table.ref]))
        if table.ref in allowed_extras else table
        for table in snapshot.tables
    ))


def _apply_preview_column_mappings(table_config: TableRunConfig, column_mappings: dict[str, str], type_overrides: dict[str, str]) -> None:
    for source_column, target_column in {**{column: column for column in type_overrides}, **column_mappings}.items():
        if not source_column or not target_column:
            continue
        existing = table_config.columns.get(target_column)
        target_type = type_overrides.get(source_column)
        table_config.columns[target_column] = (
            existing.model_copy(update={"source": source_column, "target_type": target_type or existing.target_type})
            if existing is not None
            else ColumnTransformConfig(source=source_column, target_type=target_type)
        )


def _schema_origin_by_source_key(schema_plan: SchemaPairPlan):
    return {_table_identifier(pair.source_table): pair.schema_origin for pair in schema_plan.pairs}


def _write_foreign_key_execution_report(foreign_key_ddls, results, output_file: Path) -> None:
    ddl_by_key = {(ddl.table, ddl.constraint_name): ddl.ddl for ddl in foreign_key_ddls}
    payload = {
        "foreign_keys": [
            {
                **asdict(result),
                "ddl": ddl_by_key.get((result.table, result.constraint_name)),
            }
            for result in results
        ]
    }
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _table_selection(table: TableSchema) -> TableSelection:
    primary_key_columns = set(table.primary_key.columns if table.primary_key is not None else ())
    return TableSelection(
        identifier=_table_identifier(table),
        schema=table.ref.schema,
        table=table.ref.name,
        column_count=len(table.columns),
        estimated_rows=table.estimated_rows,
        has_primary_key=table.primary_key is not None and bool(table.primary_key.columns),
        columns=tuple(
            ColumnSelection(
                name=column.name,
                source_type=column.source_type,
                common_type=column.common_type,
                nullable=column.nullable,
                primary_key=column.name in primary_key_columns,
            )
            for column in table.columns
        ),
    )


def _table_identifier(table: TableSchema) -> str:
    return f"{table.ref.schema}.{table.ref.name}"


def _drain_events(event_queue: Queue[MigrationEvent]) -> tuple[MigrationEvent, ...]:
    events: list[MigrationEvent] = []
    while not event_queue.empty():
        events.append(event_queue.get())
    return tuple(events)


def _dry_run_metadata(app_config: AppConfig) -> DryRunMetadata:
    return DryRunMetadata(
        generated_at=datetime.now(timezone.utc).isoformat(),
        source=ReportEndpoint(
            dbms=app_config.source.dbms.value,
            host=app_config.source.host,
            port=app_config.source.port,
            database=app_config.source.database,
            schema=app_config.source.schema_name,
        ),
        target=ReportEndpoint(
            dbms=app_config.target.dbms.value,
            host=app_config.target.host,
            port=app_config.target.port,
            database=app_config.target.database,
            schema=app_config.target.schema_name,
        ),
        migration_mode=app_config.migration.mode.value,
        existing_table_policy=app_config.migration.existing_table_policy.value,
    )


def _validation_metadata(app_config: AppConfig) -> ValidationMetadata:
    return ValidationMetadata(
        generated_at=datetime.now(timezone.utc).isoformat(),
        source=ValidationEndpoint(
            dbms=app_config.source.dbms.value,
            host=app_config.source.host,
            port=app_config.source.port,
            database=app_config.source.database,
            schema=app_config.source.schema_name,
        ),
        target=ValidationEndpoint(
            dbms=app_config.target.dbms.value,
            host=app_config.target.host,
            port=app_config.target.port,
            database=app_config.target.database,
            schema=app_config.target.schema_name,
        ),
        migration_mode=app_config.migration.mode.value,
        existing_table_policy=app_config.migration.existing_table_policy.value,
        checksum_sample_size=app_config.verification.checksum_sample_size,
        checksum_timezone=app_config.verification.checksum_timezone,
        checksum_datetime_precision=app_config.verification.checksum_datetime_precision,
    )


def _target_schema_scan_config(app_config: AppConfig, original_config: AppConfig | None = None) -> SourceConfig:
    metadata_config = original_config or app_config
    return SourceConfig(
        dbms=app_config.target.dbms,
        host=app_config.target.host,
        port=app_config.target.port,
        database=metadata_config.target.database,
        schema=default_target_schema_name(metadata_config),
        user=metadata_config.target.user,
        password=metadata_config.target.password,
    )
