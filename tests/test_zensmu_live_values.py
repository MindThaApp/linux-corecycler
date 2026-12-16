"""ZenSMU tab: the profile editor shows what the chip runs now, and no box says "unchanged"."""

from unittest.mock import MagicMock, patch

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


def test_now_labels_show_fmax_igpu_and_os_mode():
    tab = _tab()
    tab._on_slow({"pbo": PboInfo(ppt_w=155, tdc_a=176, edc_a=200, tctl_c=95, scalar=1, fmax_mhz=4800)})
    assert _now(tab)["fmax"] == "now 4800 MHz"
    tab._on_slow({"pbo": PboInfo(fmax_mhz=3550), "fmax_limit": 3400, "os_power_mode": "performance"})
    assert _now(tab)["fmax"] == "now 3400 MHz"
    assert _now(tab)["os_mode"].startswith("now ") and _now(tab)["os_mode"] != "now ?"


def _visible_texts(tab):
    from PySide6.QtWidgets import QAbstractSpinBox, QComboBox

    tab.resize(1200, 3000)
    tab.show()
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
