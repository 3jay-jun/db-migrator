import gc
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from queue import Queue

import pytest

from db_migrator.adapters.mysql import ExecutionResult
from db_migrator.config.models import (
    AppConfig,
    ExistingTablePolicy,
    MigrationConfig,
    SafetyConfig,
    TargetConfig,
    TargetEnvironment,
    TableRunConfig,
)
from db_migrator.core.cancellation import CancellationToken
from db_migrator.core.ddl_execution import DdlExecutionBlocked, execute_schema_ddl
from db_migrator.core.events import EventType, QueueEventPublisher
from db_migrator.core.existing_table_policy import build_existing_table_execution_plan
from db_migrator.schema.column_plan import build_column_plan
from db_migrator.schema.common_types import CommonType, CommonTypeKind, TypePolicy
from db_migrator.schema.models import ColumnSchema, PrimaryKey, SchemaSnapshot, TableRef, TableSchema
from db_migrator.schema.schema_pair import ResolvedTablePair, SchemaOrigin, SchemaPairPlan
from db_migrator.schema.snapshot_io import load_schema_snapshot_from_json
from db_migrator.schema.type_mapping import mysql_type_to_common


class FakeDdlExecutor:
    def __init__(self, *, existing_tables: set[str] | None = None) -> None:
        self.existing_tables = existing_tables or set()
        self.executed_ddls: list[str] = []
        self.truncated_tables: list[str] = []
        self.dropped_tables: list[str] = []

    def table_exists(self, table_schema) -> bool:
        return table_schema.ref.name in self.existing_tables

    def execute_ddl(self, ddl: str) -> ExecutionResult:
        self.executed_ddls.append(ddl)
        return ExecutionResult(success=True, message="executed")

    def truncate_table(self, table_schema) -> ExecutionResult:
        self.truncated_tables.append(table_schema.ref.name)
        return ExecutionResult(success=True, message="truncated")

    def drop_table(self, table_schema) -> ExecutionResult:
        self.dropped_tables.append(table_schema.ref.name)
        return ExecutionResult(success=True, message="dropped")


def test_cancel_during_overwrite_finishes_the_current_table_before_stopping(tmp_path: Path) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    token = CancellationToken()

    class CancelAfterDrop(FakeDdlExecutor):
        def drop_table(self, table_schema: TableSchema) -> ExecutionResult:
            result = super().drop_table(table_schema)
            token.request()
            return result

    executor = CancelAfterDrop(existing_tables={table.ref.name for table in snapshot.tables})
    with pytest.raises(KeyboardInterrupt, match="Operation cancelled"):
        execute_schema_ddl(
            config=AppConfig(migration=MigrationConfig(existing_table_policy=ExistingTablePolicy.OVERWRITE)),
            snapshot=snapshot, executor=executor, report_output_path=tmp_path / "ddl.json", cancellation=token,
        )

    assert len(executor.dropped_tables) == len(executor.executed_ddls) == 1
    assert f".`{executor.dropped_tables[0]}`" in executor.executed_ddls[0]


def test_execute_schema_ddl_creates_missing_tables(tmp_path: Path) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    executor = FakeDdlExecutor()

    summary = execute_schema_ddl(
        config=AppConfig(),
        snapshot=snapshot,
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
    )

    assert summary.allowed is True
    assert len(executor.executed_ddls) == 2
    assert (tmp_path / "ddl-execution.json").exists()


def test_execute_schema_ddl_uses_target_database_for_generated_ddl(tmp_path: Path) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    executor = FakeDdlExecutor()

    execute_schema_ddl(
        config=AppConfig(target=TargetConfig(database="target_db")),
        snapshot=snapshot,
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
    )

    assert executor.executed_ddls
    assert all("CREATE TABLE `target_db`." in ddl for ddl in executor.executed_ddls)
    assert all("CREATE TABLE `public`." not in ddl for ddl in executor.executed_ddls)


def test_execute_schema_ddl_skips_existing_table_when_policy_is_skip(tmp_path: Path) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    executor = FakeDdlExecutor(existing_tables={"users"})

    summary = execute_schema_ddl(
        config=AppConfig(),
        snapshot=snapshot,
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
    )

    assert summary.tables[0].action == "skip"
    assert len(executor.executed_ddls) == 1


def test_execute_schema_ddl_append_creates_only_missing_target_tables(tmp_path: Path) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    executor = FakeDdlExecutor(existing_tables={"users"})

    summary = execute_schema_ddl(
        config=AppConfig(migration=MigrationConfig(existing_table_policy=ExistingTablePolicy.APPEND)),
        snapshot=snapshot,
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
    )

    assert summary.tables[0].action == "skip"
    assert "missing target tables" in summary.tables[0].message
    assert len(executor.executed_ddls) == 1
    assert "`orders`" in executor.executed_ddls[0]


