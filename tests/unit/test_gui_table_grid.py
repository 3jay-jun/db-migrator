import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, QRect
from PySide6.QtWidgets import QApplication, QLabel, QAbstractItemView, QMessageBox, QPushButton, QScrollArea

from db_migrator.application import CommandResult, TableSelection
from db_migrator.application.safety import DryRunApproval, DryRunScope
from db_migrator.config.loader import load_config
from db_migrator.config.models import AppConfig, MigrationMode
from db_migrator.gui import main as gui_main
from db_migrator.reports.output import report_run_directory


@pytest.fixture()
def window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> gui_main.MainWindow:
    monkeypatch.setenv("JIGRATION_GUI_STATE_DB", str(tmp_path / "gui-state.sqlite"))
    app = QApplication.instance() or QApplication([])
    gui_main.jigration_stylesheet()
    created = gui_main.MainWindow()
    yield created
    created.close()
    app.processEvents()


def test_table_grid_populates_roles_and_selection(window: gui_main.MainWindow) -> None:
    window._populate_tables((_table("public.account", 26), _table("public.audit_event", None), _table("public.unknown_count", -1)))

    assert window.table_list.rowCount() == 3
    assert window._selected_tables() == {"public.account", "public.audit_event", "public.unknown_count"}
    assert window.table_selected_count.text() == "3 / 3 선택"
    assert window.table_selected_count_value.text() == "3"
    assert window.table_selected_count_suffix.text() == "/ 3 선택"
    assert window.table_summary_count.text() == "● 3"
    assert window.table_summary.text() == "개 테이블을 불러왔습니다"
    assert window.table_list.item(0, 1).text() == ""
    assert window.table_list.item(0, 3).text() == ""
    assert window.table_list.item(0, 4).text() == "26"
    assert window.table_list.item(1, 4).text() == "-"
    assert window.table_list.item(2, 4).text() == "-"
    assert _table_name_labels(window, 0, 1, "tableNamePrimary") == ["public.account"]
    assert _table_name_labels(window, 0, 1, "tableNameSecondary") == ["postgresql"]
    assert _table_name_labels(window, 0, 3, "tableNamePrimary") == ["target.account"]
    assert _table_name_labels(window, 0, 3, "tableNameSecondary") == ["mysql · 신규"]


def test_table_grid_select_all_syncs_role_and_checkbox(window: gui_main.MainWindow) -> None:
    window._populate_tables((_table("public.account", 26), _table("public.audit_event", 1_204)))

    window._set_all_tables(False)

    assert window._selected_tables() == set()
    assert window.table_selected_count.text() == "0 / 2 선택"
    assert window.table_selected_count_value.text() == "0"
    assert window.table_selected_count_suffix.text() == "/ 2 선택"
    assert all(not window._row_checkbox(item).isChecked() for item in window._iter_table_items())

    window._set_all_tables(True)

    assert window._selected_tables() == {"public.account", "public.audit_event"}
    assert window.table_selected_count.text() == "2 / 2 선택"
    assert window.table_selected_count_value.text() == "2"
    assert window.table_selected_count_suffix.text() == "/ 2 선택"
    assert all(window._row_checkbox(item).isChecked() for item in window._iter_table_items())


def test_table_grid_focus_indicator_stays_on_left_selector_cell(window: gui_main.MainWindow) -> None:
    window._populate_tables((_table("public.account", 26), _table("public.audit_event", 1_204)))

    window.table_list.selectRow(1)
    window._refresh_table_focus_indicators()

    assert window.table_list.selectionMode() == QAbstractItemView.SelectionMode.SingleSelection
    assert window.table_list.cellWidget(0, 0).property("focused") is False
    assert window.table_list.cellWidget(1, 0).property("focused") is True


def test_table_grid_search_hides_rows_without_rebuilding(window: gui_main.MainWindow) -> None:
    window._populate_tables((_table("public.account", 26), _table("public.audit_event", 1_204)))
    first_item = window._table_row_item(0)

    window._filter_tables("audit")

    assert window.table_list.isRowHidden(0)
    assert not window.table_list.isRowHidden(1)
    assert window._table_row_item(0) is first_item

    window._filter_tables("")

    assert not window.table_list.isRowHidden(0)
    assert not window.table_list.isRowHidden(1)


def test_select_all_replaces_preselected_tables_with_search_results(window: gui_main.MainWindow) -> None:
    window._populate_tables((_table("public.account", 26), _table("public.audit_event", 1_204)))
    select_all = next(button for button in window.findChildren(QPushButton) if button.text() == "전체 선택")

    window.table_search.setText("audit")
    assert window._selected_tables() == {"public.account", "public.audit_event"}
    select_all.click()

    assert window._selected_tables() == {"public.audit_event"}
    assert not window._row_checkbox(window._table_row_item(0)).isChecked()
    assert window.table_selected_count.text() == "1 / 2 선택"
    window.table_search.clear()
    assert window._selected_tables() == {"public.audit_event"}

    window.table_search.setText("unmatched")
    select_all.click()
    assert window._selected_tables() == set()


