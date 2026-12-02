from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from typing import Any

from db_migrator.schema.models import CursorStrategy, ReadCursor, RowBatch, TableRef


RESUMABLE_CHECKPOINT_STATUSES = ("completed", "failed", "cancelled", "checkpoint_failed_after_commit")


_CURSOR_VERSION = 1


@dataclass(frozen=True)
class BatchCheckpoint:
    job_id: str
    table: TableRef
    batch_number: int
    committed_rows: int
    next_offset: int | None
    status: str
    cursor_strategy: str = CursorStrategy.OFFSET.value
    key_columns: tuple[str, ...] = ()
    last_key_values: tuple[Any, ...] = ()
    message: str | None = None
    cursor_version: int = _CURSOR_VERSION

    @property
    def next_cursor(self) -> ReadCursor:
        if self.cursor_strategy == CursorStrategy.KEYSET.value:
            return ReadCursor.keyset_cursor(
                key_columns=self.key_columns,
                last_key_values=self.last_key_values,
                offset=self.next_offset or 0,
            )
        return ReadCursor.offset_cursor(self.next_offset or 0)


@dataclass(frozen=True)
class PendingCommit:
    target_identity: str
    checkpoint_key: str
    token: str
    batch_number: int
    previous_cursor: ReadCursor
    cursor: ReadCursor


