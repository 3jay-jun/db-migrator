from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from shutil import rmtree
from tempfile import mkdtemp


class ReportWriteError(RuntimeError):
    pass


@dataclass(frozen=True)
class ReportRun:
    directory: Path

    def discard(self) -> None:
        try:
            rmtree(self.directory)
        except OSError as exc:
            if isinstance(exc, FileNotFoundError) and not self.directory.exists():
                return
            raise ReportWriteError(f"Failed to discard report under {self.directory}: {exc}") from exc


@contextmanager
def report_run_directory(output_root: Path, command: str) -> Iterator[ReportRun]:
    command_dir = output_root / command
    try:
        command_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        run = ReportRun(Path(mkdtemp(prefix=f"{timestamp}-", dir=command_dir)))
        try:
            yield run
        except (Exception, KeyboardInterrupt):
            run.discard()
            raise
    except OSError as exc:
        raise ReportWriteError(f"Failed to write {command} report under {command_dir}: {exc}") from exc
