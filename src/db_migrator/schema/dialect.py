from __future__ import annotations

from db_migrator.config.models import Dbms, WatermarkConfig
from db_migrator.schema.models import WatermarkPartition


def quote_identifier(dbms: Dbms, identifier: str) -> str:
    if dbms in {Dbms.MYSQL, Dbms.MARIADB}:
        return quote_mysql_identifier(identifier)
    if dbms is Dbms.POSTGRESQL:
        return quote_postgres_identifier(identifier)
    raise ValueError(f"Unsupported DBMS for identifier quoting: {dbms.value}")


def quote_mysql_identifier(identifier: str) -> str:
    return f"`{identifier.replace('`', '``')}`"


def quote_postgres_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def qualified_table_name(dbms: Dbms, schema: str, table: str) -> str:
    return f"{quote_identifier(dbms, schema)}.{quote_identifier(dbms, table)}"


def watermark_where_clause(
    dbms: Dbms, watermark: WatermarkConfig, partition: WatermarkPartition,
) -> tuple[str, tuple[str, ...]]:
    column = quote_identifier(dbms, watermark.column)
    if partition is WatermarkPartition.NULL:
        return f"WHERE {column} IS NULL", ()
    if partition is WatermarkPartition.BEFORE_START:
        if watermark.start_value is None:
            raise ValueError("A start watermark is required to check earlier rows.")
        return f"WHERE {column} < %s", (watermark.start_value,)

    clauses, params = [], []
    if watermark.start_value is not None:
        clauses.append(f"{column} >= %s")
        params.append(watermark.start_value)
    if watermark.end_value is not None:
        clauses.append(f"{column} < %s")
        params.append(watermark.end_value)
    return ("WHERE " + " AND ".join(clauses), tuple(params)) if clauses else ("", ())