class CheckpointStore:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def save_batch_success(self, job_id: str, batch: RowBatch) -> BatchCheckpoint:
        return self.save_batch_successes(job_id, (batch,))[0]

    def save_batch_successes(
        self, job_id: str, batches: tuple[RowBatch, ...], *, pending: PendingCommit | None = None,
    ) -> tuple[BatchCheckpoint, ...]:
        checkpoints: list[BatchCheckpoint] = []
        for batch in batches:
            cursor = batch.completed_cursor
            checkpoints.append(
                BatchCheckpoint(
                    job_id=job_id,
                    table=batch.table,
                    batch_number=batch.batch_number,
                    committed_rows=batch.row_count,
                    next_offset=cursor.offset,
                    status="completed",
                    cursor_strategy=cursor.strategy.value,
                    key_columns=cursor.key_columns,
                    last_key_values=cursor.last_key_values,
                )
            )
        committed = tuple(checkpoints)
        self._insert_checkpoints(committed, pending=pending)
        return committed

    def commit_key(self, job_id: str, table: TableRef, target_identity: str) -> str:
        # Scope the target row to this local checkpoint and mapped table.
        payload = json.dumps((str(self._db_path.resolve()), job_id, table.schema, table.name, target_identity))
        return sha256(payload.encode()).hexdigest()

    def save_commit_intent(self, job_id: str, table: TableRef, pending: PendingCommit) -> None:
        cursor = pending.cursor
        with closing(sqlite3.connect(self._db_path)) as connection, connection:
            connection.execute(
                """
                insert into pending_target_commits (
                    job_id, schema_name, table_name, target_identity, checkpoint_key, receipt_token,
                    batch_number, previous_cursor_json, next_offset, cursor_strategy, key_columns_json, last_key_values_json
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id, table.schema, table.name, pending.target_identity, pending.checkpoint_key, pending.token,
                    pending.batch_number, json.dumps(asdict(pending.previous_cursor), default=str), cursor.offset, cursor.strategy.value,
                    json.dumps(cursor.key_columns), json.dumps(cursor.last_key_values, default=str),
                ),
            )

    def pending_commit_for(self, job_id: str, table: TableRef) -> PendingCommit | None:
        with closing(sqlite3.connect(self._db_path)) as connection:
            row = connection.execute(
                """
                select target_identity, checkpoint_key, receipt_token, batch_number, previous_cursor_json, next_offset,
                       cursor_strategy, key_columns_json, last_key_values_json
                from pending_target_commits where job_id = ? and schema_name = ? and table_name = ?
                """,
                (job_id, table.schema, table.name),
            ).fetchone()
        if row is None:
            return None
        identity, key, token, batch, previous_json, offset, strategy, keys, values = row
        previous = json.loads(previous_json)
        previous_cursor = ReadCursor(
            strategy=CursorStrategy(previous["strategy"]), offset=previous["offset"],
            key_columns=tuple(previous["key_columns"]), last_key_values=tuple(previous["last_key_values"]),
        )
        cursor = (
            ReadCursor.keyset_cursor(key_columns=_loads_tuple(keys), last_key_values=_loads_tuple(values), offset=offset)
            if strategy == CursorStrategy.KEYSET.value else ReadCursor.offset_cursor(offset)
        )
        return PendingCommit(identity, key, token, batch, previous_cursor, cursor)

    def recover_commit_intent(self, job_id: str, table: TableRef, pending: PendingCommit, cursor: ReadCursor) -> None:
        # Retain retry eligibility until the remainder of the table has been processed.
        checkpoint = BatchCheckpoint(
            job_id=job_id, table=table, batch_number=pending.batch_number, committed_rows=0,
            next_offset=cursor.offset, status="failed", cursor_strategy=cursor.strategy.value,
            key_columns=cursor.key_columns, last_key_values=cursor.last_key_values,
            message="Recovered interrupted target commit.",
        )
        self._insert_checkpoints((checkpoint,), pending=pending)

    def save_batch_failure(self, job_id: str, batch: RowBatch, message: str) -> BatchCheckpoint:
        return self.save_table_failure(job_id, batch.table, batch.batch_number, batch.failure_cursor, message)

    def save_table_failure(
        self, job_id: str, table: TableRef, batch_number: int, cursor: ReadCursor, message: str,
    ) -> BatchCheckpoint:
        return self._save_incomplete_table(job_id, table, batch_number, cursor, "failed", message)

    def save_checkpoint_failure_after_commit(self, job_id: str, batch: RowBatch, message: str) -> BatchCheckpoint:
        next_cursor = batch.completed_cursor
        checkpoint = BatchCheckpoint(
            job_id=job_id,
            table=batch.table,
            batch_number=batch.batch_number,
            committed_rows=batch.row_count,
            next_offset=next_cursor.offset,
            status="checkpoint_failed_after_commit",
            cursor_strategy=next_cursor.strategy.value,
            key_columns=next_cursor.key_columns,
            last_key_values=next_cursor.last_key_values,
            message=message,
        )
        self._insert_checkpoint(checkpoint)
        return checkpoint

    def save_table_cancelled(
        self,
        job_id: str,
        table: TableRef,
        batch_number: int,
        next_offset: int | None,
        message: str,
        cursor: ReadCursor | None = None,
    ) -> BatchCheckpoint:
        return self._save_incomplete_table(
            job_id, table, batch_number, cursor or ReadCursor.offset_cursor(next_offset or 0), "cancelled", message,
        )

    def _save_incomplete_table(
        self, job_id: str, table: TableRef, batch_number: int, cursor: ReadCursor, status: str, message: str,
    ) -> BatchCheckpoint:
        checkpoint = BatchCheckpoint(
            job_id=job_id,
            table=table,
            batch_number=batch_number,
            committed_rows=0,
            next_offset=cursor.offset,
            status=status,
            cursor_strategy=cursor.strategy.value,
            key_columns=cursor.key_columns,
            last_key_values=cursor.last_key_values,
            message=message,
        )
        self._insert_checkpoint(checkpoint)
        return checkpoint

    def save_table_completed(
        self,
        job_id: str,
        table: TableRef,
        batch_number: int,
        next_offset: int | None,
        committed_rows: int,
        cursor: ReadCursor | None = None,
        *,
        pending: PendingCommit | None = None,
    ) -> BatchCheckpoint:
        saved_cursor = cursor or ReadCursor.offset_cursor(next_offset or 0)
        checkpoint = BatchCheckpoint(
            job_id=job_id,
            table=table,
            batch_number=batch_number,
            committed_rows=committed_rows,
            next_offset=saved_cursor.offset,
            status="table_completed",
            cursor_strategy=saved_cursor.strategy.value,
            key_columns=saved_cursor.key_columns,
            last_key_values=saved_cursor.last_key_values,
        )
        self._insert_checkpoints((checkpoint,), pending=pending)
        return checkpoint

    def list_checkpoints(self, job_id: str) -> list[BatchCheckpoint]:
        with sqlite3.connect(self._db_path) as connection:
            rows = connection.execute(
                """
                select job_id, schema_name, table_name, batch_number, committed_rows, next_offset, status,
                       cursor_strategy, key_columns_json, last_key_values_json, message, cursor_version
                from batch_checkpoints
                where job_id = ?
                order by schema_name, table_name, batch_number
                """,
                (job_id,),
            ).fetchall()
        return [
            BatchCheckpoint(
                job_id=row[0],
                table=TableRef(schema=row[1], name=row[2]),
                batch_number=row[3],
                committed_rows=row[4],
                next_offset=row[5],
                status=row[6],
                cursor_strategy=row[7],
                key_columns=_loads_tuple(row[8]),
                last_key_values=_loads_tuple(row[9]),
                message=row[10],
                cursor_version=row[11],
            )
            for row in rows
        ]

    def latest_checkpoint_for_table(self, job_id: str, table: TableRef, *, committed_only: bool = False) -> BatchCheckpoint | None:
        with sqlite3.connect(self._db_path) as connection:
            row = connection.execute(
                """
                select job_id, schema_name, table_name, batch_number, committed_rows, next_offset, status,
                       cursor_strategy, key_columns_json, last_key_values_json, message, cursor_version
                from batch_checkpoints
                where job_id = ?
                  and schema_name = ?
                  and table_name = ?
                  and (? = 0 or status in ('completed', 'checkpoint_failed_after_commit'))
                order by id desc
                limit 1
                """,
                (job_id, table.schema, table.name, committed_only),
            ).fetchone()
        if row is None:
            return None
        return BatchCheckpoint(
            job_id=row[0],
            table=TableRef(schema=row[1], name=row[2]),
            batch_number=row[3],
            committed_rows=row[4],
            next_offset=row[5],
            status=row[6],
            cursor_strategy=row[7],
            key_columns=_loads_tuple(row[8]),
            last_key_values=_loads_tuple(row[9]),
            message=row[10],
            cursor_version=row[11],
        )

    def failed_tables(self, job_id: str) -> tuple[TableRef, ...]:
        return self._recoverable_tables(job_id, ("failed",))

    def resumable_tables(self, job_id: str) -> tuple[TableRef, ...]:
        return self._recoverable_tables(job_id, RESUMABLE_CHECKPOINT_STATUSES)

    def _recoverable_tables(self, job_id: str, statuses: tuple[str, ...]) -> tuple[TableRef, ...]:
        with closing(sqlite3.connect(self._db_path)) as connection:
            rows = connection.execute(
                "select schema_name, table_name from pending_target_commits where job_id = ?", (job_id,),
            ).fetchall()
        tables = set(self._tables_with_latest_status(job_id, statuses))
        tables.update(TableRef(schema, name) for schema, name in rows)
        return tuple(sorted(tables, key=lambda table: (table.schema, table.name)))

    def _tables_with_latest_status(self, job_id: str, statuses: tuple[str, ...]) -> tuple[TableRef, ...]:
        placeholders = ", ".join("?" for _ in statuses)
        with sqlite3.connect(self._db_path) as connection:
            rows = connection.execute(
                f"""
                select c.schema_name, c.table_name
                from batch_checkpoints c
                join (
                    select schema_name, table_name, max(id) as latest_id
                    from batch_checkpoints
                    where job_id = ?
                    group by schema_name, table_name
                ) latest
                  on latest.latest_id = c.id
                where c.job_id = ?
                  and c.status in ({placeholders})
                order by c.schema_name, c.table_name
                """,
                (job_id, job_id, *statuses),
            ).fetchall()
        return tuple(TableRef(schema=row[0], name=row[1]) for row in rows)

    def _initialize(self) -> None:
        with sqlite3.connect(self._db_path) as connection:
            connection.execute(
                """
                create table if not exists batch_checkpoints (
                    id integer primary key autoincrement,
                    job_id text not null,
                    schema_name text not null,
                    table_name text not null,
                    batch_number integer not null,
                    committed_rows integer not null,
                    next_offset integer,
                    status text not null,
                    cursor_strategy text not null default 'offset',
                    key_columns_json text not null default '[]',
                    last_key_values_json text not null default '[]',
                    message text,
                    cursor_version integer not null default 0,
                    saved_at text not null
                )
                """
            )
            _ensure_column(connection, "batch_checkpoints", "cursor_strategy", "text not null default 'offset'")
            _ensure_column(connection, "batch_checkpoints", "key_columns_json", "text not null default '[]'")
            _ensure_column(connection, "batch_checkpoints", "last_key_values_json", "text not null default '[]'")
            _ensure_column(connection, "batch_checkpoints", "cursor_version", "integer not null default 0")
            connection.execute(
                """
                create index if not exists idx_batch_checkpoints_job_table
                on batch_checkpoints (job_id, schema_name, table_name, batch_number)
                """
            )
            connection.execute(
                """
                create table if not exists pending_target_commits (
                    job_id text not null,
                    schema_name text not null,
                    table_name text not null,
                    target_identity text not null,
                    checkpoint_key text not null,
                    receipt_token text not null,
                    batch_number integer not null,
                    previous_cursor_json text not null,
                    next_offset integer not null,
                    cursor_strategy text not null,
                    key_columns_json text not null,
                    last_key_values_json text not null,
                    primary key (job_id, schema_name, table_name)
                )
                """
            )

    def _insert_checkpoint(self, checkpoint: BatchCheckpoint) -> None:
        self._insert_checkpoints((checkpoint,))

    def _insert_checkpoints(self, checkpoints: tuple[BatchCheckpoint, ...], *, pending: PendingCommit | None = None) -> None:
        with closing(sqlite3.connect(self._db_path)) as connection, connection:
            connection.executemany(
                """
                insert into batch_checkpoints (
                    job_id,
                    schema_name,
                    table_name,
                    batch_number,
                    committed_rows,
                    next_offset,
                    status,
                    cursor_strategy,
                    key_columns_json,
                    last_key_values_json,
                    message,
                    cursor_version,
                    saved_at
                )
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ((
                    checkpoint.job_id,
                    checkpoint.table.schema,
                    checkpoint.table.name,
                    checkpoint.batch_number,
                    checkpoint.committed_rows,
                    checkpoint.next_offset,
                    checkpoint.status,
                    checkpoint.cursor_strategy,
                    json.dumps(checkpoint.key_columns, ensure_ascii=False),
                    json.dumps(checkpoint.last_key_values, ensure_ascii=False, default=str),
                    checkpoint.message,
                    checkpoint.cursor_version,
                    datetime.now(timezone.utc).isoformat(),
                ) for checkpoint in checkpoints),
            )
            if pending is not None:
                checkpoint = checkpoints[-1]
                deleted = connection.execute(
                    """
                    delete from pending_target_commits where job_id = ? and schema_name = ? and table_name = ?
                    and receipt_token = ?
                    """,
                    (checkpoint.job_id, checkpoint.table.schema, checkpoint.table.name, pending.token),
                )
                if deleted.rowcount != 1:
                    raise RuntimeError("Pending target commit changed before saving the SQLite checkpoint.")


def _ensure_column(connection: sqlite3.Connection, table_name: str, column_name: str, definition: str) -> None:
    columns = {row[1] for row in connection.execute(f"pragma table_info({table_name})").fetchall()}
    if column_name not in columns:
        connection.execute(f"alter table {table_name} add column {column_name} {definition}")


def _loads_tuple(raw_value: str | None) -> tuple[Any, ...]:
    if not raw_value:
        return ()
    value = json.loads(raw_value)
    if not isinstance(value, list):
        return ()
    return tuple(value)
