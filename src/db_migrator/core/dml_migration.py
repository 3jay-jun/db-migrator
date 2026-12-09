from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
from pathlib import Path
from time import monotonic, sleep
from typing import Callable, Protocol, runtime_checkable
from uuid import uuid4

from db_migrator.config.models import ExistingTablePolicy, MigrationConfig
from db_migrator.core.cancellation import CancellationToken, check_cancellation
from db_migrator.core.checkpoint import RESUMABLE_CHECKPOINT_STATUSES, CheckpointStore, PendingCommit
from db_migrator.core.events import EventLevel, EventPublisher, EventType, MigrationEvent, ProgressSnapshot
from db_migrator.core.row_comparison import classify_rows_by_key
from db_migrator.schema.column_plan import ColumnPlan
from db_migrator.schema.models import CursorStrategy, ReadCursor, RowBatch, RowData, TableRef, TableSchema, WriteResult
from db_migrator.schema.table_selection import (
    key_columns_for_resume,
    resume_keys,
    stable_order_columns,
    writable_columns,
)


class SourceRowReader(Protocol):
    def read_rows(
        self,
        table: TableRef,
        columns: tuple[str, ...],
        cursor: ReadCursor | None,
        batch_size: int,
        order_by: tuple[str, ...],
    ) -> Iterator[RowBatch]:
        """Yield source rows in batches."""


class TargetBatchWriter(Protocol):
    def write_batch(self, table_schema: TableSchema, rows: tuple[RowData, ...]) -> WriteResult:
        """Write one batch to target."""

    def upsert_batch(self, table_schema: TableSchema, rows: tuple[RowData, ...], keys: tuple[str, ...]) -> WriteResult:
        """Upsert one batch to target."""

    def fetch_rows_by_keys(
        self,
        table_schema: TableSchema,
        keys: tuple[str, ...],
        rows: tuple[RowData, ...],
    ) -> dict[tuple[object, ...], RowData]:
        """Return target rows keyed by the provided source row key values."""

    def commit(self) -> None:
        """Commit pending writes."""

    def rollback(self) -> None:
        """Discard all uncommitted target writes."""

    def count_rows(self, table: TableRef) -> int:
        """Return target row count when supported."""

    def begin_sync_keys(self, table_schema: TableSchema, keys: tuple[str, ...]) -> None:
        """Prepare target-side key tracking for source-of-truth sync."""

    def record_sync_keys(self, table_schema: TableSchema, rows: tuple[RowData, ...], keys: tuple[str, ...]) -> None:
        """Record source keys seen during sync."""

    def delete_rows_not_in_sync_keys(self, table_schema: TableSchema, keys: tuple[str, ...]) -> int:
        """Delete target rows whose keys were not seen in the source."""

    def end_sync_keys(self, table_schema: TableSchema) -> None:
        """Clean up target-side key tracking."""


@runtime_checkable
class ReceiptTarget(Protocol):
    def commit_identity(self, table: TableSchema) -> str | None: ...
    def prepare_commit_receipt(self, table: TableSchema, key: str) -> None: ...
    def record_commit_receipt(self, table: TableSchema, key: str, token: str) -> None: ...
    def has_commit_receipt(self, table: TableSchema, key: str, token: str) -> bool: ...


@dataclass(frozen=True)
class TableMigrationResult:
    table: TableRef
    status: str
    rows_written: int
    batches_written: int
    message: str | None = None
    rows_inserted: int = 0
    rows_updated: int = 0
    rows_deleted: int = 0
    rows_unchanged: int = 0
    rows_processed: int = 0

    @property
    def changed_rows(self) -> int:
        return self.rows_inserted + self.rows_updated + self.rows_deleted


@dataclass(frozen=True)
class DmlMigrationResult:
    job_id: str
    tables: tuple[TableMigrationResult, ...]

    @property
    def rows_written(self) -> int:
        return sum(table.rows_written for table in self.tables)

    @property
    def status(self) -> str:
        statuses = {table.status for table in self.tables}
        if "recovery_required" in statuses:
            return "recovery_required"
        if statuses & {"failed", "blocked"}:
            return "failed"
        if "cancelled" in statuses:
            return "cancelled"
        return "completed"


