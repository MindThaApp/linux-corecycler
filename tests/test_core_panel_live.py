"""Core list: live readings on the tested core, tuner coverage, tested-only toggle."""

from __future__ import annotations

import sys as _sys
from unittest.mock import MagicMock

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from corecycler.config import settings as cfg
from corecycler.engine.scheduler import CoreTestStatus
from corecycler.gui.widgets.core_grid import CoreGridWidget
from tests.test_main_window_wiring import _build, _topo


@pytest.fixture
def grid():
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    return CoreGridWidget(_topo(3))


def _testing(grid, core_id):
    grid.update_core_status(core_id, CoreTestStatus(core_id=core_id, state="testing"))


def test_watts_shown_in_testing_cell(grid):
    _testing(grid, 1)
    grid.update_core_telemetry(1, 4500, 62, 1.1, watts=18.46)
    text = grid._cells[1]._telemetry_label.text()
    assert "4500MHz" in text and "62C" in text and "18.5W" in text and "1.1000V" in text


def test_telemetry_keeps_tuner_co_and_phase(grid):
    _testing(grid, 0)
    grid.update_core_telemetry(0, co_offset=-20, tuner_phase="coarse_search")
    grid.update_core_telemetry(0, 4400, 60, watts=10.0)
    assert grid._cells[0]._detail_label.text() == "CO:-20"


def test_toggle_hides_other_cells_and_shows_all_when_idle(grid):
    grid.set_tested_only(True)
    assert not any(c.isHidden() for c in grid._cells.values())  # idle: all shown
    _testing(grid, 1)
    assert grid._cells[0].isHidden() and grid._cells[2].isHidden()
    assert not grid._cells[1].isHidden()
    assert not grid._ccd_headers[1].isHidden() and grid._ccd_headers[0].isHidden()
    grid.update_core_status(1, CoreTestStatus(core_id=1, state="passed"))
    assert not any(c.isHidden() for c in grid._cells.values())
    grid.set_tested_only(False)
    _testing(grid, 2)
    assert not any(c.isHidden() for c in grid._cells.values())


def test_tuner_tested_core_receives_telemetry(monkeypatch, tmp_path):
    win = _build(monkeypatch, tmp_path)
    win._msr.is_available.return_value = True
    reading = MagicMock(watts=22.0, stretch_pct=0.1)
    win._msr.read_core_power.return_value = {0: reading}
    win._msr.read_clock_stretch.return_value = {}
    win._hwmon.read.return_value = MagicMock(tccd_temps={1: 55.0}, tctl_c=50.0, vcore_v=1.05)
    win._on_tuner_core_update(0, "testing")
    assert win._tuner_telemetry_timer.isActive()
    win._feed_core_grid_telemetry()
    text = win._core_grid._cells[0]._telemetry_label.text()
    assert "4500MHz" in text and "22.0W" in text and "55C" in text
    win._on_tuner_core_update(0, "pending")
    assert not win._tuner_telemetry_timer.isActive()
    win._tuner_telemetry_timer.stop()


def test_setting_persists(monkeypatch, tmp_path):
    monkeypatch.setattr(cfg, "CONFIG_DIR", tmp_path)
    s = cfg.AppSettings()
    assert s.core_panel_tested_only is False
    s.core_panel_tested_only = True
    cfg.save_settings(s)
    assert cfg.load_settings().core_panel_tested_only is True


def test_window_toggle_saves_setting(monkeypatch, tmp_path):
    win = _build(monkeypatch, tmp_path)
    from corecycler.gui import main_window as mw

    win._core_grid.set_tested_only(True)
    assert win._settings.core_panel_tested_only is True
    assert mw.save_settings.call_args.args[0].core_panel_tested_only is True
