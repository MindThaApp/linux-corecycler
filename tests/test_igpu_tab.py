"""The iGPU Tuning tab: caution gating, start/resume, resume-from and restore (all hardware faked)."""

from __future__ import annotations

import sys as _sys
import threading

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

from corecycler import service as svc
from corecycler.engine.backends import gpu_load as gl
from corecycler.gui import igpu_tab as it
from corecycler.tuner import igpu_tuner as igt
from tests.test_igpu_tuning import Monitor, Zen


@pytest.fixture(autouse=True, scope="module")
def _qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    import corecycler.config.paths as paths

    monkeypatch.setattr(paths, "user_home", lambda: tmp_path / "home")
    monkeypatch.setattr(igt, "LOAD_EXIT_GRACE_S", 0.0)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warnings.append(a[2]))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    warnings.clear()


warnings: list[str] = []


class QuickLoad:
    """Ends at once with no error: the slot then passes."""

    def __init__(self):
        self.done = threading.Event()

    def start(self):
        self.done.set()

    def stop(self, wait=True):
        pass

    def result(self):
        return gl.LoadResult(1.0, None, 1)


def _tab(zen=None, *, confirm=True, problems=(), answers=True, service=False):
    zen = zen or Zen()
    calls = {"confirm": 0}

    def confirm_fn(_w):
        calls["confirm"] += 1
        return confirm

    tab = it.IgpuTab(
        zen=zen,
        preflight=lambda cfg, zen=None: list(problems),
        factories=lambda cfg: (lambda mixed: QuickLoad(), Monitor),
        confirm=confirm_fn,
        ask=lambda _t, _q: answers,
        use_service=lambda: service,
        tuner_kw={
            "sleep": lambda _s: None,
            "scan": lambda _s: None,
            "boot_id": lambda: "b",
            "read_cap": lambda: None,
            "card_max": lambda: 2900,
        },
    )
    return tab, zen, calls


def _wait(tab):
    if tab._worker is not None:
        assert tab._worker.wait(10_000)
    QApplication.processEvents()
    if tab._worker is not None:  # the queued finished signal not delivered yet
        tab._on_finished()


def test_caution_dialog_needs_i_understand():
    d = it.CautionDialog()
    assert not d.start_btn.isEnabled()
    d.understand.setChecked(True)
    assert d.start_btn.isEnabled()
    d.understand.setChecked(False)
    assert not d.start_btn.isEnabled()
    text = it.CAUTION_TEXT
    for words in ("freezes the graphics chip", "-17", "-15", "steps of 2", "-5 to -10", "Save your work"):
        assert words in text
    assert "Continue automatically after a crash" in text


def test_start_without_confirming_does_nothing():
    tab, zen, calls = _tab(confirm=False)
    tab.start()
    assert calls["confirm"] == 1 and igt.load_state() is None and zen.values == []
    lock = svc.acquire_tuner_lock()
    assert lock is not None  # the tab took no lock
    lock.unlock()


def test_problems_stop_start_before_the_caution():
    tab, zen, calls = _tab(problems=["no GPU load tool found (install vkmark or glmark2)"])
    tab.start()
    assert calls["confirm"] == 0 and "vkmark" in warnings[0] and zen.values == []


def test_start_runs_the_search_in_a_worker_and_ends_at_zero():
    tab, zen, _ = _tab()
    tab.floor_spin.setValue(-4)
    tab.soak_spin.setValue(0.5)
    tab.confirm_spin.setValue(1)
    tab.start()
    _wait(tab)
    st = igt.load_state()
    assert st.status == igt.COMPLETED and st.result_value == -4
    assert zen.values[-1] == 0
    tab.refresh()
    assert tab.apply_btn.isEnabled() and not tab.resume_btn.isEnabled()
    assert "Proven: -4 (confirmed)" in tab.summary_label.text()
    lock = svc.acquire_tuner_lock()
    assert lock is not None  # released when the worker finished
    lock.unlock()


def test_start_is_refused_while_another_tuner_holds_the_lock():
    lock = svc.acquire_tuner_lock()
    try:
        tab, zen, _ = _tab()
        tab.start()
        assert tab._worker is None and zen.values == []
    finally:
        lock.unlock()


def _paused_session(value=-8):
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.status, st.phase, st.next_value, st.fail_bound = igt.PAUSED, igt.CONFIRM, value, value - 2
    st.tests = [
        {"value": value, "kind": igt.SOAK, "verdict": igt.PASS},
        {"value": value - 2, "kind": igt.SOAK, "verdict": igt.FAIL, "reason": "ring timeout"},
    ]
    igt.save_state(st)


def test_status_shows_proven_failed_and_next():
    _paused_session()
    tab, _, _ = _tab()
    text = tab.summary_label.text()
    assert "Proven: -8" in text and "Failed: -10" in text and "Next: confirm -8" in text
    assert tab.resume_btn.isEnabled() and tab.restore_btn.isEnabled() and not tab.apply_btn.isEnabled()
    assert not tab.pause_btn.isEnabled()


def test_resume_testing_completes_the_confirm():
    _paused_session()
    tab, zen, _ = _tab()
    tab.resume()
    _wait(tab)
    st = igt.load_state()
    assert st.status == igt.COMPLETED and st.result_value == -8 and zen.values[-1] == 0


def test_resume_from_edit():
    _paused_session()
    tab, _, _ = _tab()
    tab.resume_from_spin.setValue(-12)
    tab.set_resume_from()
    st = igt.load_state()
    assert st.next_value == -12 and st.phase == igt.CONFIRM
    assert "untested" in tab.log_view.toPlainText()