@dataclass(frozen=True)
class ResumePlan:
    mode: str
    table_cursors: dict[TableRef, ReadCursor]
    selected_tables: tuple[TableRef, ...] | None = None
    legacy_cursors: frozenset[TableRef] = frozenset()


class DmlRollbackError(RuntimeError):
    pass


@dataclass(frozen=True)
class _PendingBatch:
    batch: RowBatch
    write_result: WriteResult


@dataclass(frozen=True)
class _CommitContext:
    job_id: str
    table: TableSchema
    pending_batches: list[_PendingBatch]
    checkpoint_store: CheckpointStore
    event_publisher: EventPublisher
    rows_written: int
    commit_interval: int
    started_at: float
    throttle_sleep_ms: int
    intent: PendingCommit | None = None


def migrate_tables(
    *,
    job_id: str,
    tables: tuple[TableSchema, ...],
    source: SourceRowReader,
    target: TargetBatchWriter,
    checkpoint_store: CheckpointStore,
    event_publisher: EventPublisher,
    migration_config: MigrationConfig,
    resume_plan: ResumePlan | None = None,
    column_plans: dict[TableRef, ColumnPlan] | None = None,
    data_execution_report: Path | None = None,
    target_factory: Callable[[], TargetBatchWriter] | None = None,
    cancellation: CancellationToken | None = None,
) -> DmlMigrationResult:
    work_items: list[TableSchema | TableMigrationResult] = []
    selected_tables = set(resume_plan.selected_tables) if resume_plan and resume_plan.selected_tables is not None else None
    for table in tables:
        if selected_tables is not None and table.ref not in selected_tables:
            continue
        preflight_result = _preflight_table_result(
            job_id=job_id,
            table=table,
            target=target,
            checkpoint_store=checkpoint_store,
            event_publisher=event_publisher,
            migration_config=migration_config,
            resume_plan=resume_plan,
            column_plan=(column_plans or {}).get(table.ref),
        )
        work_items.append(preflight_result or table)

    # A shared target connection can only own one table transaction at a time.
    if migration_config.parallel_table_count == 1 or target_factory is None:
        results: list[TableMigrationResult] = []
        for item in work_items:
            result = item if isinstance(item, TableMigrationResult) else _migrate_one_table(
                job_id=job_id,
                table=item,
                source=source,
                target=target,
                checkpoint_store=checkpoint_store,
                event_publisher=event_publisher,
                migration_config=migration_config,
                start_cursor=_start_cursor_for_table(resume_plan, item),
                column_plan=(column_plans or {}).get(item.ref),
                close_target=False,
                cancellation=cancellation,
            )
            results.append(result)
            if result.status == "recovery_required" or (result.status == "cancelled" and cancellation is None):
                break
    else:
        results = [item for item in work_items if isinstance(item, TableMigrationResult)]
        pending_tables = [item for item in work_items if isinstance(item, TableSchema)]
        with ThreadPoolExecutor(max_workers=migration_config.parallel_table_count) as executor:
            futures = [
                executor.submit(
                    _migrate_one_table,
                    job_id=job_id,
                    table=table,
                    source=source,
                    target=target_factory(),
                    checkpoint_store=checkpoint_store,
                    event_publisher=event_publisher,
                    migration_config=migration_config,
                    start_cursor=_start_cursor_for_table(resume_plan, table),
                    column_plan=(column_plans or {}).get(table.ref),
                    close_target=True,
                    cancellation=cancellation,
                )
                for table in pending_tables
            ]
            results.extend(future.result() for future in futures)
    result = DmlMigrationResult(job_id=job_id, tables=tuple(results))
    if data_execution_report is not None:
        write_data_sync_execution_report(result, data_execution_report)
    return result


