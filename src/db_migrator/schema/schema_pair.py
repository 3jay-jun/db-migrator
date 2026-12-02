from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum

from db_migrator.config.models import AppConfig, SourceOnlyColumnAction
from db_migrator.schema.column_plan import ColumnPlan, build_column_plan
from db_migrator.schema.models import SchemaSnapshot, TableRef, TableSchema
from db_migrator.schema.table_mapping import TableMappingResolver, table_key


class SchemaOrigin(StrEnum):
    TARGET_EXISTING = "target_existing"
    SOURCE_MAPPED = "source_mapped"


@dataclass(frozen=True)
class ResolvedTablePair:
    source_table: TableSchema
    target_table: TableSchema
    schema_origin: SchemaOrigin
    column_plan: ColumnPlan
    create_column_plan: ColumnPlan | None = None

    @property
    def target_exists(self) -> bool:
        return self.schema_origin is SchemaOrigin.TARGET_EXISTING


@dataclass(frozen=True)
class SchemaPairPlan:
    pairs: tuple[ResolvedTablePair, ...]
    target_only_tables: tuple[TableSchema, ...] = ()

    @property
    def source_snapshot(self) -> SchemaSnapshot:
        return SchemaSnapshot(tables=tuple(pair.source_table for pair in self.pairs))

    @property
    def target_snapshot(self) -> SchemaSnapshot:
        return SchemaSnapshot(tables=tuple(pair.target_table for pair in self.pairs))

    @property
    def expected_target_snapshot(self) -> SchemaSnapshot:
        plans = {pair.source_table.ref: pair.create_column_plan or pair.column_plan for pair in self.pairs}
        renames = {ref: dict(plan.renamed_columns) for ref, plan in plans.items()}
        tables: list[TableSchema] = []
        for pair in self.pairs:
            table = plans[pair.source_table.ref].target_table
            foreign_keys = []
            for source_fk, mapped_fk in zip(pair.source_table.foreign_keys, table.foreign_keys, strict=True):
                parent_renames = renames.get(source_fk.referenced_table, {})
                foreign_keys.append(replace(
                    mapped_fk,
                    referenced_columns=tuple(parent_renames.get(column, column) for column in mapped_fk.referenced_columns),
                ))
            tables.append(replace(table, foreign_keys=tuple(foreign_keys)))
        return SchemaSnapshot(tables=tuple(tables))

    @property
    def column_plans(self) -> dict[TableRef, ColumnPlan]:
        return {pair.source_table.ref: pair.column_plan for pair in self.pairs}


class SchemaPairResolver:
    def __init__(self, config: AppConfig) -> None:
        self._config = config
        self._table_mapping = TableMappingResolver(config)

    def resolve(
        self,
        *,
        source_snapshot: SchemaSnapshot,
        target_snapshot: SchemaSnapshot | None = None,
    ) -> SchemaPairPlan:
        target_tables = _target_table_index(target_snapshot)
        pairs: list[ResolvedTablePair] = []
        for source_table in source_snapshot.tables:
            mapped_target_table = self._table_mapping.target_schema_for(source_table)
            table_config = self._config.tables.get(table_key(source_table))
            if table_config is not None:
                ignored_columns = {
                    name for name, action in table_config.source_only_columns.items()
                    if action in {SourceOnlyColumnAction.IGNORE, SourceOnlyColumnAction.MANUAL}
                }
                key_columns = set(mapped_target_table.primary_key.columns if mapped_target_table.primary_key else ())
                omitted_columns = ignored_columns - key_columns
                mapped_target_table = replace(
                    mapped_target_table,
                    columns=tuple(column for column in mapped_target_table.columns if column.name not in omitted_columns),
                )
            existing_target_table = target_tables.get(_table_key(mapped_target_table.ref))
            schema_origin = SchemaOrigin.TARGET_EXISTING if existing_target_table is not None else SchemaOrigin.SOURCE_MAPPED
            target_table = existing_target_table or mapped_target_table
            create_column_plan = build_column_plan(
                config=self._config,
                source_table=source_table,
                target_table=mapped_target_table,
            )
            pairs.append(
                ResolvedTablePair(
                    source_table=source_table,
                    target_table=target_table,
                    schema_origin=schema_origin,
                    column_plan=build_column_plan(config=self._config, source_table=source_table, target_table=target_table),
                    create_column_plan=create_column_plan,
                )
            )
        matched_target_keys = {_table_key(pair.target_table.ref) for pair in pairs}
        target_only_tables = tuple(
            table
            for key, table in sorted(target_tables.items(), key=lambda item: item[0])
            if key not in matched_target_keys
        )
        return SchemaPairPlan(pairs=tuple(pairs), target_only_tables=target_only_tables)


def _target_table_index(snapshot: SchemaSnapshot | None) -> dict[tuple[str, str], TableSchema]:
    if snapshot is None:
        return {}
    return {_table_key(table.ref): table for table in snapshot.tables}


def _table_key(table: TableRef) -> tuple[str, str]:
    return (table.schema, table.name)
