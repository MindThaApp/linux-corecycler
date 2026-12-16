"""ZenSMU tab: boxes show the values in force, follow them, and no box says "unchanged"."""

from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtWidgets import QApplication

from corecycler.power.zensmu import PboInfo, PowerReading, ZenSmu

QApplication.instance() or QApplication([])


def _tab(caps=frozenset({"apu_dptc", "pbo_limits", "pbo_scalar", "fmax_boost_limit"})):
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
        tab = ZenSmuTab(zen, capabilities=caps, igpu_clock=clock, igpu_boot=MagicMock())
    return tab


def _reading(stapm=132.0, slow=142.0, fast=155.0, apu_slow=154.0):
    return PowerReading(stapm_limit_w=stapm, slow_limit_w=slow, fast_limit_w=fast, apu_slow_limit_w=apu_slow)


def test_power_boxes_follow_the_live_limits():
    tab = _tab()
    tab._on_sample(_reading())
    assert tab._apu["stapm"].value() == 132
    tab._on_sample(_reading(stapm=120.0))  # set elsewhere (profile, boot)
    assert tab._apu["stapm"].value() == 120


def test_a_box_being_edited_is_not_overwritten():
    tab = _tab()
    tab._on_sample(_reading())
    tab._apu["stapm"].setValue(110)  # the user's edit, not applied yet
    tab._on_sample(_reading())
    assert tab._apu["stapm"].value() == 110


def test_after_apply_the_boxes_follow_again():
    tab = _tab()
    tab._on_sample(_reading())
    tab._apu["stapm"].setValue(110)
    with patch.object(tab, "_run_confirmed", return_value=True):
        tab._apply_apu()
    tab._on_sample(_reading(stapm=110.0))
    tab._on_sample(_reading(stapm=125.0))
    assert tab._apu["stapm"].value() == 125


def test_pbo_boxes_follow_the_live_values():
    tab = _tab()
    tab._on_slow({"pbo": PboInfo(ppt_w=155, tdc_a=176, edc_a=200, tctl_c=95, scalar=1, fmax_mhz=4800)})
    assert tab._pbo["fmax"].value() == 4800
    tab._on_slow({"pbo": PboInfo(ppt_w=155, tdc_a=176, edc_a=200, tctl_c=95, scalar=1, fmax_mhz=4500)})
    assert tab._pbo["fmax"].value() == 4500


def _visible_texts(tab):
    from PySide6.QtWidgets import QAbstractSpinBox, QComboBox

    tab.resize(1200, 3000)
    tab.show()
    tab._show_advanced(True)
    QApplication.processEvents()
    texts = []
    for w in tab.findChildren(QAbstractSpinBox):
        if w.isVisible():
            texts.append(w.text())
    for w in tab.findChildren(QComboBox):
        if w.isVisible():
            texts.append(w.currentText())
    tab.hide()
    return texts


def test_no_visible_box_says_unchanged():
    tab = _tab()
    tab._on_sample(_reading())
    tab._on_slow({"pbo": PboInfo(ppt_w=155, tdc_a=176, edc_a=200, tctl_c=95, scalar=1, fmax_mhz=4800)})
    assert not [t for t in _visible_texts(tab) if "unchanged" in t.lower()]


def test_unsupported_shaper_is_hidden():
    tab = _tab()
    tab._apply_caps(frozenset({"apu_dptc"}), tab._zen.info())
    tab.show()
    QApplication.processEvents()
    assert not tab._groups["shaper"].isVisible()
    tab.hide()


# --- boxes ZenSMU cannot read back --------------------------------------------


@pytest.fixture
def remembered(tmp_path, monkeypatch):
    import corecycler.gui.zensmu_tab as zt

    f = tmp_path / "zensmu-set.json"
    monkeypatch.setattr(zt, "_remembered_path", lambda: f)
    monkeypatch.setattr(zt, "_boot_id", lambda: "boot-a")
    return f


def _row_shown(tab, key):
    return not tab._apu_row[key].isHidden() and tab._apu_form.isRowVisible(tab._apu_row[key])