def test_restore_last_known_good_asks_and_writes_the_proven_value():
    _paused_session()
    tab, zen, _ = _tab(answers=False)
    tab.restore_good()
    assert zen.values == []
    tab._ask = lambda _t, _q: True
    tab.restore_good()
    assert zen.values == [-8]
    assert "Restore last known good" in igt.load_state().log[-1]


def test_manual_igpu_co_refuses_while_tuning_and_applies_otherwise(monkeypatch):
    tab, zen, _ = _tab()
    monkeypatch.setattr(it.QMessageBox, "warning", lambda *a, **k: None)
    monkeypatch.setattr(it.IgpuTab, "is_running", property(lambda self: True))
    assert tab.apply_manual(-5) is False
    assert zen.values == []
    monkeypatch.setattr(it.IgpuTab, "is_running", property(lambda self: False))
    assert tab.apply_manual(-5) is True
    assert zen.values == [-5] and tab.last_igpu_co == -5


def test_start_hands_over_to_the_service(monkeypatch):
    from corecycler import service_install

    started = []
    monkeypatch.setattr(service_install.TunerService, "start", lambda self, spec=None: started.append(1) or (True, ""))
    monkeypatch.setattr(service_install, "current_spec", lambda: None)
    tab, zen, _ = _tab(service=True)
    tab.start()
    req = svc.take_request()
    assert started and req["action"] == svc.IGPU_START and zen.values == []


def test_buttons_explain_themselves_in_tooltips():
    tab, _, _ = _tab()
    for b in tab.findChildren(QPushButton):
        assert b.toolTip(), b.text()


def test_a_leftover_value_of_this_boot_is_set_back_to_zero_at_start():
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.inflight = {"value": -12, "kind": igt.SOAK, "started": 1.0, "boot_id": igt.boot_id()}
    igt.save_state(st)
    tab, zen, _ = _tab()
    assert zen.values == [0] and "set back to 0" in tab.log_view.toPlainText()
    assert igt.load_state().inflight is not None  # still counted as failed on resume


def test_a_leftover_from_an_earlier_boot_needs_nothing():
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.inflight = {"value": -12, "kind": igt.SOAK, "started": 1.0, "boot_id": "an-earlier-boot"}
    igt.save_state(st)
    _, zen, _ = _tab()
    assert zen.values == []


# --- advanced: below -15 ---------------------------------------------------------


def test_below_floor_is_off_by_default():
    tab, _, _ = _tab()
    assert not tab.allow_below_check.isChecked()
    assert tab.floor_spin.minimum() == igt.HARD_FLOOR
    assert tab.config().allow_below_hard_floor is False


def test_ticking_below_floor_asks_and_widens_every_box():
    tab, _, _ = _tab(answers=True)
    tab.allow_below_check.setChecked(True)
    for spin in (tab.start_spin, tab.floor_spin, tab.manual_spin, tab.resume_from_spin):
        assert spin.minimum() == igt.ABSOLUTE_FLOOR
    tab.floor_spin.setValue(-25)
    cfg = tab.config()
    assert cfg.allow_below_hard_floor is True and cfg.floor == -25
    assert cfg.validate() == []


def test_declining_the_question_leaves_it_off():
    tab, _, _ = _tab(answers=False)
    tab.allow_below_check.setChecked(True)
    assert not tab.allow_below_check.isChecked()
    assert tab.floor_spin.minimum() == igt.HARD_FLOOR


def test_unticking_brings_values_back_inside_minus_15():
    tab, _, _ = _tab(answers=True)
    tab.allow_below_check.setChecked(True)
    tab.floor_spin.setValue(-25)
    tab.allow_below_check.setChecked(False)
    assert tab.floor_spin.value() == igt.HARD_FLOOR
    assert tab.config().validate() == []


def test_caution_text_names_no_single_machine():
    assert "this PC" not in it.CAUTION_TEXT
    assert "this machine" not in it._IGPU_WARNING


class TestInstallGpuTool:
    def test_button_shows_only_without_a_tool(self, monkeypatch):
        monkeypatch.setattr(it.gl, "find_tools", lambda **_: {})
        tab, _, _ = _tab()
        tab._refresh_install_btn()
        assert not tab.install_btn.isHidden()
        monkeypatch.setattr(it.gl, "find_tools", lambda **_: {"vkmark": object()})
        tab._refresh_install_btn()
        assert tab.install_btn.isHidden()

    def test_install_asks_then_runs_apt_for_vkmark(self, monkeypatch):
        monkeypatch.setattr(it.gl, "find_tools", lambda **_: {})
        monkeypatch.setattr(it.shutil, "which", lambda n: "/usr/bin/apt-get" if n == "apt-get" else None)
        calls = []
        tab, _, _ = _tab()
        tab._install_run = lambda argv: (calls.append(argv), (True, ""))[1]
        tab._install_gpu_tool(wait=True)
        assert calls and calls[0][-1] == "vkmark" and "install" in calls[0]

    def test_install_declined_runs_nothing(self, monkeypatch):
        monkeypatch.setattr(it.gl, "find_tools", lambda **_: {})
        calls = []
        tab, _, _ = _tab(answers=False)
        tab._install_run = lambda argv: (calls.append(argv), (True, ""))[1]
        tab._install_gpu_tool(wait=True)
        assert calls == []