def test_migration_completion_updates_mapped_target_status_in_place(window: gui_main.MainWindow) -> None:
    window._populate_tables((_table("public.account", 26), _table("public.audit_event", 1_204)))
    item = window._table_row_item(0)
    item.setData(gui_main.TARGET_SCHEMA_ROLE, "archive")
    item.setData(gui_main.TARGET_TABLE_ROLE, "account_archive")
    window._refresh_table_item_label(item)
    window.table_search.setText("account")
    window._set_all_tables(True)
    assert _table_name_labels(window, 0, 3, "tableNameSecondary") == ["mysql · 신규"]

    window._command_completed(CommandResult(
        command="migrate-data",
        success=True,
        message="rows_written=26",
        details={"target_tables": (_table("archive.account_archive", 26),)},
    ))

    assert _table_name_labels(window, 0, 3, "tableNamePrimary") == ["archive.account_archive"]
    assert _table_name_labels(window, 0, 3, "tableNameSecondary") == ["mysql · 기존"]
    assert _table_name_labels(window, 1, 3, "tableNameSecondary") == ["mysql · 신규"]
    assert window._table_row_item(0) is item
    assert window.table_search.text() == "account"
    assert window.table_list.isRowHidden(1)
    assert window._selected_tables() == {"public.account"}


