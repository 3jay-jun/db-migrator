from __future__ import annotations

from collections.abc import Callable
from operator import eq

from db_migrator.schema.models import RowData


def _identity(_column: str, value: object) -> object:
    return value


def classify_rows_by_key(
    rows: tuple[RowData, ...],
    target_rows: dict[tuple[object, ...], RowData],
    keys: tuple[str, ...],
    columns: tuple[str, ...],
    *,
    normalize: Callable[[str, object], object] = _identity,
    values_equal: Callable[[object, object], bool] = eq,
) -> tuple[tuple[RowData, ...], tuple[RowData, ...], tuple[RowData, ...]]:
    if normalize is not _identity:
        target_rows = {
            tuple(normalize(column, value) for column, value in zip(keys, key, strict=True)): row
            for key, row in target_rows.items()
        }
    inserts: list[RowData] = []
    updates: list[RowData] = []
    unchanged: list[RowData] = []
    for row in rows:
        key = tuple(normalize(column, row.get(column)) for column in keys)
        target_row = target_rows.get(key)
        if target_row is None:
            inserts.append(row)
        elif all(values_equal(normalize(column, row.get(column)), normalize(column, target_row.get(column))) for column in columns):
            unchanged.append(row)
        else:
            updates.append(row)
    return tuple(inserts), tuple(updates), tuple(unchanged)
