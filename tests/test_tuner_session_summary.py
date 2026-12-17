"""Unfinished-session summary panel on the Auto-Tuner tab."""

from __future__ import annotations

import sys as _sys
from unittest.mock import patch

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from corecycler.engine.topology import CPUTopology, PhysicalCore
from corecycler.gui import tuner_tab as tt
from corecycler.history.db import HistoryDB
from corecycler.tuner import persistence as tp
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.state import CoreState, TunerPhase


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


def _tab(db):
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    topo = CPUTopology(model_name="Test", family=26, model=0x44, physical_cores=2, ccds=1)
    for c in range(2):
        topo.cores[c] = PhysicalCore(core_id=c, ccd=0, ccx=None, logical_cpus=(c,))
    return tt.TunerTab(db=db, topology=topo, smu=None)


def _session(db, status):
    sid = tp.create_session(db, TunerConfig(), bios_version="1", cpu_model="Test")
    tp.update_session_status(db, sid, status)
    return sid


def test_panel_shows_unfinished_session(db):
    sid = _session(db, "running")
    tp.save_core_state(
        db,
        sid,
        CoreState(
            core_id=0, phase=TunerPhase.COARSE_SEARCH, current_offset=-25, best_offset=-15, in_test=True, crash_count=2
        ),
    )
    tp.save_core_state(db, sid, CoreState(core_id=1, phase=TunerPhase.CONFIRMED, thermal_aborts=3))
    tp.log_event(db, sid, "Core 0 testing at -25")
    with patch.object(tt, "_rebooted_since", return_value=False):
        tab = _tab(db)
    assert not tab._summary_panel.isHidden()
    assert f"Unfinished session {sid}" in tab._summary_header.text()
    assert "not counted as a crash" in tab._summary_advice.text()
    assert tab._summary_stopped.text() == "When the app stopped: core 0 was being tested at -25."
    assert "Core 0 testing at -25" in tab._summary_events.toPlainText()
    t = tab._core_table
    assert t.rowCount() == 2
    row0 = [t.item(0, c).text() for c in (0, 3, 4, 7, 8)]
    assert row0 == ["0", "-25", "-15", "2", "0"]
    assert t.item(1, 8).text() == "3"
    assert tab._resume_btn.isEnabled()
    assert f"#{sid}" in tab._resume_btn.toolTip()
    assert "stays in History" in tab._start_btn.toolTip()


def test_panel_says_crash_after_reboot(db):
    _session(db, "paused")
    with patch.object(tt, "_rebooted_since", return_value=True):
        tab = _tab(db)
    assert "possible crash" in tab._summary_advice.text()
    assert "no core was under test" in tab._summary_stopped.text()


def test_panel_hidden_when_newest_finished(db):
    _session(db, "running")
    _session(db, "completed")
    tab = _tab(db)
    assert tab._summary_panel.isHidden()


def test_no_sessions_resume_disabled(db):
    tab = _tab(db)
    assert tab._summary_panel.isHidden()
    assert not tab._resume_btn.isEnabled()
    assert "No unfinished" in tab._resume_btn.toolTip()


def test_core_table_shows_newest_finished_session(db):
    sid = _session(db, "aborted")
    tp.save_core_state(db, sid, CoreState(core_id=0, phase=TunerPhase.CONFIRMED, current_offset=-30, best_offset=-30))
    tp.save_core_state(db, sid, CoreState(core_id=1, phase=TunerPhase.COARSE_SEARCH, current_offset=-20))
    tab = _tab(db)
    assert tab._summary_panel.isHidden()
    t = tab._core_table
    assert t.rowCount() == 2
    assert [t.item(0, c).text() for c in (0, 3, 4)] == ["0", "-30", "-30"]
    assert t.item(1, 3).text() == "-20"
