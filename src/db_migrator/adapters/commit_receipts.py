from __future__ import annotations

from typing import Any, Callable

from db_migrator.adapters.error_detail import safe_error_detail
from db_migrator.config.models import Dbms
from db_migrator.schema.dialect import qualified_table_name
from db_migrator.schema.models import TableRef
from db_migrator.schema.table_mapping import COMMIT_RECEIPT_TABLE


class CommitReceiptError(RuntimeError):
    pass


class SqlCommitReceipts:
    def __init__(
        self,
        dbms: Dbms,
        execute_ddl: Callable[[str], Any],
        write_connection: Callable[[], Any],
        read_connection: Callable[[], Any],
    ) -> None:
        self._dbms = dbms
        self._execute_ddl = execute_ddl
        self._write_connection = write_connection
        self._read_connection = read_connection
        self._prepared_schemas: set[str] = set()

    def prepare(self, table: TableRef, checkpoint_key: str) -> None:
        ledger = self._qualified_ledger(table)
        try:
            if table.schema not in self._prepared_schemas:
                engine = "" if self._dbms is Dbms.POSTGRESQL else " ENGINE=InnoDB"
                if not self._ledger_exists(table.schema):
                    try:
                        self._execute_ddl(f"""
                            CREATE TABLE IF NOT EXISTS {ledger} (
                                checkpoint_key varchar(64) PRIMARY KEY,
                                receipt_token varchar(32) NOT NULL
                            ){engine}
                        """)
                    except Exception:
                        # Parallel table workers can initialize the same schema.
                        if not self._ledger_exists(table.schema):
                            raise
                self._prepared_schemas.add(table.schema)
            if self._dbms is not Dbms.POSTGRESQL:
                with self._read_connection().cursor() as cursor:
                    cursor.execute(
                        "SELECT engine FROM information_schema.tables WHERE table_schema = %s AND table_name IN (%s, %s)",
                        (table.schema, table.name, COMMIT_RECEIPT_TABLE),
                    )
                    if tuple(row[0] for row in cursor.fetchall()) != ("InnoDB", "InnoDB"):
                        raise CommitReceiptError(f"Crash-safe checkpoints require InnoDB for {table.schema}.{table.name}.")
            conflict = (
                "ON CONFLICT (checkpoint_key) DO NOTHING" if self._dbms is Dbms.POSTGRESQL
                else "ON DUPLICATE KEY UPDATE checkpoint_key = VALUES(checkpoint_key)"
            )
            with self._read_connection().cursor() as cursor:
                cursor.execute(
                    f"INSERT INTO {ledger} (checkpoint_key, receipt_token) VALUES (%s, '') {conflict}",
                    (checkpoint_key,),
                )
        except CommitReceiptError:
            raise
        except Exception as exc:
            raise CommitReceiptError(f"Could not prepare target commit receipts in {table.schema}: {safe_error_detail(exc)}") from exc

    def record(self, table: TableRef, checkpoint_key: str, token: str) -> None:
        ledger = self._qualified_ledger(table)
        with self._write_connection().cursor() as cursor:
            cursor.execute(
                f"UPDATE {ledger} SET receipt_token = %s WHERE checkpoint_key = %s",
                (token, checkpoint_key),
            )
            if cursor.rowcount != 1:
                raise CommitReceiptError(f"Target commit receipt row is missing for {table.schema}.{table.name}.")

    def contains(self, table: TableRef, checkpoint_key: str, token: str) -> bool:
        ledger = self._qualified_ledger(table)
        try:
            # A locking read waits for a possibly still-running target commit to resolve.
            connection = self._write_connection()
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT receipt_token FROM {ledger} WHERE checkpoint_key = %s FOR UPDATE",
                    (checkpoint_key,),
                )
                row = cursor.fetchone()
            connection.rollback()
        except Exception as exc:
            raise CommitReceiptError(
                f"Could not read the pending commit receipt for {table.schema}.{table.name}: {safe_error_detail(exc)}"
            ) from exc
        if row is None:
            raise CommitReceiptError(f"Target commit receipt row is missing for {table.schema}.{table.name}.")
        return (row["receipt_token"] if isinstance(row, dict) else row[0]) == token

    def _qualified_ledger(self, table: TableRef) -> str:
        if table.name.casefold() == COMMIT_RECEIPT_TABLE:
            raise CommitReceiptError(f"{COMMIT_RECEIPT_TABLE} is reserved for target commit receipts.")
        return qualified_table_name(self._dbms, table.schema, COMMIT_RECEIPT_TABLE)

    def _ledger_exists(self, schema: str) -> bool:
        with self._read_connection().cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s",
                (schema, COMMIT_RECEIPT_TABLE),
            )
            return cursor.fetchone() is not None
