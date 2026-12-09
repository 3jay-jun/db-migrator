from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from queue import Queue
import sqlite3

import pytest

from db_migrator.config.models import MigrationConfig
from db_migrator.core.cancellation import CancellationToken
from db_migrator.core.checkpoint import CheckpointStore, PendingCommit
from db_migrator.core.dml_migration import build_resume_plan, build_retry_failed_plan, migrate_tables
from db_migrator.core.events import EventType, MigrationEvent, QueueEventPublisher
from db_migrator.schema.models import IndexSchema, ReadCursor, RowBatch, RowData, TableSchema, WriteResult
from db_migrator.schema.snapshot_io import load_schema_snapshot_from_json


class CursorRecordingSource:
    def __init__(self, rows_by_table: dict[str, list[dict]], *, interrupt_after_batches: int | None = None) -> None:
        self.rows_by_table = rows_by_table
        self.start_offsets: list[tuple[str, int]] = []
        self.interrupt_after_batches = interrupt_after_batches

    def read_rows(
        self,
        table,
        columns: tuple[str, ...],
        cursor: ReadCursor | None,
        batch_size: int,
        order_by: tuple[str, ...],
    ) -> Iterator[RowBatch]:
        offset = cursor.offset if cursor is not None else 0
        self.start_offsets.append((table.name, offset))
        batch_number = 0
        rows = self.rows_by_table.get(table.name, [])
        while offset < len(rows):
            if self.interrupt_after_batches is not None and batch_number >= self.interrupt_after_batches:
                raise KeyboardInterrupt
            chunk = tuple({column: row.get(column) for column in columns} for row in rows[offset : offset + batch_size])
            batch_number += 1
            offset += len(chunk)
            yield RowBatch(
                table=table,
                rows=chunk,
                batch_number=batch_number,
                start_offset=offset - len(chunk),
                next_cursor=ReadCursor(offset=offset),
            )


class RecordingTarget:
    def __init__(self, *, fail_tables: set[str] | None = None) -> None:
        self.fail_tables = fail_tables or set()
        self.written_tables: list[str] = []

    def write_batch(self, table_schema: TableSchema, rows: tuple[dict, ...]) -> WriteResult:
        if table_schema.ref.name in self.fail_tables:
            return WriteResult(success=False, rows_written=0, message="forced failure")
        self.written_tables.append(table_schema.ref.name)
        return WriteResult(success=True, rows_written=len(rows), message="written")

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None


class TransactionTarget(RecordingTarget):
    def __init__(self, failure: str) -> None:
        super().__init__()
        self.failure = failure
        self.pending: list[tuple[str, int]] = []
        self.committed: list[tuple[str, int]] = []

    def write_batch(self, table_schema: TableSchema, rows: tuple[RowData, ...]) -> WriteResult:
        self.pending.extend((table_schema.ref.name, row["id"]) for row in rows)
        if ("users", 4) in self.pending:
            if self.failure == "cancel":
                raise KeyboardInterrupt
            if self.failure == "write":
                return WriteResult(False, 0, "forced write failure")
        return WriteResult(True, len(rows), "written")

    def commit(self) -> None:
        if self.failure == "commit" and ("users", 4) in self.pending:
            raise ValueError("forced commit failure")
        self.committed.extend(self.pending)
        self.pending.clear()

    def rollback(self) -> None:
        self.pending.clear()


def _snapshot():
    return load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))


def test_cancellation_token_rolls_back_pending_writes_and_keeps_pending_tables_resumable(tmp_path: Path) -> None:
    users, orders = _snapshot().tables
    store = CheckpointStore(tmp_path / "checkpoint.sqlite")
    token = CancellationToken()

    class CancelOnWrite(TransactionTarget):
        def write_batch(self, table_schema: TableSchema, rows: tuple[RowData, ...]) -> WriteResult:
            result = super().write_batch(table_schema, rows)
            if rows[0]["id"] == 4:
                token.request()
            return result

    target = CancelOnWrite("none")
    result = migrate_tables(
        job_id="job-1", tables=(users, orders),
        source=CursorRecordingSource({"users": [{"id": key} for key in range(1, 6)], "orders": [{"id": 7}]}),
        target=target, checkpoint_store=store, event_publisher=QueueEventPublisher(Queue()),
        migration_config=MigrationConfig(batch_size=1, commit_interval=2), cancellation=token,
    )

    assert result.status == "cancelled"
    assert target.committed == [("users", 1), ("users", 2)] and target.pending == []
    assert set(store.resumable_tables("job-1")) == {users.ref, orders.ref}
    assert store.latest_checkpoint_for_table("job-1", users.ref).next_offset == 2
    assert store.latest_checkpoint_for_table("job-1", orders.ref).next_offset == 0


