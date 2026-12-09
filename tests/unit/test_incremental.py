from collections.abc import Iterator
from pathlib import Path

import pytest

from db_migrator.config.loader import load_config
from db_migrator.config.models import IncrementalConfig, MigrationConfig, WatermarkConfig
from db_migrator.core.incremental import IncrementalRollbackError, migrate_incremental_tables
from db_migrator.reports.incremental_report import write_incremental_report
from db_migrator.schema.models import ReadCursor, RowBatch, RowData, TableRef, TableSchema, WatermarkPartition, WriteResult
from db_migrator.schema.snapshot_io import load_schema_snapshot_from_json


class FakeIncrementalSource:
    def __init__(self, rows_by_table: dict[str, list[dict]]) -> None:
        self.rows_by_table = rows_by_table
        self.calls: list[tuple[str, str, int]] = []

    def read_incremental_rows(
        self,
        table: TableRef,
        columns: tuple[str, ...],
        watermark: WatermarkConfig,
        batch_size: int,
        *,
        partition: WatermarkPartition = WatermarkPartition.WINDOW,
    ) -> Iterator[RowBatch]:
        self.calls.append((table.name, watermark.column, batch_size))
        rows = [row for row in self.rows_by_table.get(table.name, []) if self._matches(row[watermark.column], watermark, partition)]
        for index in range(0, len(rows), batch_size):
            chunk = tuple({column: row.get(column) for column in columns} for row in rows[index : index + batch_size])
            yield RowBatch(
                table=table,
                rows=chunk,
                batch_number=index // batch_size + 1,
                start_offset=index,
                next_cursor=ReadCursor(offset=index + len(chunk)),
            )

    @staticmethod
    def _matches(value: object, watermark: WatermarkConfig, partition: WatermarkPartition) -> bool:
        if partition is WatermarkPartition.NULL:
            return value is None
        if partition is WatermarkPartition.BEFORE_START:
            return value is not None and watermark.start_value is not None and str(value) < watermark.start_value
        if watermark.start_value is None and watermark.end_value is None:
            return True
        return value is not None and (
            (watermark.start_value is None or str(value) >= watermark.start_value)
            and (watermark.end_value is None or str(value) < watermark.end_value)
        )


class FakeIncrementalTarget:
    def __init__(self) -> None:
        self.upserts: list[tuple[str, tuple[str, ...], tuple[dict, ...]]] = []
        self.commit_count = 0
        self.rows_by_key: dict[tuple[object, ...], RowData] = {}

    def upsert_batch(self, table_schema, rows: tuple[dict, ...], keys: tuple[str, ...]) -> WriteResult:
        self.upserts.append((table_schema.ref.name, keys, rows))
        return WriteResult(success=True, rows_written=len(rows), message="upserted")

    def commit(self) -> None:
        self.commit_count += 1

    def rollback(self) -> None:
        return None

    def fetch_rows_by_keys(self, table_schema: TableSchema, keys: tuple[str, ...], rows: tuple[RowData, ...]) -> dict[tuple[object, ...], RowData]:
        return self.rows_by_key


class FailingIncrementalTarget(FakeIncrementalTarget):
    def __init__(self, failure: str, *, fail_rollback: bool = False) -> None:
        super().__init__()
        self.failure = failure
        self.fail_rollback = fail_rollback
        self.pending: list[tuple[str, int]] = []
        self.committed: list[tuple[str, int]] = []
        self.rollbacks = 0

    def upsert_batch(self, table_schema: TableSchema, rows: tuple[RowData, ...], keys: tuple[str, ...]) -> WriteResult:
        name = table_schema.ref.name
        self.pending.extend((name, row["id"]) for row in rows)
        if ("users", 4) in self.pending:
            if self.failure == "write_result":
                return WriteResult(success=False, rows_written=0, message="write rejected")
            if self.failure == "write_exception":
                raise ValueError("write failed")
            if self.failure == "cancelled":
                raise KeyboardInterrupt
        return super().upsert_batch(table_schema, rows, keys)

    def commit(self) -> None:
        lost_acknowledgement = self.failure == "commit_exception" and ("users", 4) in self.pending
        self.committed.extend(self.pending)
        self.pending.clear()
        super().commit()
        if lost_acknowledgement:
            raise ValueError("commit acknowledgement lost")

    def rollback(self) -> None:
        self.rollbacks += 1
        if self.fail_rollback:
            raise ValueError("rollback failed")
        self.pending.clear()


def test_incremental_config_defaults_disabled() -> None:
    config = load_config(None)

    assert config.incremental.enabled is False


def test_incremental_config_loads_watermarks() -> None:
    config = load_config(Path("tests/fixtures/incremental_config.yml"))

    assert config.incremental.enabled is True
    assert config.incremental.watermarks["users"].column == "created_at"