def _migrate_one_table(
    *,
    job_id: str,
    table: TableSchema,
    source: SourceRowReader,
    target: TargetBatchWriter,
    checkpoint_store: CheckpointStore,
    event_publisher: EventPublisher,
    migration_config: MigrationConfig,
    start_cursor: ReadCursor | None,
    column_plan: ColumnPlan | None = None,
    close_target: bool = False,
    cancellation: CancellationToken | None = None,
) -> TableMigrationResult:
    try:
        return _migrate_one_table_with_target(
            job_id=job_id,
            table=table,
            source=source,
            target=target,
            checkpoint_store=checkpoint_store,
            event_publisher=event_publisher,
            migration_config=migration_config,
            start_cursor=start_cursor,
            column_plan=column_plan,
            cancellation=cancellation,
        )
    finally:
        if close_target:
            _close_target(target)


def _migrate_one_table_with_target(
    *,
    job_id: str,
    table: TableSchema,
    source: SourceRowReader,
    target: TargetBatchWriter,
    checkpoint_store: CheckpointStore,
    event_publisher: EventPublisher,
    migration_config: MigrationConfig,
    start_cursor: ReadCursor | None,
    column_plan: ColumnPlan | None,
    cancellation: CancellationToken | None,
) -> TableMigrationResult:
    batch_size = _effective_batch_size(table, migration_config)
    columns = column_plan.read_columns if column_plan is not None and column_plan.read_columns else writable_columns(table)
    sync_keys = key_columns_for_resume(table, columns) if migration_config.existing_table_policy is ExistingTablePolicy.SYNC else ()
    if migration_config.existing_table_policy is ExistingTablePolicy.SYNC and not sync_keys:
        message = "Sync requires primary key or unique index columns."
        event_publisher.publish(_table_failed_event(job_id, table, message))
        return TableMigrationResult(table=table.ref, status="failed", rows_written=0, batches_written=0, message=message)
    # The new target key set must cover the entire source table before it can drive deletions.
    if sync_keys or start_cursor is None or (start_cursor.offset == 0 and not start_cursor.last_key_values):
        start_cursor = _initial_cursor_for_table(table, columns)
    order_by = start_cursor.key_columns if start_cursor.strategy is CursorStrategy.KEYSET else stable_order_columns(table, columns)
    rows_written = 0
    rows_inserted = 0
    rows_updated = 0
    rows_unchanged = 0
    batches_written = 0
    uncommitted_rows = 0
    pending_batches: list[_PendingBatch] = []
    committed_rows = committed_batches = 0
    committed_cursor = start_cursor
    receipt_target = target if isinstance(target, ReceiptTarget) else None
    receipt_identity = receipt_target.commit_identity(table) if receipt_target is not None else None
    receipt_key = (
        checkpoint_store.commit_key(job_id, table.ref, receipt_identity)
        if receipt_identity is not None and migration_config.checkpoint_resume else None
    )
    initial_intent = checkpoint_store.pending_commit_for(job_id, table.ref)
    intent = initial_intent
    started_at = monotonic()
    event_publisher.publish(
        MigrationEvent(
            job_id=job_id,
            level=EventLevel.INFO,
            type=EventType.DML_STARTED,
            message=f"DML started for {table.ref.schema}.{table.ref.name}.",
            table=table.ref.name,
            payload={"batch_size": batch_size, "columns": columns, "cursor_strategy": start_cursor.strategy.value},
        )
    )

    def commit_with_receipt(batch_number: int, next_cursor: ReadCursor) -> None:
        nonlocal intent
        if receipt_target is not None and receipt_identity is not None and receipt_key is not None:
            pending = PendingCommit(
                receipt_identity, receipt_key, uuid4().hex, batch_number, committed_cursor, next_cursor,
            )
            # Lock the receipt row in the target transaction before making the SQLite intent visible.
            receipt_target.record_commit_receipt(table, pending.checkpoint_key, pending.token)
            checkpoint_store.save_commit_intent(job_id, table.ref, pending)
            intent = pending
        target.commit()

    def commit_pending() -> None:
        nonlocal committed_rows, committed_batches, committed_cursor, uncommitted_rows, intent
        last_batch = pending_batches[-1].batch
        commit_with_receipt(last_batch.batch_number, last_batch.completed_cursor)
        committed_cursor = last_batch.completed_cursor
        committed_rows = rows_written
        committed_batches = batches_written
        _save_committed_batches(
            _CommitContext(
                job_id=job_id,
                table=table,
                pending_batches=pending_batches,
                checkpoint_store=checkpoint_store,
                event_publisher=event_publisher,
                rows_written=rows_written,
                commit_interval=migration_config.commit_interval,
                started_at=started_at,
                throttle_sleep_ms=migration_config.throttle_sleep_ms,
                intent=intent,
            )
        )
        intent = None
        pending_batches.clear()
        uncommitted_rows = 0

    rows_deleted = 0
    try:
        check_cancellation(cancellation)
        if intent is not None:
            if receipt_target is None or intent.target_identity != receipt_identity:
                raise RuntimeError("Pending commit belongs to a different source, target, or mapping. Restore the original configuration before resuming.")
            committed = receipt_target.has_commit_receipt(table, intent.checkpoint_key, intent.token)
            recovered = intent.cursor if committed else intent.previous_cursor
            if recovered.strategy is CursorStrategy.KEYSET and recovered.key_columns not in resume_keys(table, columns):
                raise RuntimeError("The pending commit's resume key is no longer valid. Restore the original source key before resuming.")
            checkpoint_store.recover_commit_intent(job_id, table.ref, intent, recovered)
            intent = None
            if not sync_keys:
                start_cursor = committed_cursor = recovered
                order_by = recovered.key_columns if recovered.strategy is CursorStrategy.KEYSET else order_by
        if receipt_target is not None and receipt_key is not None:
            receipt_target.prepare_commit_receipt(table, receipt_key)
        if sync_keys:
            target.begin_sync_keys(table, sync_keys)
        for batch in source.read_rows(table.ref, columns, start_cursor, batch_size, order_by):
            check_cancellation(cancellation)
            if sync_keys:
                inserts, updates, unchanged = _classify_sync_rows(target, table, batch.rows, sync_keys, columns)
                changed_rows = inserts + updates
                write_result = target.upsert_batch(table, changed_rows, sync_keys) if changed_rows else WriteResult(success=True, rows_written=0, message="No changed rows to upsert.")
                if write_result.success:
                    target.record_sync_keys(table, batch.rows, sync_keys)
            else:
                inserts = batch.rows
                updates = ()
                unchanged = ()
                write_result = target.write_batch(table, batch.rows)
            if not write_result.success:
                raise RuntimeError(write_result.message)
            check_cancellation(cancellation)

            rows_written += write_result.rows_written
            rows_inserted += len(inserts)
            rows_updated += len(updates)
            rows_unchanged += len(unchanged)
            uncommitted_rows += batch.row_count if sync_keys else write_result.rows_written
            batches_written += 1
            pending_batches.append(_PendingBatch(batch=batch, write_result=write_result))
            if uncommitted_rows >= migration_config.commit_interval:
                commit_pending()

        check_cancellation(cancellation)
        if pending_batches:
            commit_pending()
        if sync_keys:
            check_cancellation(cancellation)
            rows_deleted = target.delete_rows_not_in_sync_keys(table, sync_keys)
            target.end_sync_keys(table)
            check_cancellation(cancellation)
            commit_with_receipt(batches_written + 1, committed_cursor)
        checkpoint_store.save_table_completed(
            job_id=job_id,
            table=table.ref,
            batch_number=batches_written,
            next_offset=committed_cursor.offset,
            committed_rows=rows_written,
            cursor=committed_cursor,
            pending=intent,
        )
    except (Exception, KeyboardInterrupt) as exc:
        message = str(exc) or type(exc).__name__
        try:
            target.rollback()
        except Exception as rollback_error:
            raise DmlRollbackError(
                f"Migration stopped for {table.ref.schema}.{table.ref.name}: {message}. "
                f"Target rollback failed: {rollback_error}"
            ) from rollback_error
        recovery_required = intent is not None and intent is not initial_intent
        cancelled = isinstance(exc, KeyboardInterrupt) and not recovery_required
        status = "failed"
        if recovery_required:
            status = "recovery_required"
            message = f"Target commit or checkpoint outcome requires reconciliation before replay: {message}"
            event_publisher.publish(_table_failed_event(job_id, table, message))
        elif cancelled:
            status = "cancelled"
            message = "Migration cancelled by user."
            if intent is None:
                checkpoint_store.save_table_cancelled(
                    job_id, table.ref, committed_batches + 1, committed_cursor.offset, message, cursor=committed_cursor,
                )
            event_publisher.publish(
                MigrationEvent(
                    job_id=job_id,
                    level=EventLevel.WARNING,
                    type=EventType.JOB_CANCELLED,
                    message=f"Migration cancelled while processing {table.ref.name}.",
                    table=table.ref.name,
                )
            )
        else:
            if intent is None:
                checkpoint_store.save_table_failure(job_id, table.ref, committed_batches + 1, committed_cursor, message)
            event_publisher.publish(_table_failed_event(job_id, table, message))
        return TableMigrationResult(
            table=table.ref,
            status=status,
            rows_written=committed_rows,
            batches_written=committed_batches,
            message=message,
        )

    event_publisher.publish(
        MigrationEvent(
            job_id=job_id,
            level=EventLevel.INFO,
            type=EventType.TABLE_COMPLETED,
            message=f"Table completed: {table.ref.name}.",
            table=table.ref.name,
            payload={"rows_written": rows_written, "rows_deleted": rows_deleted, "batches_written": batches_written},
        )
    )
    return TableMigrationResult(
        table=table.ref,
        status="completed",
        rows_written=rows_written,
        batches_written=batches_written,
        rows_inserted=rows_inserted,
        rows_updated=rows_updated,
        rows_deleted=rows_deleted,
        rows_unchanged=rows_unchanged,
        rows_processed=rows_inserted + rows_updated + rows_unchanged + rows_deleted,
    )


