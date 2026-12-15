"""One range per knob, one CPU stop temperature, and the tuner's Use profile."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtWidgets import QApplication

from corecycler.config import settings as cfg
from corecycler.power import limits_ranges as lr
from corecycler.power.zensmu import ZenSmu


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _zensmu_tab():
    from corecycler.gui.zensmu_tab import ZenSmuTab

    zen = MagicMock(spec=ZenSmu)
    zen.available.return_value = True
    zen.telemetry.return_value = None
    zen.pbo_get.return_value = None
    zen.persist_status.return_value = None
    zen.profile_list.return_value = []
    clock = MagicMock()
    clock.read.return_value = None
    with patch("corecycler.gui.zensmu_tab.threading.Thread"):
        return ZenSmuTab(zen, capabilities=frozenset(), igpu_clock=clock, igpu_boot=MagicMock())


def _tuner_tab():
    from corecycler.gui.tuner_tab import TunerTab

    return TunerTab(None, None, None)


def _config_tab():
    from corecycler.gui.config_tab import ConfigTab

    return ConfigTab(None)


# --- one range per knob ---------------------------------------------------------


def test_zensmu_tab_uses_shared_ranges(qapp):
    tab = _zensmu_tab()
    for key in ("stapm", "slow", "fast"):
        assert tab._apu[key].maximum() == lr.WATTS_MAX
        assert tab._apu[key].minimum() == lr.WATTS_MIN - 1  # the "unchanged" slot
    assert tab._pbo["fmax"].maximum() == lr.FMAX_MAX_MHZ
    assert tab._pbo["fmax"].minimum() == lr.FMAX_MIN_MHZ - 1
    assert (tab._igpu_clk.minimum(), tab._igpu_clk.maximum()) == (lr.IGPU_MIN_MHZ, lr.IGPU_MAX_MHZ)


def test_profile_editor_uses_shared_ranges(qapp):
    from corecycler.gui.profiles_panel import ProfilesPanel

    panel = ProfilesPanel(MagicMock(spec=ZenSmu), MagicMock(), async_io=False)
    assert (panel._fmax.minimum(), panel._fmax.maximum()) == (lr.FMAX_MIN_MHZ, lr.FMAX_MAX_MHZ)
    assert (panel._igpu_mhz.minimum(), panel._igpu_mhz.maximum()) == (lr.IGPU_MIN_MHZ, lr.IGPU_MAX_MHZ)
    for spin in (panel._stapm, panel._slow, panel._fast):
        assert (spin.minimum(), spin.maximum()) == (lr.WATTS_MIN, lr.WATTS_MAX)


def test_tuner_session_spins_use_shared_ranges(qapp):
    tab = _tuner_tab()
    assert tab._session_fmax_spin.maximum() == lr.FMAX_MAX_MHZ
    assert tab._session_igpu_spin.maximum() == lr.IGPU_MAX_MHZ
    for spin in tab._session_power_spins:
        assert spin.maximum() == lr.WATTS_MAX
    # 0 stays "Leave"; anything else is held inside the shared range.
    tab._session_fmax_spin.setValue(100)
    assert tab._session_fmax_spin.value() == lr.FMAX_MIN_MHZ
    tab._session_fmax_spin.setValue(0)
    tab._session_fmax_spin.stepBy(1)
    assert tab._session_fmax_spin.value() == lr.FMAX_MIN_MHZ
    tab._session_fmax_spin.stepBy(-1)
    assert tab._session_fmax_spin.value() == 0


# --- ZenSMU advanced group --------------------------------------------------------


def test_advanced_group_collapsed_by_default(qapp):
    tab = _zensmu_tab()
    adv = tab._groups["advanced"]
    assert adv.title() == "Advanced: set now (until reboot)"
    assert "override" in adv.toolTip()
    for key in ("apu", "pbo", "igpu_clock"):
        assert adv.isAncestorOf(tab._groups[key])
    assert not adv.isAncestorOf(tab._groups["live"])
    assert tab._adv_body.isHidden()
    assert not tab._groups["live"].isHidden()
    tab._adv_toggle.setChecked(True)
    assert not tab._adv_body.isHidden()
    # Boot options stay inside the iGPU clock group.
    assert tab._groups["igpu_clock"].isAncestorOf(tab._igpu_boot_chk)


def test_boot_profiles_group_renamed(qapp):
    tab = _zensmu_tab()
    assert tab._groups["profiles"]._base_title == "Boot profiles (ZenSMU)"


# --- one CPU stop temperature -------------------------------------------------------


def test_stop_temp_synced_between_tabs(qapp):
    conf, tuner = _config_tab(), _tuner_tab()
    conf._max_temp_spin.setValue(90)
    assert tuner._stop_temp_spin.value() == 90
    assert cfg.load_settings().tuner_stop_temp_c == 90
    assert conf.get_profile().max_temperature == 90.0  # the stress test uses it
    tuner._stop_temp_spin.setValue(100)
    assert conf._max_temp_spin.value() == 100
    assert cfg.load_settings().tuner_stop_temp_c == 100
    assert not conf._stop_warn_label.isVisibleTo(conf)
    conf._tctl_c = 100.0
    conf._show_stop_warning()
    assert conf._stop_warn_label.isVisibleTo(conf)


def test_loading_old_test_settings_keeps_shared_stop_temp(qapp, tmp_path):
    conf = _config_tab()
    conf._max_temp_spin.setValue(92)
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"name": "Old", "max_temperature": 70.0, "seconds_per_core": 30}))
    conf.set_profile(cfg.load_profile(old))
    assert conf._max_temp_spin.value() == 92
    assert conf.get_profile().seconds_per_core == 30


def _write_settings(data: dict) -> None:
    cfg.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (cfg.CONFIG_DIR / "settings.json").write_text(json.dumps(data))


def test_migration_takes_active_profile_value_and_keeps_old_key():
    _write_settings({"profiles": [{"max_temperature": 99.0}, {"max_temperature": 88.0}], "active_profile_idx": 1})
    s = cfg.load_settings()
    assert s.tuner_stop_temp_c == 88
    cfg.save_settings(s)
    saved = json.loads((cfg.CONFIG_DIR / "settings.json").read_text())
    assert saved["tuner_stop_temp_c"] == 88
    assert saved["profiles"][1]["max_temperature"] == 88.0


def test_migration_never_overrides_saved_value():
    _write_settings({"profiles": [{"max_temperature": 85.0}], "tuner_stop_temp_c": 100})
    assert cfg.load_settings().tuner_stop_temp_c == 100


def test_migration_clamps_out_of_range_and_tolerates_bad_values():
    _write_settings({"profiles": [{"max_temperature": 110.0}]})
    assert cfg.load_settings().tuner_stop_temp_c == lr.STOP_TEMP_MAX_C
    _write_settings({"profiles": [{"max_temperature": "hot"}], "active_profile_idx": 7})
    assert cfg.load_settings().tuner_stop_temp_c == lr.STOP_TEMP_DEFAULT_C
    _write_settings({"theme": "dark"})
    assert cfg.load_settings().tuner_stop_temp_c == lr.STOP_TEMP_DEFAULT_C


# --- tuner Use profile ----------------------------------------------------------------


def test_use_profile_fills_spins_and_edit_reverts_to_manual(qapp):
    from corecycler.profiles import workload as wl

    tab = _tuner_tab()
    combo = tab._session_profile_combo
    assert combo.count() == 1 and combo.itemText(0) == "(manual)"
    tab._reload_session_profiles()  # what opening the list does
    idx = combo.findText("Quiet")
    assert idx > 0
    quiet = wl.get_profile("Quiet")
    combo.setCurrentIndex(idx)
    combo.activated.emit(idx)
    assert tab._session_fmax_spin.value() == quiet.fmax_mhz
    assert [s.value() for s in tab._session_power_spins] == list(quiet.limits())
    assert tab._session_igpu_spin.value() == quiet.igpu_max_mhz
    assert combo.currentIndex() == idx
    tab._session_power_spins[0].setValue(50)
    assert combo.currentIndex() == 0
    assert combo.currentText() == "(manual)"


def test_use_profile_automatic_igpu_fills_leave(qapp):
    tab = _tuner_tab()
    combo = tab._session_profile_combo
    tab._reload_session_profiles()
    idx = combo.findText("AI GPU")
    tab._session_igpu_spin.setValue(1500)
    combo.setCurrentIndex(idx)
    combo.activated.emit(idx)
    assert tab._session_igpu_spin.value() == 0


# --- Leave shows the value in force ------------------------------------------------


def test_session_leave_shows_current_values():
    from corecycler.gui import tuner_tab as tt
    from corecycler.profiles.workload import CurrentState

    tab = _tuner_tab()
    state = CurrentState(fmax_mhz=5100.0, igpu_max_mhz=2800, limits=(132, 152, 154))
    with patch.object(tt, "_read_current_limits", return_value=state):
        tab._refresh_session_current()
    assert tab._session_fmax_spin.specialValueText() == "5100 MHz"
    assert [s.specialValueText() for s in tab._session_power_spins] == [
        "132 W",
        "152 W",
        "154 W",
    ]
    assert tab._session_igpu_spin.specialValueText() == "2800 MHz"


def test_session_leave_unreadable_says_unknown():
    from corecycler.gui import tuner_tab as tt

    tab = _tuner_tab()
    with patch.object(tt, "_read_current_limits", return_value=None):
        tab._refresh_session_current()
    assert tab._session_fmax_spin.specialValueText() == "Leave"


def test_side_panel_shows_saved_core_states():
    from types import SimpleNamespace

    from corecycler.tuner.state import TunerPhase

    tab = _tuner_tab()
    tab._engine = SimpleNamespace(
        core_states={
            0: SimpleNamespace(phase=TunerPhase.CONFIRMED, current_offset=-30),
            7: SimpleNamespace(phase=TunerPhase.COARSE_SEARCH, current_offset=-48),
        }
    )
    tab._active_test_core = 7
    seen = []
    tab.tuner_core_testing.connect(lambda c, s: seen.append((c, s)))
    tab._sync_core_sidebar()
    assert (7, "testing") in seen
    assert seen[0][0] == 0 and seen[0][1] != "pending"


# --- history: load and resume --------------------------------------------------


def test_load_to_co_survives_the_tab_reread():
    # Opening the CO tab re-reads live values into the same boxes; the loaded
    # profile must land after that, not be overwritten by it.
    from types import SimpleNamespace

    from corecycler.gui.main_window import MainWindow

    calls = []
    fake = SimpleNamespace(
        _tabs=SimpleNamespace(setCurrentWidget=lambda w: calls.append("switch")),
        _smu_tab=SimpleNamespace(set_co_profile=lambda p: calls.append(("load", p))),
    )
    MainWindow._on_load_co_profile(fake, {0: -50})
    assert calls == ["switch", ("load", {0: -50})]


def test_history_resume_button_emits_the_session(monkeypatch):
    from types import SimpleNamespace

    from corecycler.gui.history_tab import HistoryTab

    tab = HistoryTab(None)
    seen = []
    tab.resume_session_requested.connect(seen.append)
    tab._selected_tuner_session = SimpleNamespace(id=8, status="aborted")
    tab._on_resume_session()
    assert seen == [8]


def test_resume_from_history_resumes_an_aborted_session():
    from types import SimpleNamespace

    from corecycler.gui import tuner_tab as tt

    tab = _tuner_tab()
    tab._db = object()
    resumed = []
    with (
        patch.object(tt.tp, "get_session", return_value=SimpleNamespace(id=8, status="aborted")),
        patch.object(tab, "_resume_session", side_effect=resumed.append),
    ):
        tab.resume_from_history(8)
    assert resumed == [8]


def test_abort_click_leaves_resume_clickable():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    tab = _tuner_tab()
    tab._db = MagicMock()
    tab._db.list_recoverable_tuner_sessions.return_value = [SimpleNamespace(id=8, status="aborted")]
    tab._db.latest_session_activity.return_value = None
    engine = MagicMock()
    engine.core_states = {}
    # The engine reports idle from inside abort(), as the real one does.
    engine.abort.side_effect = lambda: tab._on_status_changed("idle")
    tab._engine = engine
    with (
        patch.object(tab, "_release_tuner_lock"),
        patch.object(tab, "_refresh_session_summary"),
        patch.object(tab, "_refresh_retest_panel"),
    ):
        tab._on_abort()
    assert tab._resume_btn.isEnabled()


def test_untouched_session_box_steps_from_the_current_value():
    from corecycler.gui.tuner_tab import _LeaveSpin

    spin = _LeaveSpin(400, 7000, " MHz", 25)
    spin.show_current(4800)
    spin.stepBy(1)
    assert spin.value() == 4825
    spin.setValue(0)
    spin.stepBy(-1)
    assert spin.value() == 4775
