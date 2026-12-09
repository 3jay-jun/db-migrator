from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import Protocol

from db_migrator.core.dml_migration import SourceRowReader
from db_migrator.core.validation import PrimaryKeyRangeBatch
from db_migrator.schema.column_plan import ColumnPlan
from db_migrator.schema.models import PrimaryKey, ReadCursor, RowData, SamplePosition, TableRef, TableSchema
from db_migrator.schema.table_selection import stable_order_columns, writable_columns


class ValidationRowReader(Protocol):
    def count_rows(self, table: TableRef) -> int:
        """Return row count for a validation endpoint."""

    def sample_rows(
        self,
        table: TableRef,
        columns: tuple[str, ...],
        sample_size: int,
        order_by: tuple[str, ...],
        position: SamplePosition = SamplePosition.FIRST,
    ) -> tuple[RowData, ...]:
        """Return deterministic sample rows for checksum validation."""


class ValidationSourceReader(ValidationRowReader, SourceRowReader, Protocol):
    pass


class ValidationTargetReader(ValidationRowReader, Protocol):
    def fetch_rows_by_keys(
        self, table_schema: TableSchema, keys: tuple[str, ...], rows: tuple[RowData, ...],
    ) -> dict[tuple[object, ...], RowData]:
        """Fetch target rows matching the specified PK values."""


class SourceTargetValidationReader:
    def __init__(
        self, source: ValidationSourceReader, target: ValidationTargetReader, column_plans: dict[TableRef, ColumnPlan] | None = None,
    ) -> None:
        self._source = source
        self._target = target
        self._plans = column_plans or {}

    def count_rows(self, side: str, table: TableRef) -> int:
        plan = self._plans.get(table)
        if side == "source":
            return self._source.count_rows(plan.source_table.ref if plan is not None else table)
        if side == "target":
            return self._target.count_rows(plan.target_table.ref if plan is not None else table)
        raise ValueError(f"Unknown validation side: {side}")

    def read_pk_ranges(self, table_schema: TableSchema, batch_size: int) -> Iterator[PrimaryKeyRangeBatch]:
        plan = self._plans.get(table_schema.ref)
        source_table = plan.source_table if plan is not None else table_schema
        source_keys = source_table.primary_key.columns if source_table.primary_key is not None else ()
        target_keys = plan.target_key_columns_for(source_keys) if plan is not None else source_keys
        if not source_keys or not target_keys:
            raise ValueError("PK range checksum requires all source primary key columns to be mapped to the target.")
        read_columns = plan.read_columns if plan is not None else writable_columns(source_table)
        target_table = plan.write_table if plan is not None else table_schema
        comparison_table = replace(target_table, primary_key=PrimaryKey(target_keys))
        cursor = ReadCursor.keyset_cursor(key_columns=source_keys)
        for batch in self._source.read_rows(source_table.ref, read_columns, cursor, batch_size, source_keys):
            source_rows = plan.transform_rows(batch.rows) if plan is not None else batch.rows
            target_rows = self._target.fetch_rows_by_keys(comparison_table, target_keys, source_rows)
            yield PrimaryKeyRangeBatch(comparison_table, source_rows, tuple(target_rows.values()))

    def sample_rows(
        self,
        side: str,
        table_schema: TableSchema,
        sample_size: int,
        position: SamplePosition = SamplePosition.FIRST,
    ) -> tuple[RowData, ...]:
        plan = self._plans.get(table_schema.ref)
        if side == "source":
            if plan is None:
                columns = writable_columns(table_schema)
                order_by = stable_order_columns(table_schema, columns)
                return self._source.sample_rows(table_schema.ref, columns, sample_size, order_by, position)
            read_columns = plan.read_columns or writable_columns(table_schema)
            order_by = stable_order_columns(plan.source_table, read_columns)
            return plan.transform_rows(self._source.sample_rows(plan.source_table.ref, read_columns, sample_size, order_by, position))
        if side == "target":
            target_table = plan.write_table if plan is not None else table_schema
            columns = writable_columns(target_table)
            order_by = stable_order_columns(target_table, columns)
            return self._target.sample_rows(target_table.ref, columns, sample_size, order_by, position)
        raise ValueError(f"Unknown validation side: {side}")
