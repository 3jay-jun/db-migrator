from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from uuid import UUID

from db_migrator.config.models import IncrementalConfig, MigrationConfig, WatermarkConfig
from db_migrator.core.cancellation import CancellationToken, check_cancellation
from db_migrator.core.row_comparison import classify_rows_by_key
from db_migrator.core.validation import NormalizationProfile, normalize_column_value, normalize_value
from db_migrator.schema.column_plan import ColumnPlan
from db_migrator.schema.common_types import CommonTypeKind
from db_migrator.schema.models import RowBatch, RowData, TableRef, TableSchema, WatermarkPartition, WriteResult
from db_migrator.schema.table_mapping import watermark_for_table
from db_migrator.schema.table_selection import key_columns_for_upsert, writable_columns


class IncrementalSourceReader(Protocol):
    def read_incremental_rows(
        self,
        table: TableRef,
        columns: tuple[str, ...],
        watermark: WatermarkConfig,
        batch_size: int,
        *,
        partition: WatermarkPartition = WatermarkPartition.WINDOW,
    ) -> Iterator[RowBatch]:
        """Yield source rows matching one watermark range."""


class IncrementalTargetWriter(Protocol):
    def upsert_batch(self, table_schema: TableSchema, rows: tuple[RowData, ...], keys: tuple[str, ...]) -> WriteResult:
        """Upsert one incremental batch."""

    def fetch_rows_by_keys(
        self, table_schema: TableSchema, keys: tuple[str, ...], rows: tuple[RowData, ...],
    ) -> dict[tuple[object, ...], RowData]:
        """Read the mapped target rows for watermark reconciliation."""

    def commit(self) -> None:
        """Commit pending writes."""

    def rollback(self) -> None:
        """Discard all uncommitted writes."""


class IncrementalRollbackError(RuntimeError):
    pass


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
    null_watermark_gaps: int = 0
    before_start_gaps: int = 0
    watermark_rows_repaired: int = 0


@dataclass(frozen=True)
class IncrementalMigrationReport:
    job_id: str
    delete_sync_supported: bool
    tables: tuple[IncrementalTableResult, ...]

    @property
    def rows_upserted(self) -> int:
        return sum(table.rows_upserted for table in self.tables)

    @property
    def watermark_gaps(self) -> int:
        return sum(table.null_watermark_gaps + table.before_start_gaps for table in self.tables)

    @property
    def status(self) -> str:
        statuses = {table.status for table in self.tables}
        for status in ("recovery_required", "cancelled", "failed", "skipped"):
            if status in statuses:
                return status
        return "completed"