def test_execute_schema_ddl_skips_existing_table_when_policy_is_sync(tmp_path: Path) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    executor = FakeDdlExecutor(existing_tables={"users"})

    summary = execute_schema_ddl(
        config=AppConfig(migration=MigrationConfig(existing_table_policy=ExistingTablePolicy.SYNC)),
        snapshot=snapshot,
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
    )

    assert summary.tables[0].action == "sync_existing"
    assert "CREATE skipped" in summary.tables[0].message
    assert len(executor.executed_ddls) == 1


def test_execute_schema_ddl_applies_sync_alter_candidates(tmp_path: Path) -> None:
    source_table = _table("public", "users", ("id", "email", "legacy_code"))
    target_table = _table("public", "users", ("id", "email"))
    config = AppConfig(
        migration=MigrationConfig(existing_table_policy=ExistingTablePolicy.SYNC),
        tables={
            "public.users": TableRunConfig.model_validate(
                {"source_only_columns": {"legacy_code": "add_to_target"}}
            )
        },
    )
    column_plan = build_column_plan(config=config, source_table=source_table, target_table=target_table)
    executor = FakeDdlExecutor(existing_tables={"users"})

    summary = execute_schema_ddl(
        config=config,
        snapshot=SchemaSnapshot(tables=(target_table,)),
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
        column_plans={source_table.ref: column_plan},
    )

    assert summary.tables[0].action == "sync_existing"
    assert summary.tables[1].action == "alter_table"
    assert executor.executed_ddls == ["ALTER TABLE `public`.`users` ADD COLUMN `legacy_code` longtext NOT NULL;"]


def test_overwrite_create_uses_column_plan_target_table_for_source_only_columns(tmp_path: Path) -> None:
    source_table = _table("public", "users", ("id", "email", "legacy_code"))
    existing_target_table = _table("target_db", "app_users", ("id", "email"))
    config = AppConfig(
        migration=MigrationConfig(existing_table_policy=ExistingTablePolicy.OVERWRITE),
        tables={"public.users": TableRunConfig.model_validate({"target_table": "app_users"})},
    )
    column_plan = build_column_plan(config=config, source_table=source_table, target_table=existing_target_table)
    execution_plan = build_existing_table_execution_plan(
        SchemaPairPlan(
            pairs=(
                ResolvedTablePair(
                    source_table=source_table,
                    target_table=existing_target_table,
                    schema_origin=SchemaOrigin.TARGET_EXISTING,
                    column_plan=column_plan,
                ),
            )
        ),
        ExistingTablePolicy.OVERWRITE,
    )
    executor = FakeDdlExecutor(existing_tables={"app_users"})

    summary = execute_schema_ddl(
        config=config,
        snapshot=execution_plan.ddl_snapshot,
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
        column_plans=execution_plan.column_plans,
        execution_plan=execution_plan,
    )

    assert summary.tables[0].action == "drop"
    assert summary.tables[1].action == "create"
    assert "`legacy_code` longtext NOT NULL" in executor.executed_ddls[0]


def test_overwrite_recreates_from_source_mapped_type_instead_of_stale_target_type(tmp_path: Path) -> None:
    source_table = TableSchema(
        ref=TableRef(schema="legacy", name="settings"),
        columns=(
            ColumnSchema(
                name="enabled",
                source_type="bit(1)",
                common_type=mysql_type_to_common("bit(1)"),
                nullable=False,
                default=None,
                is_generated=False,
                generation_expression=None,
                ordinal_position=1,
            ),
        ),
    )
    existing_target = TableSchema(
        ref=TableRef(schema="target_db", name="settings"),
        columns=(
            ColumnSchema(
                name="enabled",
                source_type="longtext",
                common_type=CommonType(CommonTypeKind.TEXT, TypePolicy.AUTO_CONVERT, source_type="longtext"),
                nullable=False,
                default=None,
                is_generated=False,
                generation_expression=None,
                ordinal_position=1,
            ),
        ),
    )
    config = AppConfig(migration=MigrationConfig(existing_table_policy=ExistingTablePolicy.OVERWRITE))
    existing_plan = build_column_plan(config=config, source_table=source_table, target_table=existing_target)
    create_plan = build_column_plan(config=config, source_table=source_table, target_table=source_table)
    execution_plan = build_existing_table_execution_plan(
        SchemaPairPlan(
            pairs=(
                ResolvedTablePair(
                    source_table=source_table,
                    target_table=existing_target,
                    schema_origin=SchemaOrigin.TARGET_EXISTING,
                    column_plan=existing_plan,
                    create_column_plan=create_plan,
                ),
            )
        ),
        ExistingTablePolicy.OVERWRITE,
    )
    executor = FakeDdlExecutor(existing_tables={"settings"})

    execute_schema_ddl(
        config=config,
        snapshot=execution_plan.ddl_snapshot,
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
        execution_plan=execution_plan,
    )

    assert "`enabled` tinyint(1) NOT NULL" in executor.executed_ddls[0]
    assert "longtext" not in executor.executed_ddls[0]