def test_incremental_migration_upserts_configured_tables_and_skips_missing_watermark() -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    source = FakeIncrementalSource(
        {
            "users": [
                {"id": 1, "email": "a@example.com", "profile": {}, "created_at": "2026-01-01"},
                {"id": 2, "email": "b@example.com", "profile": {}, "created_at": "2026-01-02"},
            ]
        }
    )
    target = FakeIncrementalTarget()

    report = migrate_incremental_tables(
        job_id="job-1",
        tables=snapshot.tables,
        source=source,
        target=target,
        migration_config=MigrationConfig(batch_size=1, commit_interval=1),
        incremental_config=IncrementalConfig(
            enabled=True,
            watermarks={"users": WatermarkConfig(column="created_at", start_value="2026-01-01")},
        ),
    )

    assert report.rows_upserted == 2
    assert report.tables[0].watermark_start_value == "2026-01-01"
    assert report.tables[0].watermark_end_value is None
    assert report.tables[0].upsert_keys == ("id",)
    assert target.upserts[0][1] == ("id",)
    assert [table.status for table in report.tables] == ["completed", "skipped"]
    assert report.delete_sync_supported is False


def test_incremental_migration_commits_by_uncommitted_rows() -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    source = FakeIncrementalSource(
        {
            "users": [
                {"id": 1, "email": "a@example.com", "profile": {}, "created_at": "2026-01-01"},
                {"id": 2, "email": "b@example.com", "profile": {}, "created_at": "2026-01-02"},
                {"id": 3, "email": "c@example.com", "profile": {}, "created_at": "2026-01-03"},
                {"id": 4, "email": "d@example.com", "profile": {}, "created_at": "2026-01-04"},
                {"id": 5, "email": "e@example.com", "profile": {}, "created_at": "2026-01-05"},
            ]
        }
    )
    target = FakeIncrementalTarget()

    report = migrate_incremental_tables(
        job_id="job-1",
        tables=(snapshot.tables[0],),
        source=source,
        target=target,
        migration_config=MigrationConfig(batch_size=1, commit_interval=2),
        incremental_config=IncrementalConfig(
            enabled=True,
            watermarks={"users": WatermarkConfig(column="created_at", start_value="2026-01-01")},
        ),
    )

    assert report.rows_upserted == 5
    assert target.commit_count == 3


@pytest.mark.parametrize("repair", [False, True])
def test_incremental_checks_null_and_earlier_rows_before_current_window(repair: bool) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    matching = {"id": 1, "created_at": "2026-01-01", "email": "same", "profile": {"consent": True}}
    source = FakeIncrementalSource({"users": [
        matching,
        {"id": 2, "created_at": "2026-01-02", "email": "late"},
        {"id": 3, "created_at": None, "email": "changed"},
        {"id": 4, "created_at": "2026-01-03", "email": "current"},
        {"id": 5, "created_at": "2026-01-04", "email": "next"},
    ]})
    target = FakeIncrementalTarget()
    target.rows_by_key = {(1,): {**matching, "profile": '{ "consent": true }'}, (3,): {"id": 3, "created_at": None, "email": "old"}}

    result = migrate_incremental_tables(
        job_id="job-1",
        tables=(snapshot.tables[0],),
        source=source,
        target=target,
        migration_config=MigrationConfig(batch_size=2),
        incremental_config=IncrementalConfig(watermarks={"users": WatermarkConfig(
            column="created_at", start_value="2026-01-03", end_value="2026-01-04",
        )}),
        repair_watermark_gaps=repair,
    ).tables[0]

    assert (result.null_watermark_gaps, result.before_start_gaps) == (1, 1)
    assert result.status == ("completed" if repair else "failed")
    assert result.watermark_rows_repaired == (2 if repair else 0)
    assert [row["id"] for _, _, rows in target.upserts for row in rows] == ([3, 2, 4] if repair else [])


def test_failed_watermark_repair_reports_only_committed_repair_rows() -> None:
    users = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json")).tables[0]
    source = FakeIncrementalSource({"users": [
        {"id": 1, "created_at": None}, {"id": 2, "created_at": None},
        {"id": 3, "created_at": "2026-01-01"}, {"id": 4, "created_at": "2026-01-01"},
        {"id": 5, "created_at": "2026-01-02"},
    ]})
    target = FailingIncrementalTarget("write_exception")

    report = migrate_incremental_tables(
        job_id="job-1", tables=(users,), source=source, target=target,
        migration_config=MigrationConfig(batch_size=1, commit_interval=2),
        incremental_config=IncrementalConfig(watermarks={"users": WatermarkConfig(
            column="created_at", start_value="2026-01-02",
        )}),
        repair_watermark_gaps=True,
    )

    assert report.status == "failed"
    assert report.watermark_gaps == 4
    assert report.rows_upserted == report.tables[0].watermark_rows_repaired == 2
    assert target.committed == [("users", 1), ("users", 2)]
    assert target.rollbacks == 1 and target.pending == []


