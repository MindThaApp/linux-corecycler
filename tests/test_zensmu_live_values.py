"""ZenSMU tab: boxes show the values in force, follow them, and no box says "unchanged"."""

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