def write_data_sync_execution_report(result: DmlMigrationResult, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "job_id": result.job_id,
        "status": result.status,
        "tables": [
            {
                "schema": table.table.schema,
                "table": table.table.name,
                "status": table.status,
                "rows_inserted": table.rows_inserted,
                "rows_updated": table.rows_updated,
                "rows_deleted": table.rows_deleted,
                "rows_unchanged": table.rows_unchanged,
                "rows_processed": table.rows_processed,
                "rows_written": table.rows_written,
                "changed_rows": table.changed_rows,
                "batches_written": table.batches_written,
                "message": table.message,
            }
            for table in result.tables
        ],
    }
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _classify_sync_rows(
    target: TargetBatchWriter,
    table: TableSchema,
    rows: tuple[RowData, ...],
    keys: tuple[str, ...],
    columns: tuple[str, ...],
) -> tuple[tuple[RowData, ...], tuple[RowData, ...], tuple[RowData, ...]]:
    target_rows = target.fetch_rows_by_keys(table, keys, rows)
    return classify_rows_by_key(rows, target_rows, keys, columns)


def _effective_batch_size(table: TableSchema, migration_config: MigrationConfig) -> int:
    if migration_config.large_row_batch_size is None:
        return migration_config.batch_size

    if any(column.common_type.kind.value in {"text", "json", "binary"} for column in table.columns):
        return migration_config.large_row_batch_size

    return migration_config.batch_size


