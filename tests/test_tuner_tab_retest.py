"""Auto-Tuner tab: the "Changes since last tested setup" box and Re-test changes."""

from __future__ import annotations

import json
import sys as _sys
from unittest.mock import MagicMock

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from corecycler.gui import tuner_tab as tt
from corecycler.history.db import HistoryDB
from corecycler.tuner import persistence as tp
from corecycler.tuner.retest import build_snapshot
from tests.test_tuner_tab_actions import _backend, _qapp, _topo

ENV = {"bios": "1.10", "kernel": "6.18.0", "cpu_model": "Test 8C", "zensmu_version": "", "app_version": ""}
POWER = {"stapm_w": 120.0, "slow_w": 140.0, "fast_w": 160.0}
PROVEN = {0: -20, 1: -15}


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


@pytest.fixture(autouse=True)
def no_modal(monkeypatch):
    monkeypatch.setattr(tt, "QMessageBox", MagicMock())
    monkeypatch.setattr(tt, "ensure_tool", lambda parent, key: False)
    return tt.QMessageBox


@pytest.fixture
def setup(monkeypatch):
    """The current setup the tab reads: Fmax and how often it was read."""
    state = {"fmax": 4800.0, "reads": 0}

    def capture(_model):
        state["reads"] += 1
        return dict(ENV), state["fmax"], dict(POWER)

    monkeypatch.setattr(tt.rt, "capture_setup", capture)
    return state


def _smu(values=None):
    smu = MagicMock()
    smu.is_available.return_value = True
    smu.get_co_offset.side_effect = lambda c: (values or PROVEN).get(c)
    smu.get_co_offsets.side_effect = lambda ids: {c: smu.get_co_offset(c) for c in ids}
    return smu


def _default_config():
    _qapp()
    return tt.TunerTab(db=None, topology=_topo(), smu=None)._get_config()


def _seed(db, config=None, fmax=4800.0):
    config = config or _default_config()
    sid = tp.create_session(db, config, "1.10", "Test 8C")
    tp.update_session_status(db, sid, "completed")
    tp.save_snapshot(db, sid, json.dumps(build_snapshot(config, dict(PROVEN), env=ENV, fmax_mhz=fmax, power=POWER)))
    return sid


def _tab(db, smu=None, backend_factory=None):
    _qapp()
    return tt.TunerTab(db=db, topology=_topo(), smu=smu or _smu(), backend_factory=backend_factory)


class TestRetestBox:
    def test_hidden_without_a_tested_setup(self, db, setup):
        tab = _tab(db)
        assert tab._retest_panel.isHidden()
        assert setup["reads"] == 0  # nothing read from the hardware

    def test_shows_changes_and_ticked_suggestions(self, db, setup):
        _seed(db)
        setup["fmax"] = 5000.0
        tab = _tab(db)
        assert not tab._retest_panel.isHidden()
        assert "Fmax raised" in tab._retest_changes.text()
        assert list(tab._retest_checks) == ["fmax", "validation"]
        assert all(box.isChecked() for box in tab._retest_checks.values())
        assert tab._retest_estimate.text().startswith("Estimated: ~")
        assert tab._retest_btn.isEnabled()
        assert "only the ticked tests" in tab._retest_btn.toolTip()

    def test_unticking_updates_the_estimate_and_the_button(self, db, setup):
        _seed(db)
        setup["fmax"] = 5000.0
        tab = _tab(db)
        full = tab._retest_estimate.text()
        tab._retest_checks["fmax"].setChecked(False)
        assert tab._retest_estimate.text() != full
        tab._retest_checks["validation"].setChecked(False)
        assert not tab._retest_btn.isEnabled()

    def test_nothing_changed_says_so(self, db, setup):
        _seed(db)
        tab = _tab(db)
        assert tab._retest_changes.text() == "Everything already tested."
        assert tab._retest_checks == {}
        assert not tab._retest_btn.isEnabled()

    def test_panel_settings_replan_without_reading_the_hardware_again(self, db, setup):
        _seed(db)
        tab = _tab(db)
        reads = setup["reads"]
        tab._freq_steps_check.setChecked(True)
        assert "steps" in tab._retest_checks
        assert setup["reads"] == reads

    def test_an_edited_core_is_listed(self, db, setup):
        _seed(db)
        tab = _tab(db, smu=_smu({0: -20, 1: -18}))
        assert "Core 1: applied value -18" in tab._retest_changes.text()
        assert "edit:1" in tab._retest_checks


class TestRetestButton:
    def test_starts_a_retest_with_the_ticked_tests(self, db, setup, monkeypatch, no_modal):
        _seed(db)
        setup["fmax"] = 5000.0
        made = []

        def engine(**kw):
            eng = MagicMock()
            eng.status = "idle"
            eng.core_states = {}

            def start_retest(spec):
                eng.spec = spec
                eng.status = "running"

            eng.start_retest.side_effect = start_retest
            made.append(eng)
            return eng

        monkeypatch.setattr(tt, "TunerEngine", engine)
        no_modal.warning.return_value = no_modal.StandardButton.Yes
        tab = _tab(db, backend_factory=lambda name: _backend())
        tab._retest_checks["validation"].setChecked(False)
        tab._retest_btn.click()
        assert len(made) == 1
        assert made[0].spec["items"] == ["fmax"]
        assert made[0].spec["stages"] == []
        assert not tab._start_btn.isEnabled()
        assert tab._retest_panel.isHidden()

    def test_declining_the_warning_starts_nothing(self, db, setup, monkeypatch):
        _seed(db)
        setup["fmax"] = 5000.0
        made = []
        monkeypatch.setattr(tt, "TunerEngine", lambda **kw: made.append(kw))
        tab = _tab(db, backend_factory=lambda name: _backend())
        tab._retest_btn.click()
        assert made == []