def test_execute_schema_ddl_publishes_live_table_progress(tmp_path: Path) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    events: Queue = Queue()

    execute_schema_ddl(
        config=AppConfig(),
        snapshot=snapshot,
        executor=FakeDdlExecutor(),
        report_output_path=tmp_path / "ddl-execution.json",
        event_publisher=QueueEventPublisher(events),
    )

    published = []
    while not events.empty():
        published.append(events.get_nowait())
    assert published[0].type is EventType.DDL_STARTED
    assert sum(event.type is EventType.DDL_TABLE_STARTED for event in published) == 2
    assert published[-1].type is EventType.DDL_COMPLETED
    assert published[-1].progress is not None
    assert published[-1].progress.completed_units == 2


def test_execute_schema_ddl_applies_configured_new_target_column_candidates(tmp_path: Path) -> None:
    source_table = _table("public", "users", ("id", "legacy_code"))
    target_table = _table("public", "users", ("id",))
    config = AppConfig(
        migration=MigrationConfig(existing_table_policy=ExistingTablePolicy.SYNC),
        tables={
            "public.users": TableRunConfig.model_validate(
                {"columns": {"legacy_id": {"source": "legacy_code"}}}
            )
        },
    )
    column_plan = build_column_plan(config=config, source_table=source_table, target_table=target_table)
    executor = FakeDdlExecutor(existing_tables={"users"})

    summary = execute_schema_ddl(
        config=config,
        snapshot=SchemaSnapshot(tables=(column_plan.target_table,)),
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
        column_plans={source_table.ref: column_plan},
    )

    assert summary.tables[1].action == "alter_table"
    assert executor.executed_ddls == ["ALTER TABLE `public`.`users` ADD COLUMN `legacy_id` longtext NOT NULL;"]


def test_execute_schema_ddl_applies_configured_target_column_rename(tmp_path: Path) -> None:
    source_table = _table("public", "users", ("id", "email"))
    target_table = _table("public", "users", ("id", "email"))
    config = AppConfig(
        migration=MigrationConfig(existing_table_policy=ExistingTablePolicy.SYNC),
        tables={
            "public.users": TableRunConfig.model_validate(
                {"columns": {"id_": {"source": "id"}}}
            )
        },
    )
    column_plan = build_column_plan(config=config, source_table=source_table, target_table=target_table)
    executor = FakeDdlExecutor(existing_tables={"users"})

    summary = execute_schema_ddl(
        config=config,
        snapshot=SchemaSnapshot(tables=(column_plan.target_table,)),
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
        column_plans={source_table.ref: column_plan},
    )

    assert summary.tables[1].action == "alter_table"
    assert executor.executed_ddls == ["ALTER TABLE `public`.`users` RENAME COLUMN `id` TO `id_`;"]


def test_execute_schema_ddl_applies_existing_target_column_type_change(tmp_path: Path) -> None:
    source_table = _typed_table("public", "users", {"email": ("character varying(320)", CommonTypeKind.STRING, 320)})
    target_table = _typed_table("public", "users", {"email": ("varchar(255)", CommonTypeKind.STRING, 255)})
    config = AppConfig(migration=MigrationConfig(existing_table_policy=ExistingTablePolicy.SYNC))
    column_plan = build_column_plan(config=config, source_table=source_table, target_table=target_table)
    executor = FakeDdlExecutor(existing_tables={"users"})

    summary = execute_schema_ddl(
        config=config,
        snapshot=SchemaSnapshot(tables=(column_plan.target_table,)),
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
        column_plans={source_table.ref: column_plan},
    )

    assert summary.tables[1].action == "alter_table"
    assert executor.executed_ddls == ["ALTER TABLE `public`.`users` MODIFY COLUMN `email` varchar(320) NOT NULL;"]


def test_execute_schema_ddl_skips_foreign_keys_when_policy_is_sync(tmp_path: Path) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    executor = FakeDdlExecutor(existing_tables={"users", "orders"})

    summary = execute_schema_ddl(
        config=AppConfig(
            migration=MigrationConfig(
                existing_table_policy=ExistingTablePolicy.SYNC,
                apply_foreign_keys=True,
            )
        ),
        snapshot=snapshot,
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
    )

    assert summary.foreign_keys == ()