def test_unreadable_boxes_are_shown_as_not_readable(remembered):
    tab = _tab()
    for key in ("stapm_time", "slow_time", "tdc_soc", "edc_soc", "apu_skin"):
        assert tab._apu_form.isRowVisible(tab._apu_row[key]), key
        assert tab._apu[key].text() == "not readable"
    assert tab._apu_form.isRowVisible(tab._apu_mode)
    assert tab._apu_mode.currentText() == "not readable"


def test_an_untouched_unreadable_box_sends_nothing(remembered):
    tab = _tab()
    tab._on_sample(_reading())
    tab._apu["stapm"].setValue(120)
    with patch.object(tab, "_run_confirmed", return_value=True) as run:
        tab._apply_apu()
    args = run.call_args.args[1]
    assert "--stapm-time" not in " ".join(args) and "--mode" not in args


def test_set_values_are_remembered_for_this_boot(remembered):
    tab = _tab()
    tab._apu["stapm_time"].setValue(300)
    tab._apu_mode.setCurrentText("max-performance")
    with patch.object(tab, "_run_confirmed", return_value=True):
        tab._apply_apu()
    again = _tab()
    assert again._apu["stapm_time"].value() == 300
    assert again._apu_mode.currentText() == "max-performance"
    assert again._apu["slow_time"].text() == "not readable"


def test_a_failed_apply_remembers_nothing(remembered):
    tab = _tab()
    tab._apu["stapm_time"].setValue(300)
    with patch.object(tab, "_run_confirmed", return_value=False):
        tab._apply_apu()
    assert _tab()._apu["stapm_time"].text() == "not readable"


def test_values_from_another_boot_are_forgotten(remembered, monkeypatch):
    import corecycler.gui.zensmu_tab as zt

    tab = _tab()
    tab._apu["stapm_time"].setValue(300)
    with patch.object(tab, "_run_confirmed", return_value=True):
        tab._apply_apu()
    monkeypatch.setattr(zt, "_boot_id", lambda: "boot-b")
    assert _tab()._apu["stapm_time"].text() == "not readable"


def test_unreadable_pbo_edc_is_shown(remembered):
    tab = _tab()
    tab._on_slow({"pbo": PboInfo(ppt_w=155, tdc_a=176, edc_a=None, tctl_c=95, scalar=1, fmax_mhz=4450)})
    assert tab._pbo_form.isRowVisible(tab._pbo_row["edc"])
    assert tab._pbo["edc"].text() == "not readable"


# --- "now" labels in the profile editor ------------------------------------------


def _now(tab):
    return {k: lab.text() for k, lab in tab._workload_panel._now.items()}


def test_now_labels_follow_the_live_limits():
    tab = _tab()
    assert _now(tab)["stapm"] == "now ?"
    tab._on_sample(_reading())
    assert _now(tab)["stapm"] == "now 132 W"
    tab._on_sample(_reading(stapm=125.0))
    now = _now(tab)
    assert (now["stapm"], now["slow"], now["fast"]) == ("now 125 W", "now 142 W", "now 155 W")


def test_now_labels_show_question_mark_when_unreadable():
    tab = _tab()
    tab._on_sample(_reading())
    tab._on_sample(None)
    assert {_now(tab)[k] for k in ("stapm", "slow", "fast")} == {"now ?"}
    tab._on_slow({"pbo": None, "fmax_limit": None, "igpu_clock": None, "os_power_mode": None})
    assert {_now(tab)[k] for k in ("fmax", "igpu", "os_mode")} == {"now ?"}


def test_now_labels_show_fmax_and_os_mode():
    tab = _tab()
    tab._on_slow({"pbo": PboInfo(fmax_mhz=4800)})
    assert _now(tab)["fmax"] == "now 4800 MHz"
    tab._on_slow({"pbo": PboInfo(fmax_mhz=3550), "fmax_limit": 3400, "os_power_mode": "performance"})
    assert _now(tab)["fmax"] == "now 3400 MHz"
    assert _now(tab)["os_mode"] == "now Performance"