def test_cancelled_review_discards_late_success_and_approval(
    window: gui_main.MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with report_run_directory(tmp_path, "dry-run") as prior_run:
        prior = prior_run.directory / "summary.html"
        prior.write_text("prior report", encoding="utf-8")
    with report_run_directory(tmp_path, "dry-run") as cancelled_run:
        report = cancelled_run.directory / "summary.html"
        report.write_text("dry-run report", encoding="utf-8")
    approval = DryRunApproval.capture(DryRunScope.capture(AppConfig(), None, None), report)
    window._last_report_html = prior
    opened = []
    monkeypatch.setattr(gui_main.QDesktopServices, "openUrl", opened.append)
    window.generate_report.setChecked(True)
    window._cancel_requested = True

    window._command_completed(CommandResult(
        command="dry-run", success=True, message="dry_run_report=ready",
        report_html=report, details={"approval": approval, "report_run": cancelled_run},
    ))

    assert window.status.text() == "취소됨"
    assert "작업이 취소되었습니다." in window.log.toPlainText()
    assert "dry_run_report=ready" not in window.log.toPlainText()
    assert window._dry_run_approval is None
    assert window._last_report_html == prior
    assert prior.read_text(encoding="utf-8") == "prior report"
    assert not cancelled_run.directory.exists()
    assert not opened


def test_settings_save_uses_advanced_values_from_selected_config(window: gui_main.MainWindow, tmp_path: Path) -> None:
    first_config = tmp_path / "first.yml"
    second_config = tmp_path / "second.yml"
    first_config.write_text("migration: {batch_size: 10000, commit_interval: 15000}", encoding="utf-8")
    second_config.write_text("migration: {batch_size: 20000, commit_interval: 25000}", encoding="utf-8")
    window.config_path.setText(str(first_config))
    window._load_config_into_form(show_errors=True)
    dialog = gui_main.SettingsDialog(window)
    dialog.batch_size.setValue(10123)
    dialog.config_path.setText(str(second_config))
    dialog.config_path.editingFinished.emit()

    assert dialog.batch_size.value() == 20000
    assert dialog.commit_interval.value() == 25000
    dialog.batch_size.setValue(20321)
    dialog.accept()

    assert load_config(first_config).migration.batch_size == 10000
    saved = load_config(second_config).migration
    assert (saved.batch_size, saved.commit_interval) == (20321, 25000)
    assert window.batch_size.value() == 20321


def test_table_grid_saves_custom_target_table_config(window: gui_main.MainWindow) -> None:
    window._populate_tables((_table("public.account", 26),))
    item = window._table_row_item(0)
    item.setData(gui_main.TARGET_SCHEMA_ROLE, "archive")
    item.setData(gui_main.TARGET_TABLE_ROLE, "account_archive")
    item.setData(gui_main.WATERMARK_COLUMN_ROLE, "updated_at")
    item.setData(gui_main.WATERMARK_START_ROLE, "2026-08-01 00:00:00")
    config = AppConfig()

    window._save_table_run_configs(config)

    saved = config.tables["public.account"]
    assert saved.target_schema == "archive"
    assert saved.target_table == "account_archive"
    assert saved.incremental.watermark_column == "updated_at"
    assert saved.incremental.start_value == "2026-08-01 00:00:00"


def test_clear_screen_log_only_clears_plain_text(window: gui_main.MainWindow) -> None:
    window.log.setPlainText("INFO something happened")

    window._clear_screen_log()

    assert window.log.toPlainText() == ""


def test_small_window_keeps_migration_controls_status_and_log_visible(window: gui_main.MainWindow) -> None:
    window.resize(1060, 768)
    window.show()
    QApplication.processEvents()
    assert window.height() <= 768

    workspace = window.findChild(QScrollArea, "workspaceScroll")
    assert workspace.verticalScrollBar().maximum() > 0
    action_position = window.migrate_button.mapTo(window, QPoint())
    workspace.verticalScrollBar().setValue(workspace.verticalScrollBar().maximum())
    assert window.migrate_button.mapTo(window, QPoint()) == action_position

    window._running_label = "기본 이관"
    window._command_completed(CommandResult(command="migrate-data", success=True, message="rows_written=3"))

    assert window.status.text() == "기본 이관 완료"
    assert "rows_written=3" in window.log.toPlainText()
    for widget in (window.migrate_button, window.status, window.log):
        assert widget.isVisible()
        assert window.rect().contains(QRect(widget.mapTo(window, QPoint()), widget.size()))


def test_switch_routes_migration_button_to_incremental_and_restores_previous_mode(
    window: gui_main.MainWindow, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window._populate_tables((_table("public.account", 26),))
    modes: list[MigrationMode] = []
    monkeypatch.setattr(window, "_run_incremental", lambda: modes.append(MigrationMode.INCREMENTAL))
    monkeypatch.setattr(window, "_run_apply_ddl", lambda: modes.append(MigrationMode.DDL_ONLY))

    window.migration_mode.setCurrentText("테이블 이관")
    window.incremental_enabled.click()
    assert window.migration_mode.currentText() == "증분 이관"
    assert not window.existing_table_policy.isEnabled()
    window.migrate_button.click()
    window.incremental_enabled.click()
    assert window.migration_mode.currentText() == "테이블 이관"
    window.migrate_button.click()

    assert modes == [MigrationMode.INCREMENTAL, MigrationMode.DDL_ONLY]
    window.migration_mode.setCurrentText("증분 이관")
    assert window.incremental_enabled.isChecked()


def test_incremental_scope_uses_saved_table_and_legacy_watermarks_before_confirmation(
    window: gui_main.MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "config.yml"
    path.write_text("""
incremental:
  enabled: true
  watermarks:
    public.qualified_table: {column: changed}
    unqualified_table: {column: changed}
tables:
  public.account:
    target_table: account_archive
    incremental: {watermark_column: changed, start_value: '2026-02-02'}
""", encoding="utf-8")
    window.config_path.setText(str(path))
    window._load_config_into_form(show_errors=True)
    window._populate_tables(tuple(_table(f"public.{name}", 1) for name in (
        "account", "qualified_table", "unqualified_table", "missing_table",
    )))
    config = load_config(path)
    window._save_table_run_configs(config)
    assert window._selected_migration_mode() is MigrationMode.INCREMENTAL
    assert config.tables["public.account"].target_table == "account_archive"
    assert config.tables["public.account"].incremental.start_value == "2026-02-02"
    notices: list[str] = []

    def decline(_parent: gui_main.MainWindow, _title: str, text: str, *_buttons: object) -> QMessageBox.StandardButton:
        notices.append(text)
        return QMessageBox.StandardButton.Cancel

    monkeypatch.setattr(QMessageBox, "question", decline)
    monkeypatch.setattr(QMessageBox, "warning", decline)

    assert window._confirm_incremental_scope(config, {"public.account", "public.qualified_table", "public.unqualified_table"})
    assert not window._confirm_incremental_scope(config, window._selected_tables() or set())
    assert len(notices) == 1 and "public.missing_table" in notices[0] and "public.qualified_table" not in notices[0]
    assert not window._confirm_incremental_scope(config, {"public.missing_table"})
    assert len(notices) == 2 and "public.missing_table" in notices[1]


def _table(identifier: str, rows: int | None) -> TableSelection:
    schema, table = identifier.rsplit(".", 1)
    return TableSelection(
        identifier=identifier,
        schema=schema,
        table=table,
        column_count=3,
        estimated_rows=rows,
        has_primary_key=True,
    )


def _table_name_labels(window: gui_main.MainWindow, row: int, column: int, object_name: str) -> list[str]:
    widget = window.table_list.cellWidget(row, column)
    assert widget is not None
    return [label.text() for label in widget.findChildren(QLabel, object_name)]