def build_resume_plan(job_id: str, tables: tuple[TableSchema, ...], checkpoint_store: CheckpointStore) -> ResumePlan:
    return _build_resume_plan("resume", job_id, tuple(table.ref for table in tables), checkpoint_store)


def build_retry_failed_plan(job_id: str, checkpoint_store: CheckpointStore) -> ResumePlan:
    return _build_resume_plan("retry_failed", job_id, checkpoint_store.failed_tables(job_id), checkpoint_store)


def _build_resume_plan(
    mode: str, job_id: str, tables: tuple[TableRef, ...], checkpoint_store: CheckpointStore,
) -> ResumePlan:
    table_cursors: dict[TableRef, ReadCursor] = {}
    selected_tables: list[TableRef] = []
    legacy_cursors: set[TableRef] = set()
    for table in tables:
        if pending := checkpoint_store.pending_commit_for(job_id, table):
            selected_tables.append(table)
            table_cursors[table] = pending.previous_cursor
            continue
        checkpoint = checkpoint_store.latest_checkpoint_for_table(job_id, table)
        if checkpoint is not None and checkpoint.status not in RESUMABLE_CHECKPOINT_STATUSES:
            continue
        selected_tables.append(table)
        # Older failure and cancellation records could point into a rolled-back transaction.
        if checkpoint is not None and checkpoint.cursor_version == 0 and checkpoint.status in {"failed", "cancelled"}:
            checkpoint = checkpoint_store.latest_checkpoint_for_table(job_id, table, committed_only=True)
        if checkpoint is not None:
            table_cursors[table] = checkpoint.next_cursor
            if checkpoint.cursor_version == 0:
                legacy_cursors.add(table)
    return ResumePlan(mode, table_cursors, tuple(selected_tables), frozenset(legacy_cursors))