@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [("write_result", "failed"), ("write_exception", "failed"),
     ("commit_exception", "recovery_required"), ("cancelled", "cancelled")],
)
def test_incremental_failure_rolls_back_pending_rows_before_next_table(failure: str, expected_status: str) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    source = FakeIncrementalSource({"users": [{"id": key} for key in range(1, 5)], "orders": [{"id": 7}]})
    target = FailingIncrementalTarget(failure)

    report = migrate_incremental_tables(
        job_id="job-1",
        tables=snapshot.tables,
        source=source,
        target=target,
        migration_config=MigrationConfig(batch_size=1, commit_interval=2),
        incremental_config=IncrementalConfig(
            enabled=True, watermarks={table.ref.name: WatermarkConfig(column="id") for table in snapshot.tables},
        ),
    )

    assert report.status == expected_status
    assert (report.tables[0].status, report.tables[0].rows_upserted, report.tables[0].batches_upserted) == (
        expected_status, 2, 2,
    )
    assert [table.table.name for table in report.tables] == (
        ["users", "orders"] if expected_status == "failed" else ["users"]
    )
    expected_committed = [("users", 1), ("users", 2)]
    if expected_status == "failed":
        expected_committed.append(("orders", 7))
    elif expected_status == "recovery_required":
        expected_committed.extend((("users", 3), ("users", 4)))
        assert "requires verification" in report.tables[0].message
    assert target.committed == expected_committed
    assert target.rollbacks == 1
    assert target.pending == []


def test_incremental_stops_before_next_table_if_rollback_fails() -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    source = FakeIncrementalSource({"users": [{"id": 4}], "orders": [{"id": 7}]})
    target = FailingIncrementalTarget("write_exception", fail_rollback=True)

    with pytest.raises(IncrementalRollbackError, match="Target rollback failed"):
        migrate_incremental_tables(
            job_id="job-1",
            tables=snapshot.tables,
            source=source,
            target=target,
            migration_config=MigrationConfig(),
            incremental_config=IncrementalConfig(
                enabled=True, watermarks={table.ref.name: WatermarkConfig(column="id") for table in snapshot.tables},
            ),
        )

    assert [name for name, _, _ in source.calls] == ["users"]
    assert target.committed == []


def test_incremental_migration_skips_table_without_upsert_key() -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    users = next(table for table in snapshot.tables if table.ref.name == "users")
    no_key_users = type(users)(
        ref=users.ref,
        columns=users.columns,
        primary_key=None,
        indexes=(),
        foreign_keys=users.foreign_keys,
        estimated_rows=users.estimated_rows,
    )

    report = migrate_incremental_tables(
        job_id="job-1",
        tables=(no_key_users,),
        source=FakeIncrementalSource({"users": []}),
        target=FakeIncrementalTarget(),
        migration_config=MigrationConfig(),
        incremental_config=IncrementalConfig(
            enabled=True,
            watermarks={"users": WatermarkConfig(column="created_at", start_value="2026-01-01", end_value="2026-02-01")},
        ),
    )

    assert report.tables[0].status == "skipped"
    assert "Upsert requires" in report.tables[0].message


def test_write_incremental_report_outputs_delete_policy(tmp_path: Path) -> None:
    snapshot = load_schema_snapshot_from_json(Path("tests/fixtures/schema_snapshot.json"))
    report = migrate_incremental_tables(
        job_id="job-1",
        tables=(snapshot.tables[0],),
        source=FakeIncrementalSource({"users": []}),
        target=FakeIncrementalTarget(),
        migration_config=MigrationConfig(),
        incremental_config=IncrementalConfig(
            enabled=True,
            watermarks={"users": WatermarkConfig(column="created_at", start_value="2026-01-01", end_value="2026-02-01")},
        ),
    )

    write_incremental_report(report, tmp_path)

    assert (tmp_path / "summary.json").exists()
    assert (tmp_path / "tables.csv").exists()
    assert (tmp_path / "summary.html").exists()
    html = (tmp_path / "summary.html").read_text(encoding="utf-8")
    assert "Jigration 증분 이관 리포트" in html
    assert "증분 이관 결과" in html
    assert "반영 행 수" in html
    assert "대상 테이블 수" in html
    assert "건너뛴 테이블 수" in html
    assert "증분 기준 컬럼" in html
    assert "watermark 범위" in html
    assert "upsert 기준" in html
    assert "2026-01-01 ~ 2026-02-01" in html
    assert "id" in html
    assert "job_id=" not in html
    assert "delete_sync_supported=" not in html
    assert "Jigration Incremental Report" not in html
    assert "자동 삭제 동기화는 지원하지 않습니다." in (tmp_path / "delete_policy.txt").read_text(encoding="utf-8")
    tables_csv = (tmp_path / "tables.csv").read_text(encoding="utf-8")
    assert "watermark_range" in tables_csv
    assert "upsert_keys" in tables_csv
    assert "before_start_gaps" in tables_csv
    assert "2026-01-01 ~ 2026-02-01" in tables_csv