def test_resume_plan_starts_from_latest_successful_checkpoint(tmp_path) -> None:
    snapshot = _snapshot()
    users = next(table for table in snapshot.tables if table.ref.name == "users")
    checkpoint_store = CheckpointStore(tmp_path / "checkpoint.sqlite")
    source = CursorRecordingSource(
        {
            "users": [
                {"id": 1, "email": "a@example.com", "profile": {}, "created_at": "2026-01-01"},
                {"id": 2, "email": "b@example.com", "profile": {}, "created_at": "2026-01-02"},
            ]
        }
    )
    migrate_tables(
        job_id="job-1",
        tables=(users,),
        source=source,
        target=RecordingTarget(),
        checkpoint_store=checkpoint_store,
        event_publisher=QueueEventPublisher(Queue()),
        migration_config=MigrationConfig(batch_size=1),
    )

    resume_plan = build_resume_plan("job-1", (users,), checkpoint_store)

    assert resume_plan.selected_tables == ()


def test_resume_plan_restarts_failed_table_from_failed_offset(tmp_path) -> None:
    snapshot = _snapshot()
    orders = next(table for table in snapshot.tables if table.ref.name == "orders")
    checkpoint_store = CheckpointStore(tmp_path / "checkpoint.sqlite")
    migrate_tables(
        job_id="job-1",
        tables=(orders,),
        source=CursorRecordingSource({"orders": [{"id": 1, "total_amount": "10.00"}]}),
        target=RecordingTarget(fail_tables={"orders"}),
        checkpoint_store=checkpoint_store,
        event_publisher=QueueEventPublisher(Queue()),
        migration_config=MigrationConfig(batch_size=1),
    )
    retry_source = CursorRecordingSource({"orders": [{"id": 1, "total_amount": "10.00"}]})

    migrate_tables(
        job_id="job-1",
        tables=(orders,),
        source=retry_source,
        target=RecordingTarget(),
        checkpoint_store=checkpoint_store,
        event_publisher=QueueEventPublisher(Queue()),
        migration_config=MigrationConfig(batch_size=1),
        resume_plan=build_resume_plan("job-1", (orders,), checkpoint_store),
    )

    assert retry_source.start_offsets == [("orders", 0)]


def test_retry_failed_plan_runs_only_failed_tables(tmp_path) -> None:
    snapshot = _snapshot()
    checkpoint_store = CheckpointStore(tmp_path / "checkpoint.sqlite")
    migrate_tables(
        job_id="job-1",
        tables=snapshot.tables,
        source=CursorRecordingSource(
            {
                "users": [{"id": 1, "email": "a@example.com", "profile": {}, "created_at": "2026-01-01"}],
                "orders": [{"id": 1, "total_amount": "10.00"}],
            }
        ),
        target=RecordingTarget(fail_tables={"orders"}),
        checkpoint_store=checkpoint_store,
        event_publisher=QueueEventPublisher(Queue()),
        migration_config=MigrationConfig(batch_size=1),
    )
    retry_target = RecordingTarget()

    migrate_tables(
        job_id="job-1",
        tables=snapshot.tables,
        source=CursorRecordingSource({"orders": [{"id": 1, "total_amount": "10.00"}]}),
        target=retry_target,
        checkpoint_store=checkpoint_store,
        event_publisher=QueueEventPublisher(Queue()),
        migration_config=MigrationConfig(batch_size=1),
        resume_plan=build_retry_failed_plan("job-1", checkpoint_store),
    )

    assert retry_target.written_tables == ["orders"]


def test_keyboard_interrupt_records_cancelled_checkpoint_and_event(tmp_path) -> None:
    snapshot = _snapshot()
    users = next(table for table in snapshot.tables if table.ref.name == "users")
    checkpoint_store = CheckpointStore(tmp_path / "checkpoint.sqlite")
    event_queue: Queue[MigrationEvent] = Queue()

    result = migrate_tables(
        job_id="job-1",
        tables=(users,),
        source=CursorRecordingSource(
            {
                "users": [
                    {"id": 1, "email": "a@example.com", "profile": {}, "created_at": "2026-01-01"},
                    {"id": 2, "email": "b@example.com", "profile": {}, "created_at": "2026-01-02"},
                ]
            },
            interrupt_after_batches=1,
        ),
        target=RecordingTarget(),
        checkpoint_store=checkpoint_store,
        event_publisher=QueueEventPublisher(event_queue),
        migration_config=MigrationConfig(batch_size=1),
    )

    assert result.tables[0].status == "cancelled"
    checkpoint = checkpoint_store.latest_checkpoint_for_table("job-1", users.ref)
    assert checkpoint.status == "cancelled"
    assert checkpoint.next_offset == 0
    assert EventType.JOB_CANCELLED in [event_queue.get().type for _ in range(event_queue.qsize())]