def test_execute_schema_ddl_blocks_production_truncate_without_safety_approval(tmp_path: Path) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    config = AppConfig(
        target=TargetConfig(environment=TargetEnvironment.PRODUCTION),
        migration=MigrationConfig(existing_table_policy=ExistingTablePolicy.TRUNCATE_RELOAD),
    )

    with pytest.raises(DdlExecutionBlocked):
        execute_schema_ddl(
            config=config,
            snapshot=snapshot,
            executor=FakeDdlExecutor(existing_tables={"users", "orders"}),
            report_output_path=tmp_path / "ddl-execution.json",
        )


def test_execute_schema_ddl_truncates_existing_table_after_dry_run_requirement(tmp_path: Path) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    dry_run_report = tmp_path / "summary.json"
    dry_run_report.write_text("{}", encoding="utf-8")
    config = AppConfig(
        target=TargetConfig(environment=TargetEnvironment.PRODUCTION),
        safety=SafetyConfig(allow_destructive_on_production=True),
        migration=MigrationConfig(
            existing_table_policy=ExistingTablePolicy.TRUNCATE_RELOAD,
            dry_run_report_path=str(dry_run_report),
        ),
    )
    executor = FakeDdlExecutor(existing_tables={"users", "orders"})

    summary = execute_schema_ddl(
        config=config,
        snapshot=snapshot,
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
    )

    assert summary.allowed is True
    assert executor.truncated_tables == ["users", "orders"]


def test_execute_schema_ddl_overwrites_existing_table_and_writes_audit_log(tmp_path: Path) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    config = AppConfig(
        safety=SafetyConfig(allow_destructive_on_production=True),
        migration=MigrationConfig(existing_table_policy=ExistingTablePolicy.OVERWRITE),
    )
    executor = FakeDdlExecutor(existing_tables={"users"})
    audit_dir = tmp_path / "overwrite"
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        summary = execute_schema_ddl(
            config=config,
            snapshot=snapshot,
            executor=executor,
            report_output_path=audit_dir / "ddl-execution.json",
        )

        assert summary.allowed is True
        assert executor.dropped_tables == ["users"]
        assert len(executor.executed_ddls) == 2
        with closing(sqlite3.connect(audit_dir / "overwrite-audit.sqlite")) as connection:
            runs = connection.execute(
                "select job_id, status, table_count, finished_at is not null from overwrite_runs"
            ).fetchall()
            actions = connection.execute(
                "select source_table, action, status from overwrite_table_actions order by id"
            ).fetchall()
        assert runs == [("db-migration-job", "completed", 1, 1)]
        assert actions == [("users", "drop", "completed"), ("users", "create", "completed")]

        shutil.rmtree(audit_dir)
        assert not audit_dir.exists()
    finally:
        if gc_was_enabled:
            gc.enable()


def test_execute_schema_ddl_never_applies_foreign_keys_even_when_enabled(tmp_path: Path) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    config = AppConfig(
        migration=MigrationConfig(apply_foreign_keys=True),
    )
    executor = FakeDdlExecutor()

    summary = execute_schema_ddl(
        config=config,
        snapshot=snapshot,
        executor=executor,
        report_output_path=tmp_path / "ddl-execution.json",
    )

    assert summary.foreign_keys == ()
    assert len(executor.executed_ddls) == 2
    assert all("FOREIGN KEY" not in ddl for ddl in executor.executed_ddls)


def _table(schema: str, name: str, columns: tuple[str, ...]) -> TableSchema:
    return TableSchema(
        ref=TableRef(schema=schema, name=name),
        primary_key=PrimaryKey(columns=("id",)) if "id" in columns else None,
        columns=tuple(
            ColumnSchema(
                name=column,
                source_type="integer" if column == "id" else "text",
                common_type=CommonType(
                    kind=CommonTypeKind.INTEGER if column == "id" else CommonTypeKind.TEXT,
                    policy=TypePolicy.AUTO_CONVERT,
                ),
                nullable=False,
                default=None,
                is_generated=False,
                generation_expression=None,
                ordinal_position=index,
            )
            for index, column in enumerate(columns, start=1)
        ),
    )


def _typed_table(schema: str, name: str, columns: dict[str, tuple[str, CommonTypeKind, int | None]]) -> TableSchema:
    return TableSchema(
        ref=TableRef(schema=schema, name=name),
        primary_key=None,
        columns=tuple(
            ColumnSchema(
                name=column,
                source_type=source_type,
                common_type=CommonType(kind=kind, length=length, policy=TypePolicy.AUTO_CONVERT),
                nullable=False,
                default=None,
                is_generated=False,
                generation_expression=None,
                ordinal_position=index,
            )
            for index, (column, (source_type, kind, length)) in enumerate(columns.items(), start=1)
        ),
    )
