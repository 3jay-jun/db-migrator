from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

from db_migrator.adapters.commit_receipts import SqlCommitReceipts
from db_migrator.config.models import AppConfig, SourceConfig, TargetConfig
from db_migrator.schema.models import RowData, SamplePosition, TableRef, TableSchema, WriteResult
from db_migrator.schema.column_plan import ColumnPlan


class ColumnPlanTargetAdapter:
    def __init__(self, target: Any, column_plans: dict[TableRef, ColumnPlan], *, config: AppConfig | None = None) -> None:
        self._target = target
        self._plans = column_plans
        self._receipts: SqlCommitReceipts | None = getattr(target, "commit_receipts", None)
        self._config = config

    def commit_identity(self, table: TableSchema) -> str | None:
        if self._receipts is None or self._config is None:
            return None
        plan = self._plan_for(table)
        payload = (
            _endpoint(self._config.source), _endpoint(self._config.target),
            self._config.migration.existing_table_policy,
            plan.target_table.ref.schema, plan.target_table.ref.name, plan.read_columns, plan.write_columns,
        )
        return sha256(json.dumps(payload).encode()).hexdigest()

    def prepare_commit_receipt(self, table: TableSchema, key: str) -> None:
        assert self._receipts is not None
        self._receipts.prepare(self._plan_for(table).target_table.ref, key)

    def record_commit_receipt(self, table: TableSchema, key: str, token: str) -> None:
        assert self._receipts is not None
        self._receipts.record(self._plan_for(table).target_table.ref, key, token)

    def has_commit_receipt(self, table: TableSchema, key: str, token: str) -> bool:
        assert self._receipts is not None
        return self._receipts.contains(self._plan_for(table).target_table.ref, key, token)

    def write_batch(self, table_schema: TableSchema, rows: tuple[RowData, ...]) -> WriteResult:
        plan = self._plan_for(table_schema)
        return self._target.write_batch(plan.write_table, plan.transform_rows(rows))

    def upsert_batch(self, table_schema: TableSchema, rows: tuple[RowData, ...], keys: tuple[str, ...]) -> WriteResult:
        plan = self._plan_for(table_schema)
        return self._target.upsert_batch(plan.write_table, plan.transform_rows(rows), plan.target_key_columns_for(keys))

    def fetch_rows_by_keys(self, table_schema: TableSchema, keys: tuple[str, ...], rows: tuple[RowData, ...]) -> Any:
        plan = self._plan_for(table_schema)
        return self._target.fetch_rows_by_keys(plan.write_table, plan.target_key_columns_for(keys), plan.transform_rows(rows))

    def count_rows(self, table: TableRef) -> int:
        plan = self._plans.get(table)
        return self._target.count_rows(plan.target_table.ref if plan is not None else table)

    def sample_rows(
        self,
        table: TableRef,
        columns: tuple[str, ...],
        sample_size: int,
        order_by: tuple[str, ...],
        position: SamplePosition = SamplePosition.FIRST,
    ) -> tuple[RowData, ...]:
        plan = self._plans.get(table)
        target_table = plan.target_table if plan is not None else None
        return self._target.sample_rows(
            target_table.ref if target_table is not None else table,
            columns,
            sample_size,
            order_by,
            position,
        )

    def begin_sync_keys(self, table_schema: TableSchema, keys: tuple[str, ...]) -> None:
        plan = self._plan_for(table_schema)
        self._target.begin_sync_keys(plan.target_table, plan.target_key_columns_for(keys))

    def record_sync_keys(self, table_schema: TableSchema, rows: tuple[RowData, ...], keys: tuple[str, ...]) -> None:
        plan = self._plan_for(table_schema)
        self._target.record_sync_keys(plan.target_table, plan.transform_rows(rows), plan.target_key_columns_for(keys))

    def delete_rows_not_in_sync_keys(self, table_schema: TableSchema, keys: tuple[str, ...]) -> int:
        plan = self._plan_for(table_schema)
        return self._target.delete_rows_not_in_sync_keys(plan.target_table, plan.target_key_columns_for(keys))

    def end_sync_keys(self, table_schema: TableSchema) -> None:
        self._target.end_sync_keys(self._plan_for(table_schema).target_table)

    def commit(self) -> None:
        self._target.commit()

    def rollback(self) -> None:
        self._target.rollback()

    def close(self) -> None:
        close = getattr(self._target, "close", None)
        if callable(close):
            close()

    def _plan_for(self, table_schema: TableSchema) -> ColumnPlan:
        try:
            return self._plans[table_schema.ref]
        except KeyError as exc:
            raise ValueError(f"Column plan is missing for table: {table_schema.ref.schema}.{table_schema.ref.name}") from exc


def _endpoint(config: SourceConfig | TargetConfig) -> tuple[object, ...]:
    tunnel = config.tunnel
    via = (tunnel.ssh_host, tunnel.ssh_port, tunnel.remote_host, tunnel.remote_port) if tunnel.enabled else None
    return (config.dbms.value, config.host, config.port, config.database, via)