def migrate_incremental_tables(
    *,
    job_id: str,
    tables: tuple[TableSchema, ...],
    source: IncrementalSourceReader,
    target: IncrementalTargetWriter,
    migration_config: MigrationConfig,
    incremental_config: IncrementalConfig,
    column_plans: dict[TableRef, ColumnPlan] | None = None,
    repair_watermark_gaps: bool = False,
    cancellation: CancellationToken | None = None,
) -> IncrementalMigrationReport:
    results: list[IncrementalTableResult] = []
    for table in tables:
        result = _migrate_one_incremental_table(
            table=table,
            source=source,
            target=target,
            migration_config=migration_config,
            incremental_config=incremental_config,
            column_plan=column_plans.get(table.ref) if column_plans is not None else None,
            repair_watermark_gaps=repair_watermark_gaps,
            cancellation=cancellation,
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
    column_plan: ColumnPlan | None,
    repair_watermark_gaps: bool,
    cancellation: CancellationToken | None,
) -> IncrementalTableResult:
    target_table = column_plan.target_table.ref if column_plan is not None else None
    watermark = watermark_for_table(incremental_config.watermarks, table.ref)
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

    target_keys = column_plan.target_key_columns_for(keys) if column_plan is not None else keys
    if column_plan is not None and (column_plan.blocks_execution or not target_keys):
        message = "; ".join(f"{issue.column.name}: {issue.message}" for issue in column_plan.unresolved_target_columns)
        return IncrementalTableResult(
            table=table.ref,
            status="failed",
            rows_upserted=0,
            batches_upserted=0,
            watermark_column=watermark.column,
            watermark_start_value=watermark.start_value,
            watermark_end_value=watermark.end_value,
            target_table=target_table,
            message=message or f"Source upsert key columns cannot be mapped to target write columns: {', '.join(keys)}",
        )

    columns = column_plan.read_columns if column_plan is not None else writable_columns(table)
    write_table = column_plan.write_table if column_plan is not None else table
    write_columns = writable_columns(write_table)
    boolean_columns = tuple(column.name for column in write_table.columns if column.common_type.kind is CommonTypeKind.BOOLEAN)
    profile = NormalizationProfile(datetime_precision="microseconds", float_precision=17, boolean_columns=boolean_columns)
    gaps: dict[WatermarkPartition, int] = dict.fromkeys(WatermarkPartition, 0)
    committed_rows = committed_batches = committed_repairs = 0
    pending_rows = pending_batches = pending_repairs = 0
    message: str | None = None
    status = "completed"
    committing = False

    def commit_pending() -> None:
        nonlocal committing, committed_rows, committed_batches, committed_repairs
        nonlocal pending_rows, pending_batches, pending_repairs
        committing = True
        target.commit()
        committing = False
        committed_rows += pending_rows
        committed_batches += pending_batches
        committed_repairs += pending_repairs
        pending_rows = pending_batches = pending_repairs = 0

    try:
        for partition in _watermark_partitions(watermark):
            check_cancellation(cancellation)
            is_gap_check = partition is not WatermarkPartition.WINDOW
            if not is_gap_check and not repair_watermark_gaps and sum(gaps.values()):
                status = "failed"
                message = "Watermark gaps detected. Review the counts and rerun with --repair-watermark-gaps to apply them."
                break
            for batch in source.read_incremental_rows(
                table.ref, columns, watermark, migration_config.batch_size, partition=partition,
            ):
                check_cancellation(cancellation)
                rows = column_plan.transform_rows(batch.rows) if column_plan is not None else batch.rows
                if is_gap_check:
                    rows = _watermark_gap_rows(target, write_table, rows, target_keys, write_columns, profile)
                    gaps[partition] += len(rows)
                    if not rows or not repair_watermark_gaps:
                        continue
                check_cancellation(cancellation)
                write_result = target.upsert_batch(write_table, rows, target_keys)
                if not write_result.success:
                    raise RuntimeError(write_result.message)
                check_cancellation(cancellation)
                pending_rows += write_result.rows_written
                pending_batches += 1
                if is_gap_check:
                    pending_repairs += write_result.rows_written
                if pending_rows >= migration_config.commit_interval:
                    commit_pending()
        check_cancellation(cancellation)
        if pending_batches:
            commit_pending()
    except (Exception, KeyboardInterrupt) as exc:
        message = str(exc) or type(exc).__name__
        try:
            target.rollback()
        except Exception as rollback_error:
            raise IncrementalRollbackError(
                f"Incremental migration stopped for {table.ref.schema}.{table.ref.name}: {message}. "
                f"Target rollback failed: {rollback_error}"
            ) from rollback_error
        if committing:
            status = "recovery_required"
            message = f"Target commit outcome requires verification before retrying: {message}"
        elif isinstance(exc, KeyboardInterrupt):
            status = "cancelled"
            message = "Migration cancelled by user."
        else:
            status = "failed"

    return IncrementalTableResult(
        table=table.ref,
        status=status,
        rows_upserted=committed_rows,
        batches_upserted=committed_batches,
        watermark_column=watermark.column,
        watermark_start_value=watermark.start_value,
        watermark_end_value=watermark.end_value,
        upsert_keys=target_keys,
        target_table=target_table,
        message=message,
        null_watermark_gaps=gaps[WatermarkPartition.NULL],
        before_start_gaps=gaps[WatermarkPartition.BEFORE_START],
        watermark_rows_repaired=committed_repairs,
    )


def _watermark_partitions(watermark: WatermarkConfig) -> Iterator[WatermarkPartition]:
    if watermark.start_value is not None or watermark.end_value is not None:
        yield WatermarkPartition.NULL
    if watermark.start_value is not None:
        yield WatermarkPartition.BEFORE_START
    yield WatermarkPartition.WINDOW


def _watermark_gap_rows(
    target: IncrementalTargetWriter, table: TableSchema, rows: tuple[RowData, ...], keys: tuple[str, ...],
    columns: tuple[str, ...], profile: NormalizationProfile,
) -> tuple[RowData, ...]:
    if any(row.get(key) is None for row in rows for key in keys):
        raise ValueError("A NULL upsert key cannot identify a row outside the watermark window. Use a non-null unique key.")

    def normalize(column: str, value: object) -> object:
        if value is None:
            return None
        if column in profile.boolean_columns:
            return normalize_column_value(column, value, profile)
        if isinstance(value, UUID):
            return str(value)
        if isinstance(value, (memoryview, bytearray)):
            return bytes(value)
        if isinstance(value, datetime) and value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    def values_equal(source_value: object, target_value: object) -> bool:
        # PostgreSQL returns JSON objects and arrays as Python values; MySQL/MariaDB return JSON text.
        if isinstance(source_value, (dict, list)) or isinstance(target_value, (dict, list)):
            try:
                source_json = json.loads(source_value) if isinstance(source_value, str) else source_value
                target_json = json.loads(target_value) if isinstance(target_value, str) else target_value
            except json.JSONDecodeError:
                return False
            return (
                type(source_json) is type(target_json)
                and normalize_value(source_json, profile) == normalize_value(target_json, profile)
            )
        return source_value == target_value

    target_rows = target.fetch_rows_by_keys(table, keys, rows)
    inserts, updates, _ = classify_rows_by_key(rows, target_rows, keys, columns, normalize=normalize, values_equal=values_equal)
    return inserts + updates