def _initial_cursor_for_table(table: TableSchema, columns: tuple[str, ...]) -> ReadCursor:
    key_columns = key_columns_for_resume(table, columns)
    if key_columns:
        return ReadCursor.keyset_cursor(key_columns=key_columns)
    return ReadCursor.offset_cursor()


def _start_cursor_for_table(resume_plan: ResumePlan | None, table: TableSchema) -> ReadCursor | None:
    if resume_plan is None:
        return None
    return resume_plan.table_cursors.get(table.ref)


def _save_committed_batches(context: _CommitContext) -> None:
    batches = tuple(pending.batch for pending in context.pending_batches)
    try:
        checkpoints = (
            context.checkpoint_store.save_batch_successes(context.job_id, batches, pending=context.intent)
            if context.intent is not None else context.checkpoint_store.save_batch_successes(context.job_id, batches)
        )
    except Exception as exc:
        if context.intent is None:
            try:
                context.checkpoint_store.save_checkpoint_failure_after_commit(context.job_id, batches[-1], str(exc))
            except Exception:
                pass
        context.event_publisher.publish(
            MigrationEvent(
                job_id=context.job_id,
                level=EventLevel.ERROR,
                type=EventType.CHECKPOINT_SAVED,
                message=f"Checkpoint failed after target commit for {context.table.ref.name}.",
                table=context.table.ref.name,
                payload={"error": str(exc), "status": "checkpoint_failed_after_commit"},
            )
        )
        raise

    committed_rows_before_batch = context.rows_written - sum(
        pending_batch.write_result.rows_written for pending_batch in context.pending_batches
    )
    for pending_batch, checkpoint in zip(context.pending_batches, checkpoints, strict=True):
        committed_rows_before_batch += pending_batch.write_result.rows_written

        elapsed = max(monotonic() - context.started_at, 0.001)
        rows_per_sec = committed_rows_before_batch / elapsed
        estimated_rows = context.table.estimated_rows if context.table.estimated_rows and context.table.estimated_rows > 0 else None
        progress_total = max(estimated_rows or committed_rows_before_batch, committed_rows_before_batch)
        eta_seconds = None
        if estimated_rows and rows_per_sec > 0:
            eta_seconds = max(int((estimated_rows - committed_rows_before_batch) / rows_per_sec), 0)
        context.event_publisher.publish(
            MigrationEvent(
                job_id=context.job_id,
                level=EventLevel.INFO,
                type=EventType.BATCH_COMMITTED,
                message=f"Batch committed for {context.table.ref.name}.",
                table=context.table.ref.name,
                progress=ProgressSnapshot(
                    completed_units=committed_rows_before_batch,
                    total_units=progress_total,
                    current_unit=context.table.ref.name,
                ),
                payload={
                    "batch_number": pending_batch.batch.batch_number,
                    "rows_written": pending_batch.write_result.rows_written,
                    "commit_interval": context.commit_interval,
                    "rows_per_sec": rows_per_sec,
                    "eta_seconds": eta_seconds,
                    "cursor_strategy": checkpoint.cursor_strategy,
                    "next_offset": checkpoint.next_offset,
                    "last_key_values": checkpoint.last_key_values,
                },
            )
        )
        context.event_publisher.publish(
            MigrationEvent(
                job_id=context.job_id,
                level=EventLevel.INFO,
                type=EventType.CHECKPOINT_SAVED,
                message=f"Checkpoint saved for {context.table.ref.name}.",
                table=context.table.ref.name,
                payload={
                    "batch_number": checkpoint.batch_number,
                    "next_offset": checkpoint.next_offset,
                    "cursor_strategy": checkpoint.cursor_strategy,
                    "last_key_values": checkpoint.last_key_values,
                },
            )
        )
        if context.throttle_sleep_ms > 0:
            sleep(context.throttle_sleep_ms / 1000)


