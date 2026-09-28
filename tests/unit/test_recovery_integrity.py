"""Fault injection at transaction boundaries: assert stored rows, not just calls."""
from dataclasses import replace
from pathlib import Path
from queue import Queue
import sqlite3
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from db_migrator.adapters.mysql import MySqlTargetAdapter
from db_migrator.adapters.postgres import PostgresTargetAdapter
from db_migrator.application.service import MigrationApplicationService
from db_migrator.application.table_mapping import ColumnPlanTargetAdapter, TargetMappingAdapter
from db_migrator.config.models import ExistingTablePolicy, IncrementalConfig, MigrationConfig, WatermarkConfig
from db_migrator.core.checkpoint import CheckpointStore
from db_migrator.core.dml_migration import DmlMigrationResult, TableMigrationResult, build_resume_plan, build_retry_failed_plan, migrate_tables
from db_migrator.core.events import QueueEventPublisher
from db_migrator.core.incremental import IncrementalMigrationReport, IncrementalTableResult, migrate_incremental_tables
from db_migrator.schema.models import ReadCursor, RowBatch, WriteResult
from db_migrator.schema.snapshot_io import load_schema_snapshot_from_json
from test_application_service import FakeRegistry, _write_config
from test_dml_migration import FakeSourceReader, FakeTargetWriter
from test_incremental import FakeIncrementalSource


class TransactionalTarget(FakeTargetWriter):
    def __init__(self, fail_id=None, fail_mode="raise", commit_error=False):
        super().__init__()
        self.pending = []
        self.persisted = []
        self.fail_id = fail_id
        self.fail_mode = fail_mode
        self.commit_error = commit_error
        self.rollbacks = 0

    def write_batch(self, table_schema, rows):
        # Simulate a driver that partially executes a batch before failing.
        for row in rows:
            self.pending.append((table_schema.ref.name, row["id"]))
            if row["id"] == self.fail_id:
                if self.fail_mode == "return":
                    return WriteResult(success=False, rows_written=0, message="injected write failure")
                if self.fail_mode == "cancel":
                    raise KeyboardInterrupt
                raise RuntimeError("injected write failure")
        return WriteResult(success=True, rows_written=len(rows), message="ok")

    def upsert_batch(self, table_schema, rows, keys):
        return self.write_batch(table_schema, rows)

    def commit(self):
        self.persisted.extend(self.pending)
        self.pending.clear()
        self.commit_count += 1
        if self.commit_error:
            raise RuntimeError("commit acknowledgement lost")

    def rollback(self):
        self.pending.clear()
        self.rollbacks += 1


@pytest.fixture
def tables():
    return load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json")).tables


def run_full(tmp_path, tables, target, source=None, store=None, config=None, plan=None):
    return migrate_tables(
        job_id="job", tables=tables,
        source=source or FakeSourceReader({t.ref.name: [{"id": 1}, {"id": 2}, {"id": 3}] for t in tables}),
        target=target, checkpoint_store=store or CheckpointStore(tmp_path / "cp.sqlite"),
        event_publisher=QueueEventPublisher(Queue()),
        migration_config=config or MigrationConfig(batch_size=1, commit_interval=2), resume_plan=plan,
    )


@pytest.mark.parametrize("mode", ["raise", "return", "cancel"])
@pytest.mark.parametrize("fail_id, expected_offset", [(2, 0), (4, 2)])
def test_failure_or_cancel_replays_every_uncommitted_row(tmp_path, tables, mode, fail_id, expected_offset):
    users = (tables[0],)
    source = FakeSourceReader({"users": [{"id": i} for i in range(1, 6)]})
    target = TransactionalTarget(fail_id=fail_id, fail_mode=mode)
    store = CheckpointStore(tmp_path / "cp.sqlite")
    result = run_full(tmp_path, users, target, source, store)
    assert result.rows_written == expected_offset
    assert target.pending == []
    assert target.rollbacks == 1
    cp = store.latest_checkpoint_for_table("job", users[0].ref)
    assert cp.next_offset == expected_offset
    assert cp.last_key_values == ((expected_offset,) if expected_offset else ())
    target.fail_id = None
    resumed = run_full(tmp_path, users, target, source, store,
                       plan=build_resume_plan("job", users, store))
    assert resumed.tables[0].status == "completed"
    assert target.persisted == [("users", i) for i in range(1, 6)]


