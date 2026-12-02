from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from db_migrator.adapters.mysql import ExecutionResult
from db_migrator.adapters.registry import DbmsAdapterRegistry, default_adapter_registry
from db_migrator.config.models import AppConfig
from db_migrator.core.cancellation import CancellationToken, check_cancellation
from db_migrator.core.existing_table_policy import (
    ExistingTableExecutionPlan,
    build_legacy_existing_table_execution_plan,
)
from db_migrator.core.events import EventLevel, EventPublisher, EventType, MigrationEvent, ProgressSnapshot
from db_migrator.core.overwrite_audit import OverwriteAuditStore
from db_migrator.core.safety_guard import TargetSafetyGuard
from db_migrator.schema.column_plan import ColumnPlan
from db_migrator.schema.models import SchemaSnapshot, TableRef, TableSchema


class TargetDdlExecutor(Protocol):
    def table_exists(self, table_schema: TableSchema) -> bool:
        """Return whether the target table already exists."""

    def execute_ddl(self, ddl: str) -> ExecutionResult:
        """Execute one DDL statement."""

    def truncate_table(self, table_schema: TableSchema) -> ExecutionResult:
        """Truncate one target table."""

    def drop_table(self, table_schema: TableSchema) -> ExecutionResult:
        """Drop one target table."""


@dataclass(frozen=True)
class DdlTableExecutionResult:
    schema: str
    table: str
    action: str
    success: bool
    message: str
    ddl: str | None = None


@dataclass(frozen=True)
class DdlExecutionSummary:
    allowed: bool
    blocking_reasons: tuple[str, ...]
    warnings: tuple[str, ...]
    tables: tuple[DdlTableExecutionResult, ...]
    foreign_keys: tuple[DdlTableExecutionResult, ...] = ()


class DdlExecutionBlocked(RuntimeError):
    def __init__(self, blocking_reasons: tuple[str, ...], *, safety_guard: bool = True) -> None:
        reason = "Safety Guard" if safety_guard else "preflight"
        super().__init__(f"DDL execution blocked by {reason}: {', '.join(blocking_reasons)}")
        self.blocking_reasons = blocking_reasons


