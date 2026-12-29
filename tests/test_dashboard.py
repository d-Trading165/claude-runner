"""Smoke test: the Tkinter dashboard builds against a config and shows every channel."""
import pytest

from claude_runner.manager import RunnerManager

tk = pytest.importorskip("tkinter")


def test_dashboard_builds_one_tab_and_one_row_per_channel(home, config):
    import dashboard

    manager = RunnerManager(config)
    manager.channels["ch2"].claim("website")
    try:
        app = dashboard.Dashboard(manager)
    except tk.TclError as e:                      # no display (headless Linux)
        pytest.skip(f"Tk cannot open a window here: {e}")
    try:
        app.refresh()
        app.update()
        assert app.title().startswith("ClaudeRunner")
        assert len(app.tabs.tabs()) == 3
        assert set(app.panels) == {"ch1", "ch2", "ch3"}
        rows = app.overview.get_children()
        assert len(rows) == 3
        assert any("website" in " ".join(str(v) for v in app.overview.item(r, "values")) for r in rows)
        assert "3 channels" in app.lbl_summary.cget("text") and "1 locked" in app.lbl_summary.cget("text")
    finally:
        app.destroy()