def test_failed_table_cannot_leak_writes_into_next_table(tmp_path, tables):
    target = TransactionalTarget(fail_id=2)
    source = FakeSourceReader({"users": [{"id": 1}, {"id": 2}], "orders": [{"id": 10}]})
    result = run_full(tmp_path, tables, target, source)
    assert [t.status for t in result.tables] == ["failed", "completed"]
    assert target.persisted == [("orders", 10)]
    assert result.rows_written == 1


def test_cancellation_stops_following_tables(tmp_path, tables):
    target = TransactionalTarget(fail_id=2, fail_mode="cancel")
    result = run_full(tmp_path, tables, target)
    assert [t.status for t in result.tables] == ["cancelled"]
    assert target.persisted == []


@pytest.mark.parametrize("mode", ["commit", "checkpoint", "checkpoint_and_marker"])
@pytest.mark.parametrize("replay", ["fresh", "resume", "retry"])
def test_ambiguous_commit_is_not_replayed(tmp_path, tables, monkeypatch, mode, replay):
    users = (tables[0],)
    store = CheckpointStore(tmp_path / "cp.sqlite")
    target = TransactionalTarget(commit_error=mode == "commit")
    if mode != "commit":
        def fail(*args):
            raise OSError("checkpoint unavailable")
        monkeypatch.setattr(store, "save_batches_success", fail)
        if mode == "checkpoint_and_marker":
            monkeypatch.setattr(store, "save_checkpoint_failure_after_commit", fail)
    result = run_full(tmp_path, users, target, store=store)
    assert result.tables[0].status == "recovery_required"
    assert store.latest_checkpoint_for_table("job", users[0].ref).status in {"commit_pending", "checkpoint_failed_after_commit"}
    plan = None
    if replay == "resume":
        plan = build_resume_plan("job", users, store)
    elif replay == "retry":
        plan = build_retry_failed_plan("job", store)
    clean_target = TransactionalTarget()
    result = run_full(tmp_path, users, clean_target, store=store, plan=plan)
    assert result.tables[0].status == "blocked"
    assert clean_target.persisted == []
    assert clean_target.pending == []


def test_intent_failure_prevents_target_commit(tmp_path, tables, monkeypatch):
    store = CheckpointStore(tmp_path / "cp.sqlite")
    def fail(*args):
        raise OSError("intent unavailable")
    monkeypatch.setattr(store, "save_commit_pending", fail)
    target = TransactionalTarget()
    result = run_full(tmp_path, (tables[0],), target, store=store)
    assert result.tables[0].status == "failed"
    assert target.commit_count == 0
    assert target.pending == []