def _preflight_table_result(
    *,
    job_id: str,
    table: TableSchema,
    target: TargetBatchWriter,
    checkpoint_store: CheckpointStore,
    event_publisher: EventPublisher,
    migration_config: MigrationConfig,
    resume_plan: ResumePlan | None,
    column_plan: ColumnPlan | None,
) -> TableMigrationResult | None:
    if resume_plan is None and checkpoint_store.pending_commit_for(job_id, table.ref) is not None:
        message = "An interrupted target commit must be reconciled with resume or retry-failed before restarting migration."
        event_publisher.publish(_table_failed_event(job_id, table, message))
        return TableMigrationResult(table=table.ref, status="blocked", rows_written=0, batches_written=0, message=message)
    if column_plan is not None and column_plan.unresolved_target_columns:
        message = "; ".join(f"{item.column.name}: {item.message}" for item in column_plan.unresolved_target_columns)
        event_publisher.publish(_table_failed_event(job_id, table, message))
        return TableMigrationResult(table=table.ref, status="blocked", rows_written=0, batches_written=0, message=message)

    if column_plan is not None and migration_config.strict_source_only_columns:
        unresolved_source_only = tuple(item for item in column_plan.source_only_columns if not item.configured)
        if unresolved_source_only:
            message = "Strict source-only column policy requires explicit action for: " + ", ".join(
                item.column.name for item in unresolved_source_only
            )
            event_publisher.publish(_table_failed_event(job_id, table, message))
            return TableMigrationResult(table=table.ref, status="blocked", rows_written=0, batches_written=0, message=message)

    columns = column_plan.read_columns if column_plan is not None and column_plan.read_columns else writable_columns(table)
    if column_plan is not None and migration_config.existing_table_policy is ExistingTablePolicy.SYNC:
        source_sync_keys = key_columns_for_resume(table, columns)
        if source_sync_keys and not column_plan.target_key_columns_for(source_sync_keys):
            message = "Sync blocked because source key columns cannot be mapped to target write columns: " + ", ".join(
                source_sync_keys
            )
            event_publisher.publish(_table_failed_event(job_id, table, message))
            return TableMigrationResult(table=table.ref, status="blocked", rows_written=0, batches_written=0, message=message)

    cursor = _start_cursor_for_table(resume_plan, table)
    if (
        cursor is not None
        and cursor.strategy is CursorStrategy.KEYSET
        and (cursor.offset or cursor.last_key_values)
        and migration_config.existing_table_policy is not ExistingTablePolicy.SYNC
    ):
        keys = cursor.key_columns
        if keys not in resume_keys(table, columns) or len(keys) != len(cursor.last_key_values):
            message = "Saved resume key is no longer valid for this source table and column selection."
        elif resume_plan is not None and table.ref in resume_plan.legacy_cursors and stable_order_columns(table, columns)[:len(keys)] != keys:
            message = "Earlier checkpoint used a different sort order. Reconcile the target before starting a new migration."
        else:
            message = None
        if message is not None:
            event_publisher.publish(_table_failed_event(job_id, table, message))
            return TableMigrationResult(table=table.ref, status="blocked", rows_written=0, batches_written=0, message=message)

    checkpoint = checkpoint_store.latest_checkpoint_for_table(job_id, table.ref)
    if migration_config.existing_table_policy is ExistingTablePolicy.APPEND and resume_plan is None:
        if checkpoint is not None:
            message = "Append policy skipped this table because this job already has checkpoints for it."
            event_publisher.publish(_table_skipped_event(job_id, table, message, status="append_checkpoint_exists"))
            return TableMigrationResult(table=table.ref, status="skipped", rows_written=0, batches_written=0, message=message)

    if (
        resume_plan is None
        and checkpoint is not None
        and checkpoint.status == "table_completed"
        and migration_config.checkpoint_resume
        and migration_config.existing_table_policy is not ExistingTablePolicy.SYNC
    ):
        target_rows = _target_row_count(target, table.ref)
        if target_rows == 0:
            message = "Completed checkpoint is stale because target table is empty. Re-running from the beginning."
            event_publisher.publish(_checkpoint_stale_event(job_id, table, message))
            return None
        if target_rows is not None and target_rows < checkpoint.committed_rows:
            message = (
                "Completed checkpoint does not match target row count. "
                "Use resume/validate, truncate_reload, or a new job id before re-running."
            )
            event_publisher.publish(_table_failed_event(job_id, table, message))
            return TableMigrationResult(table=table.ref, status="blocked", rows_written=0, batches_written=0, message=message)
        message = "Table already completed for this job and target rows are present. Use resume/retry, truncate_reload, or a new job id to re-run."
        event_publisher.publish(_table_skipped_event(job_id, table, message, status="already_completed"))
        return TableMigrationResult(table=table.ref, status="skipped", rows_written=0, batches_written=0, message=message)
    return None


