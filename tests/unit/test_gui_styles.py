from db_migrator.gui.styles import jigration_stylesheet


def test_primary_button_disabled_state_overrides_active_blue_style() -> None:
    stylesheet = jigration_stylesheet()
    disabled_rule = stylesheet.split("QPushButton#primaryButton:disabled:hover", maxsplit=1)[1].split("}", maxsplit=1)[0]

    assert "border-color: #D0D5DD" in disabled_rule
    assert "background: #D0D5DD" in disabled_rule
    assert "color: #667085" in disabled_rule
