from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import file_digest
from pathlib import Path
from typing import Any

from db_migrator.config.models import AppConfig, TargetEnvironment
from db_migrator.core.safety_guard import is_destructive_policy
from db_migrator.schema.models import SchemaSnapshot


@dataclass(frozen=True)
class DryRunGateDecision:
    allowed: bool
    required: bool
    message: str


@dataclass(frozen=True)
class DryRunScope:
    config: dict[str, Any] = field(repr=False)
    selected_tables: frozenset[str] | None
    snapshot: SchemaSnapshot | None = field(repr=False)

    @classmethod
    def capture(cls, config: AppConfig, selected_tables: set[str] | None, snapshot: SchemaSnapshot | None) -> DryRunScope:
        review_config = config.model_dump(
            include={
                "source": True,
                "target": True,
                "safety": True,
                "tables": True,
                "incremental": True,
                "migration": {
                    "mode", "existing_table_policy", "apply_foreign_keys", "apply_indexes", "index_large_table_threshold",
                    "index_apply_overrides", "strict_source_only_columns",
                },
            },
            exclude={
                "source": {"password": True, "tunnel": {"ssh_password"}},
                "target": {"password": True, "tunnel": {"ssh_password"}},
            },
        )
        selection = frozenset(selected_tables) if selected_tables is not None else None
        return cls(config=review_config, selected_tables=selection, snapshot=snapshot)


@dataclass(frozen=True)
class DryRunApproval:
    scope: DryRunScope
    report_path: Path
    report_digest: str

    @classmethod
    def capture(cls, scope: DryRunScope, report_path: Path) -> DryRunApproval:
        path = report_path.resolve()
        with path.open("rb") as report:
            return cls(scope=scope, report_path=path, report_digest=file_digest(report, "sha256").hexdigest())

    def report_for(self, scope: DryRunScope) -> Path | None:
        if scope != self.scope:
            return None
        try:
            with self.report_path.open("rb") as report:
                if file_digest(report, "sha256").hexdigest() == self.report_digest:
                    return self.report_path
        except OSError:
            return None
        return None


def evaluate_dry_run_gate(
    config: AppConfig,
    matching_report_path: Path | None,
) -> DryRunGateDecision:
    """Return whether a GUI-triggered write operation can run after dry-run review."""
    requires_dry_run = (
        is_destructive_policy(config.migration.existing_table_policy)
        or config.target.environment is TargetEnvironment.PRODUCTION
    )
    if not requires_dry_run:
        return DryRunGateDecision(allowed=True, required=False, message="Dry-run review is not required for this operation.")

    if matching_report_path is not None:
        return DryRunGateDecision(allowed=True, required=True, message="Dry-run review matches the current migration scope.")

    return DryRunGateDecision(
        allowed=False,
        required=True,
        message="현재 연결, 테이블 선택·매핑 및 이관 정책으로 검토를 실행한 뒤 다시 시도하세요.",
    )
