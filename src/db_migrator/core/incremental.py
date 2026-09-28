from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Callable, Protocol

from db_migrator.config.models import IncrementalConfig, MigrationConfig, WatermarkConfig
from db_migrator.schema.models import RowBatch, RowData, TableRef, TableSchema, WriteResult
from db_migrator.schema.table_selection import key_columns_for_upsert, writable_columns


class IncrementalSourceReader(Protocol):
    def read_incremental_rows(
        self,
        table: TableRef,
        columns: tuple[str, ...],
        watermark: WatermarkConfig,
        batch_size: int,
    ) -> Iterator[RowBatch]:
        """Yield source rows matching one watermark range."""


class IncrementalTargetWriter(Protocol):
    def upsert_batch(self, table_schema: TableSchema, rows: tuple[RowData, ...], keys: tuple[str, ...]) -> WriteResult:
        """Upsert one incremental batch."""

    def rollback(self) -> None:
        """Discard all uncommitted writes before reusing the connection."""

    def commit(self) -> None:
        """Commit pending writes."""


@dataclass(frozen=True)
class IncrementalTableResult:
    table: TableRef
    status: str
    rows_upserted: int
    batches_upserted: int
    watermark_column: str | None
    watermark_start_value: str | None = None
    watermark_end_value: str | None = None
    upsert_keys: tuple[str, ...] = ()
    target_table: TableRef | None = None
    message: str | None = None


@dataclass(frozen=True)
class IncrementalMigrationReport:
    job_id: str
    delete_sync_supported: bool
    tables: tuple[IncrementalTableResult, ...]

    @property
    def rows_upserted(self) -> int:
        return sum(table.rows_upserted for table in self.tables)


def migrate_incremental_tables(
    *,
    job_id: str,
    tables: tuple[TableSchema, ...],
    source: IncrementalSourceReader,
    target: IncrementalTargetWriter,
    migration_config: MigrationConfig,
    incremental_config: IncrementalConfig,
    target_table_resolver: Callable[[TableRef], TableRef] | None = None,
) -> IncrementalMigrationReport:
    results = []
    for table in tables:
        result = _migrate_one_incremental_table(
            table=table, source=source, target=target, migration_config=migration_config,
            incremental_config=incremental_config, target_table_resolver=target_table_resolver,
        )
        results.append(result)
        if result.status in {"cancelled", "recovery_required"}:
            break
    return IncrementalMigrationReport(job_id=job_id, delete_sync_supported=False, tables=tuple(results))


def _migrate_one_incremental_table(
    *,
    table: TableSchema,
    source: IncrementalSourceReader,
    target: IncrementalTargetWriter,
    migration_config: MigrationConfig,
    incremental_config: IncrementalConfig,
    target_table_resolver: Callable[[TableRef], TableRef] | None,
) -> IncrementalTableResult:
    target_table = target_table_resolver(table.ref) if target_table_resolver is not None else None
    watermark = incremental_config.watermarks.get(table.ref.name)
    if watermark is None:
        return IncrementalTableResult(
            table=table.ref,
            status="skipped",
            rows_upserted=0,
            batches_upserted=0,
            watermark_column=None,
            target_table=target_table,
            message="Watermark column is not configured.",
        )

    keys = key_columns_for_upsert(table)
    if not keys:
        return IncrementalTableResult(
            table=table.ref,
            status="skipped",
            rows_upserted=0,
            batches_upserted=0,
            watermark_column=watermark.column,
            watermark_start_value=watermark.start_value,
            watermark_end_value=watermark.end_value,
            target_table=target_table,
            message="Upsert requires primary key or unique index.",
        )

    rows_upserted = batches_upserted = 0
    committed_rows = committed_batches = 0
    uncommitted_rows = 0
    committing = False
    try:
        for batch in source.read_incremental_rows(table.ref, writable_columns(table), watermark, migration_config.batch_size):
            write_result = target.upsert_batch(table, batch.rows, keys)
            if not write_result.success:
                raise RuntimeError(write_result.message)
            rows_upserted += write_result.rows_written
            uncommitted_rows += write_result.rows_written
            batches_upserted += 1
            if uncommitted_rows >= migration_config.commit_interval:
                committing = True
                target.commit()
                committed_rows, committed_batches = rows_upserted, batches_upserted
                committing = False
                uncommitted_rows = 0
        if uncommitted_rows > 0:
            committing = True
            target.commit()
            committed_rows, committed_batches = rows_upserted, batches_upserted
            committing = False
    except (Exception, KeyboardInterrupt) as exc:
        try:
            target.rollback()
        except Exception as rollback_error:
            close = getattr(target, "close", None)
            if callable(close):
                close()
            raise RuntimeError("Target rollback failed; incremental migration stopped.") from rollback_error
        return IncrementalTableResult(
            table=table.ref,
            status="recovery_required" if committing else ("cancelled" if isinstance(exc, KeyboardInterrupt) else "failed"),
            rows_upserted=committed_rows, batches_upserted=committed_batches,
            watermark_column=watermark.column, watermark_start_value=watermark.start_value,
            watermark_end_value=watermark.end_value, upsert_keys=keys, target_table=target_table,
            message=("Target commit outcome requires verification. " if committing else "") + (str(exc) or "Migration cancelled by user."),
        )

    return IncrementalTableResult(
        table=table.ref,
        status="completed",
        rows_upserted=committed_rows,
        batches_upserted=committed_batches,
        watermark_column=watermark.column,
        watermark_start_value=watermark.start_value,
        watermark_end_value=watermark.end_value,
        upsert_keys=keys,
        target_table=target_table,
    )