def execute_schema_ddl(
    *,
    config: AppConfig,
    snapshot: SchemaSnapshot,
    executor: TargetDdlExecutor,
    report_output_path: Path,
    registry: DbmsAdapterRegistry | None = None,
    column_plans: dict[TableRef, ColumnPlan] | None = None,
    execution_plan: ExistingTableExecutionPlan | None = None,
    event_publisher: EventPublisher | None = None,
    dry_run_report_path: Path | None = None,
    cancellation: CancellationToken | None = None,
) -> DdlExecutionSummary:
    plan = execution_plan or _legacy_execution_plan(
        snapshot=snapshot,
        executor=executor,
        config=config,
        column_plans=column_plans,
    )
    guard_decision = TargetSafetyGuard().evaluate_config(
        config,
        table_count=len(plan.ddl_items),
        estimated_rows=sum(item.target_table.estimated_rows or 0 for item in plan.ddl_items),
        destructive_table_count=plan.destructive_table_count,
        dry_run_report_path=dry_run_report_path,
    )

    blocking_reasons = guard_decision.blocking_reasons + plan.blocking_reasons
    create_ddls: dict[int, str] = {}
    if not blocking_reasons:
        adapter_registry = registry or default_adapter_registry()
        legacy_target_database = config.target.database if execution_plan is None else None
        generator = adapter_registry.create_ddl_generator(config.target.dbms, target_database=legacy_target_database)
        for index, item in enumerate(plan.ddl_items):
            if item.action in {"create", "overwrite"}:
                table = item.target_table
                try:
                    ddl = generator.generate_create_table(table).ddl
                except (TypeError, ValueError) as exc:
                    blocking_reasons += (f"Cannot generate CREATE for {table.ref.schema}.{table.ref.name}: {exc}",)
                    continue
                if not ddl.strip():
                    blocking_reasons += (f"Empty CREATE statement for {table.ref.schema}.{table.ref.name}.",)
                    continue
                create_ddls[index] = ddl

    if blocking_reasons:
        summary = DdlExecutionSummary(
            allowed=False,
            blocking_reasons=blocking_reasons,
            warnings=guard_decision.warnings,
            tables=(),
        )
        write_ddl_execution_summary(summary, report_output_path)
        raise DdlExecutionBlocked(blocking_reasons, safety_guard=not guard_decision.allowed)

    _publish_ddl_event(
        event_publisher,
        job_id=config.job.name,
        event_type=EventType.DDL_STARTED,
        message=f"DDL phase started. tables={len(plan.ddl_items)}",
        completed=0,
        total=len(plan.ddl_items),
    )
    audit_store = (
        OverwriteAuditStore(report_output_path.with_name("overwrite-audit.sqlite"))
        if plan.overwrite_candidates
        else None
    )
    audit_run_id = audit_store.start_run(config=config, table_count=len(plan.overwrite_candidates)) if audit_store is not None else None
    table_results = []
    try:
        for index, item in enumerate(plan.ddl_items):
            # Complete each table's DDL sequence before processing a cancellation request.
            check_cancellation(cancellation)
            table = item.target_table
            _publish_ddl_event(
                event_publisher,
                job_id=config.job.name,
                event_type=EventType.DDL_TABLE_STARTED,
                message=f"DDL {item.action} started for {table.ref.schema}.{table.ref.name}.",
                completed=index,
                total=len(plan.ddl_items),
                table=table.ref.name,
            )
            if item.action == "skip":
                table_results.append(_skipped_table_result(table, item.message))
                continue

            if item.action == "blocked":
                table_results.append(
                    DdlTableExecutionResult(
                        schema=table.ref.schema,
                        table=table.ref.name,
                        action="blocked",
                        success=False,
                        message=item.message,
                    )
                )
                continue

            if item.action == "drop_target_only":
                drop_result = executor.drop_table(table)
                table_results.append(
                    DdlTableExecutionResult(
                        schema=table.ref.schema,
                        table=table.ref.name,
                        action="drop_target_only",
                        success=drop_result.success,
                        message=drop_result.message,
                    )
                )
                continue

            if item.action == "sync_existing":
                table_results.append(
                    DdlTableExecutionResult(
                        schema=table.ref.schema,
                        table=table.ref.name,
                        action="sync_existing",
                        success=True,
                        message=item.message,
                    )
                )
                for ddl in _sync_alter_candidates(table, column_plans or plan.column_plans):
                    execution_result = executor.execute_ddl(ddl)
                    table_results.append(
                        DdlTableExecutionResult(
                            schema=table.ref.schema,
                            table=table.ref.name,
                            action="alter_table",
                            success=execution_result.success,
                            message=execution_result.message,
                            ddl=ddl,
                        )
                    )
                continue

            if item.action == "truncate":
                truncate_result = executor.truncate_table(table)
                table_results.append(
                    DdlTableExecutionResult(
                        schema=table.ref.schema,
                        table=table.ref.name,
                        action="truncate",
                        success=truncate_result.success,
                        message=truncate_result.message,
                    )
                )
                continue

            if item.action == "overwrite":
                drop_result = executor.drop_table(table)
                _record_overwrite_action(audit_store, audit_run_id, table=table, action="drop", result=drop_result)
                table_results.append(
                    DdlTableExecutionResult(
                        schema=table.ref.schema,
                        table=table.ref.name,
                        action="drop",
                        success=drop_result.success,
                        message=drop_result.message,
                    )
                )
                if not drop_result.success:
                    continue

            ddl = create_ddls[index]
            execution_result = executor.execute_ddl(ddl)
            if item.action == "overwrite":
                _record_overwrite_action(
                    audit_store,
                    audit_run_id,
                    table=table,
                    action="create",
                    result=execution_result,
                    ddl=ddl,
                )
            table_results.append(
                DdlTableExecutionResult(
                    schema=table.ref.schema,
                    table=table.ref.name,
                    action="create",
                    success=execution_result.success,
                    message=execution_result.message,
                    ddl=ddl,
                )
            )
    except KeyboardInterrupt:
        if audit_store is not None and audit_run_id is not None:
            audit_store.finish_run(audit_run_id, status="cancelled", message="DDL execution cancelled by user.")
        raise
    except Exception as exc:
        if audit_store is not None and audit_run_id is not None:
            audit_store.finish_run(audit_run_id, status="failed", message=str(exc))
        raise

    summary = DdlExecutionSummary(
        allowed=True,
        blocking_reasons=(),
        warnings=guard_decision.warnings,
        tables=tuple(table_results),
        foreign_keys=(),
    )
    write_ddl_execution_summary(summary, report_output_path)
    if audit_store is not None and audit_run_id is not None:
        status = "completed" if all(table.success for table in summary.tables) else "failed"
        audit_store.finish_run(audit_run_id, status=status)
    _publish_ddl_event(
        event_publisher,
        job_id=config.job.name,
        event_type=EventType.DDL_COMPLETED,
        message=f"DDL phase completed. tables={len(plan.ddl_items)}",
        completed=len(plan.ddl_items),
        total=len(plan.ddl_items),
    )
    return summary