@pytest.mark.parametrize(("failure", "retry"), [("cancel", False), ("write", False), ("write", True), ("commit", True)])
def test_recovery_uses_last_commit_and_keeps_next_tables_isolated(tmp_path: Path, failure: str, retry: bool) -> None:
    tables = _snapshot().tables
    store = CheckpointStore(tmp_path / "checkpoints.sqlite")
    source = CursorRecordingSource({"users": [{"id": key} for key in range(1, 6)], "orders": [{"id": 7}]})
    target = TransactionTarget(failure)
    migration_config = MigrationConfig(batch_size=1, commit_interval=2)
    publisher = QueueEventPublisher(Queue())
    first = migrate_tables(
        job_id="job", tables=tables, source=source, target=target, checkpoint_store=store,
        event_publisher=publisher, migration_config=migration_config,
    )

    assert first.tables[0].status == ("cancelled" if failure == "cancel" else "failed")
    assert first.tables[0].rows_written == first.tables[0].batches_written == 2
    assert store.latest_checkpoint_for_table("job", tables[0].ref).next_offset == 2
    expected_committed = [("users", 1), ("users", 2)]
    if failure == "cancel":
        assert [table.table.name for table in first.tables] == ["users"]
    else:
        expected_committed.append(("orders", 7))
    assert target.committed == expected_committed

    target.failure = ""
    plan = build_retry_failed_plan("job", store) if retry else build_resume_plan("job", tables, store)
    result = migrate_tables(
        job_id="job", tables=tables, source=source, target=target, checkpoint_store=store,
        event_publisher=publisher, migration_config=migration_config, resume_plan=plan,
    )

    assert result.status == "completed"
    assert ("users", 2) in source.start_offsets
    expected_committed.extend(("users", key) for key in (3, 4, 5))
    if failure == "cancel":
        expected_committed.append(("orders", 7))
    assert target.committed == expected_committed


def test_full_migration_stops_on_lost_commit_acknowledgement_and_reconciles_before_replay(tmp_path: Path) -> None:
    class ReceiptTransactionTarget(TransactionTarget):
        def __init__(self) -> None:
            super().__init__("")
            self.pending_receipt: str | None = None
            self.committed_receipt: str | None = None

        def commit_identity(self, table: TableSchema) -> str:
            return f"target/{table.ref.name}"

        def prepare_commit_receipt(self, table: TableSchema, key: str) -> None:
            pass

        def record_commit_receipt(self, table: TableSchema, key: str, token: str) -> None:
            self.pending_receipt = token

        def has_commit_receipt(self, table: TableSchema, key: str, token: str) -> bool:
            return self.committed_receipt == token

        def commit(self) -> None:
            first_commit = self.committed_receipt is None
            super().commit()
            self.committed_receipt = self.pending_receipt
            if first_commit:
                raise OSError("commit acknowledgement lost")

    tables = _snapshot().tables
    store = CheckpointStore(tmp_path / "checkpoint.sqlite")
    source = CursorRecordingSource({"users": [{"id": key} for key in (1, 2, 3)], "orders": [{"id": 7}]})
    target = ReceiptTransactionTarget()
    publisher = QueueEventPublisher(Queue())
    config = MigrationConfig(batch_size=1, commit_interval=2)

    first = migrate_tables(
        job_id="job", tables=tables, source=source, target=target, checkpoint_store=store,
        event_publisher=publisher, migration_config=config,
    )

    assert first.status == "recovery_required"
    assert [table.table.name for table in first.tables] == ["users"]
    assert store.pending_commit_for("job", tables[0].ref) is not None
    assert target.committed == [("users", 1), ("users", 2)]

    resumed = migrate_tables(
        job_id="job", tables=tables, source=source, target=target, checkpoint_store=store,
        event_publisher=publisher, migration_config=config, resume_plan=build_resume_plan("job", tables, store),
    )

    assert resumed.status == "completed"
    assert store.pending_commit_for("job", tables[0].ref) is None
    assert target.committed == [("users", 1), ("users", 2), ("users", 3), ("orders", 7)]


