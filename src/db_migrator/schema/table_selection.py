from __future__ import annotations

from db_migrator.schema.models import TableSchema


def writable_columns(table: TableSchema) -> tuple[str, ...]:
    return tuple(column.name for column in table.columns if not column.is_generated)


def stable_order_columns(table: TableSchema, columns: tuple[str, ...]) -> tuple[str, ...]:
    if table.primary_key is not None and table.primary_key.columns:
        return tuple(column for column in table.primary_key.columns if column in columns)
    return columns


def resume_keys(table: TableSchema, columns: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
    available = set(columns)
    primary = table.primary_key.columns if table.primary_key is not None else ()
    candidates = (primary,) if primary and available.issuperset(primary) else ()
    nonnullable = {column.name for column in table.columns if not column.nullable and column.name in available}
    return candidates + tuple(
        index.columns
        for index in table.indexes
        if index.unique and index.auto_create_candidate and index.columns and nonnullable.issuperset(index.columns)
    )


def key_columns_for_resume(table: TableSchema, columns: tuple[str, ...]) -> tuple[str, ...]:
    return next(iter(resume_keys(table, columns)), ())


def key_columns_for_upsert(table: TableSchema) -> tuple[str, ...]:
    if table.primary_key is not None and table.primary_key.columns:
        return table.primary_key.columns
    for index in table.indexes:
        if index.unique:
            return index.columns
    return ()