def _target_row_count(target: TargetBatchWriter, table: TableRef) -> int | None:
    count_rows = getattr(target, "count_rows", None)
    if not callable(count_rows):
        return None
    return int(count_rows(table))


def _close_target(target: TargetBatchWriter) -> None:
    close = getattr(target, "close", None)
    if callable(close):
        close()


def _checkpoint_stale_event(job_id: str, table: TableSchema, message: str) -> MigrationEvent:
    return MigrationEvent(
        job_id=job_id,
        level=EventLevel.WARNING,
        type=EventType.CHECKPOINT_STALE,
        message=f"Checkpoint stale: {table.ref.name}. {message}",
        table=table.ref.name,
        payload={"status": "stale_checkpoint_ignored"},
    )


def _table_skipped_event(job_id: str, table: TableSchema, message: str, *, status: str) -> MigrationEvent:
    return MigrationEvent(
        job_id=job_id,
        level=EventLevel.WARNING,
        type=EventType.TABLE_COMPLETED,
        message=f"Table skipped: {table.ref.name}. {message}",
        table=table.ref.name,
        payload={"status": status},
    )


def _table_failed_event(job_id: str, table: TableSchema, message: str) -> MigrationEvent:
    return MigrationEvent(
        job_id=job_id,
        level=EventLevel.ERROR,
        type=EventType.TABLE_FAILED,
        message=f"Table failed: {table.ref.name}. {message}",
        table=table.ref.name,
        payload={"error": message},
    )