def _publish_ddl_event(
    publisher: EventPublisher | None,
    *,
    job_id: str,
    event_type: EventType,
    message: str,
    completed: int,
    total: int,
    table: str | None = None,
) -> None:
    if publisher is None:
        return
    publisher.publish(
        MigrationEvent(
            job_id=job_id,
            level=EventLevel.INFO,
            type=event_type,
            message=message,
            table=table,
            progress=ProgressSnapshot(completed_units=completed, total_units=total, current_unit=table),
        )
    )


def write_ddl_execution_summary(summary: DdlExecutionSummary, report_output_path: Path) -> None:
    report_output_path.parent.mkdir(parents=True, exist_ok=True)
    report_output_path.write_text(
        json.dumps(asdict(summary), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _legacy_execution_plan(
    *,
    snapshot: SchemaSnapshot,
    executor: TargetDdlExecutor,
    config: AppConfig,
    column_plans: dict[TableRef, ColumnPlan] | None,
) -> ExistingTableExecutionPlan:
    target_exists = {table.ref: executor.table_exists(table) for table in snapshot.tables}
    return build_legacy_existing_table_execution_plan(
        tables=snapshot.tables,
        policy=config.migration.existing_table_policy,
        target_exists=target_exists,
        column_plans=column_plans,
    )


def _skipped_table_result(table: TableSchema, message: str) -> DdlTableExecutionResult:
    return DdlTableExecutionResult(
        schema=table.ref.schema,
        table=table.ref.name,
        action="skip",
        success=True,
        message=message,
    )


def _record_overwrite_action(
    audit_store: OverwriteAuditStore | None,
    audit_run_id: int | None,
    *,
    table: TableSchema,
    action: str,
    result: ExecutionResult,
    ddl: str | None = None,
) -> None:
    if audit_store is None or audit_run_id is None:
        return
    audit_store.record_table_action(
        audit_run_id,
        table=table,
        action=action,
        status="completed" if result.success else "failed",
        message=result.message,
        ddl=ddl,
    )


def _sync_alter_candidates(table: TableSchema, column_plans: dict[TableRef, ColumnPlan] | None) -> tuple[str, ...]:
    if not column_plans:
        return ()
    for plan in column_plans.values():
        if plan.target_table.ref == table.ref:
            return plan.rename_column_ddls + plan.type_change_ddls + plan.add_column_ddls + tuple(item.alter_table_ddl for item in plan.source_only_columns if item.alter_table_ddl)
    return ()