def test_checkpoint_publication_is_atomic(tmp_path, tables):
    path = tmp_path / "cp.sqlite"
    store = CheckpointStore(path)
    batches = tuple(FakeSourceReader({"users": [{"id": 1}, {"id": 2}]}).read_rows(
        tables[0].ref, ("id",), ReadCursor.offset_cursor(), 1, ("id",)))
    store.save_commit_pending("job", batches[0])
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON batch_checkpoints
            WHEN NEW.status = 'completed' AND NEW.batch_number = 2
            BEGIN SELECT RAISE(ABORT, 'injected checkpoint failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        store.save_batches_success("job", batches)
    assert [c.status for c in store.list_checkpoints("job")] == ["commit_pending"]


@pytest.mark.parametrize("retry", [False, True])
def test_sync_partial_resume_never_deletes_existing_rows(tmp_path, tables, retry):
    users = (tables[0],)
    store = CheckpointStore(tmp_path / "cp.sqlite")
    batch = RowBatch(table=users[0].ref, rows=({"id": 1},), batch_number=1,
                     start_offset=0, next_cursor=ReadCursor.offset_cursor(1))
    if retry:
        store.save_batch_failure("job", replace(batch, start_offset=1), "failure")
        plan = build_retry_failed_plan("job", store)
    else:
        store.save_batch_success("job", batch)
        plan = build_resume_plan("job", users, store)
    target = TransactionalTarget()
    result = run_full(tmp_path, users, target, store=store, plan=plan,
                      config=MigrationConfig(existing_table_policy=ExistingTablePolicy.SYNC))
    assert result.tables[0].status == "blocked"
    assert target.sync_keys == []
    assert target.deleted_sync_tables == []


@pytest.mark.parametrize("mode", ["raise", "return", "cancel"])
def test_incremental_rollback_and_committed_counts(tables, mode):
    target = TransactionalTarget(fail_id=4, fail_mode=mode)
    report = migrate_incremental_tables(
        job_id="job", tables=tables,
        source=FakeIncrementalSource({"users": [{"id": i} for i in range(1, 5)], "orders": [{"id": 10}]}),
        target=target, migration_config=MigrationConfig(batch_size=1, commit_interval=2),
        incremental_config=IncrementalConfig(enabled=True, watermarks={t.ref.name: WatermarkConfig(column="id") for t in tables}),
    )
    assert report.tables[0].rows_upserted == 2
    assert report.tables[0].status == ("cancelled" if mode == "cancel" else "failed")
    expected = [("users", 1), ("users", 2)]
    if mode != "cancel":
        expected.append(("orders", 10))
    assert target.persisted == expected
    assert target.pending == []


@pytest.mark.parametrize("adapter_type", [MySqlTargetAdapter, PostgresTargetAdapter])
def test_real_adapter_rolls_back_active_connection(adapter_type):
    adapter = adapter_type.__new__(adapter_type)
    adapter._dml_connection = Mock()
    adapter.rollback()
    adapter._dml_connection.rollback.assert_called_once_with()
    adapter._dml_connection = None
    adapter.rollback()


@pytest.mark.parametrize("wrapper", [ColumnPlanTargetAdapter, TargetMappingAdapter])
def test_mapping_wrapper_forwards_rollback(wrapper):
    target = Mock()
    wrapper(target, {}).rollback()
    target.rollback.assert_called_once_with()


@pytest.mark.parametrize("status", ["failed", "blocked", "cancelled", "recovery_required"])
def test_service_and_cli_propagate_table_failure(tmp_path, tables, monkeypatch, status):
    from db_migrator.cli import main as cli
    result = DmlMigrationResult("job", (TableMigrationResult(tables[0].ref, status, 0, 0, message="injected"),))
    monkeypatch.setattr("db_migrator.application.service.migrate_tables", lambda **kw: result)
    service = MigrationApplicationService(FakeRegistry())
    config = _write_config(tmp_path)
    command = service.run_migrate_data(config=config, checkpoint_db=tmp_path / "cp.sqlite",
                                       event_publisher=QueueEventPublisher(Queue()))
    assert not command.success
    assert command.status == status
    assert command.details["tables"][0].message == "injected"
    monkeypatch.setattr(cli, "_service", service)
    output = CliRunner().invoke(cli.app, ["migrate-data", "--config", str(config), "--checkpoint-db", str(tmp_path / "cli.sqlite")])
    assert output.exit_code != 0
    assert status in output.output


def test_incremental_service_propagates_failure(tmp_path, tables, monkeypatch):
    report = IncrementalMigrationReport("job", False, (IncrementalTableResult(tables[0].ref, "failed", 0, 0, "id", message="injected"),))
    monkeypatch.setattr("db_migrator.application.service.migrate_incremental_tables", lambda **kw: report)
    service = MigrationApplicationService(FakeRegistry())
    result = service.run_incremental(config=_write_config(tmp_path, "incremental:\n  enabled: true\n"), output_dir=tmp_path / "reports")
    assert not result.success
    assert result.status == "failed"
    assert result.report_html.exists()


@pytest.mark.parametrize("command", ["run_resume", "run_retry_failed"])
def test_service_blocks_sync_recovery_before_writes(tmp_path, command):
    registry = FakeRegistry()
    result = getattr(MigrationApplicationService(registry), command)(
        config=_write_config(tmp_path, "migration:\n  existing_table_policy: sync\n"),
        checkpoint_db=tmp_path / "cp.sqlite", event_publisher=QueueEventPublisher(Queue()))
    assert not result.success
    assert result.status == "blocked"
    assert registry.target.sync_keys == []