def test_failed_checkpoint_write_after_group_commit_recovers_from_end_of_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    users = _snapshot().tables[0]
    store = CheckpointStore(tmp_path / "checkpoint.sqlite")
    source = CursorRecordingSource({"users": [{"id": 1}, {"id": 2}, {"id": 3}]})
    target = TransactionTarget("")
    migration_config = MigrationConfig(batch_size=1, commit_interval=2)
    publisher = QueueEventPublisher(Queue())
    save = store.save_batch_successes

    def fail_checkpoint_save(_job_id: str, _batches: tuple[RowBatch, ...]) -> None:
        raise OSError("forced checkpoint write failure")

    monkeypatch.setattr(store, "save_batch_successes", fail_checkpoint_save)
    first = migrate_tables(
        job_id="job", tables=(users,), source=source, target=target, checkpoint_store=store,
        event_publisher=publisher, migration_config=migration_config,
    )
    assert first.status == "failed"
    assert target.committed == [("users", 1), ("users", 2)]
    plan = build_retry_failed_plan("job", store)
    assert plan.table_cursors[users.ref].offset == 2

    monkeypatch.setattr(store, "save_batch_successes", save)
    result = migrate_tables(
        job_id="job", tables=(users,), source=source, target=target, checkpoint_store=store,
        event_publisher=publisher, migration_config=migration_config, resume_plan=plan,
    )
    assert result.status == "completed"
    assert target.committed == [("users", 1), ("users", 2), ("users", 3)]


def test_interrupted_commit_with_changed_target_is_blocked_without_discarding_intent(tmp_path: Path) -> None:
    users = _snapshot().tables[0]
    store = CheckpointStore(tmp_path / "checkpoint.sqlite")
    source = CursorRecordingSource({"users": [{"id": 1}, {"id": 2}]})
    pending = PendingCommit("original-target", "checkpoint-key", "receipt", 1, ReadCursor.offset_cursor(), ReadCursor.offset_cursor(1))
    store.save_commit_intent("job", users.ref, pending)
    target = RecordingTarget()
    migration = MigrationConfig()
    publisher = QueueEventPublisher(Queue())

    def run(plan=None):
        return migrate_tables(
            job_id="job", tables=(users,), source=source, target=target, checkpoint_store=store,
            event_publisher=publisher, migration_config=migration, resume_plan=plan,
        )

    assert run().tables[0].status == "blocked"
    plan = build_retry_failed_plan("job", store)
    assert plan.selected_tables == (users.ref,)
    result = run(plan)
    assert result.status == "failed" and "different source, target, or mapping" in result.tables[0].message
    assert not source.start_offsets and not target.written_tables
    assert store.pending_commit_for("job", users.ref) == pending


@pytest.mark.parametrize("legacy_unique", [False, True])
def test_old_failed_cursor_uses_commit_history_or_blocks_unsafe_unique_order(tmp_path: Path, legacy_unique: bool) -> None:
    users = _snapshot().tables[0]
    keys = ("email",) if legacy_unique else ("id",)
    if legacy_unique:
        users = replace(users, primary_key=None, indexes=(IndexSchema("users_email_key", keys, unique=True),))
    path = tmp_path / "checkpoint.sqlite"
    store = CheckpointStore(path)
    durable = ReadCursor.keyset_cursor(key_columns=keys, last_key_values=(1,), offset=1)
    unsafe = ReadCursor.keyset_cursor(key_columns=keys, last_key_values=(3,), offset=3)
    store.save_batch_success("job", RowBatch(users.ref, ({"id": 1},), 1, 0, durable))
    store.save_table_failure("job", users.ref, 4, unsafe, "forced failure")
    with sqlite3.connect(path) as connection:
        connection.execute("alter table batch_checkpoints drop column cursor_version")

    store = CheckpointStore(path)
    plan = build_retry_failed_plan("job", store)
    assert plan.table_cursors[users.ref] == durable
    source = CursorRecordingSource({"users": [{"id": key} for key in range(1, 5)]})
    result = migrate_tables(
        job_id="job", tables=(users,), source=source, target=RecordingTarget(), checkpoint_store=store,
        event_publisher=QueueEventPublisher(Queue()), migration_config=MigrationConfig(), resume_plan=plan,
    )

    if legacy_unique:
        assert result.tables[0].status == "blocked"
        assert source.start_offsets == []
    else:
        assert result.status == "completed"
        assert source.start_offsets == [("users", 1)]
