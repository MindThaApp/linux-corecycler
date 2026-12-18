"""Profile editor boxes show "Stock X · Max Y" beside the value, learned only from untouched reads."""

from unittest.mock import MagicMock, patch

import pytest

from corecycler.power import board_limits, stock_values
from corecycler.power.zensmu import PboInfo, PowerReading, ZenSmu


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    path = tmp_path / "board-limits.json"
    monkeypatch.setattr(board_limits, "default_path", lambda: path)
    monkeypatch.setattr("corecycler.gui.zensmu_tab.user_home", lambda: tmp_path)
    monkeypatch.setattr(stock_values, "_CPUFREQ", tmp_path / "none")
    return path


def _tab():
    from corecycler.gui.zensmu_tab import ZenSmuTab

    zen = MagicMock(spec=ZenSmu)
    zen.available.return_value = True
    zen.telemetry.return_value = None
    zen.pbo_get.return_value = None
    zen.persist_status.return_value = None
    clock = MagicMock()
    clock.read.return_value = None
    with patch("corecycler.gui.zensmu_tab.threading.Thread"):
        return ZenSmuTab(
            zen,
            capabilities=frozenset({"apu_dptc", "pbo_limits", "pbo_scalar", "fmax_boost_limit"}),
            igpu_clock=clock,
            igpu_boot=MagicMock(),
        )


def _reading(stapm=132.0):
    return PowerReading(stapm_limit_w=stapm, slow_limit_w=142.0, fast_limit_w=155.0, apu_slow_limit_w=154.0)


FUSED = {
    "ppt_w": 160,
    "slow_w": 140,
    "fast_w": 160,
    "apu_slow_w": 40,
    "vdd_tdc_a": 224,
    "edc_a": None,
    "soc_tdc_a": 55,
    "tdp_w": 55,
    "tjmax_c": 95,
}


def _rows(tab):
    return tab._workload_panel._stock_rows


def _spin(tab, key):
    return tab._workload_panel._spins[key]


def test_stock_comes_from_fused_and_board_cap_is_max(isolated):
    board_limits.remember("stapm", 150)
    tab = _tab()
    tab._on_slow({"persist": {}, "pbo": PboInfo(ppt_w=152.0, fused=FUSED)})
    rows = _rows(tab)
    assert rows["stapm"].note.text() == "Stock 55 W · Max 150 W"
    assert rows["ppt"].note.text() == "Stock 160 W"
    assert rows["tdc_soc"].note.text() == "Stock 55 A"
    assert rows["edc"].note.text() == "Stock ?"  # null in fused
    assert rows["fmax"].note.text() == "Stock ?"


def test_nothing_is_written_to_board_limits(isolated):
    tab = _tab()
    tab._on_sample(_reading())
    tab._on_slow({"persist": {}, "pbo": PboInfo(ppt_w=152.0, fused=FUSED)})
    assert not isolated.exists()


def test_stock_button_fills_box_without_writing():
    tab = _tab()
    tab._on_slow({"persist": {}, "pbo": PboInfo(ppt_w=152.0, fused=FUSED)})
    row = _rows(tab)["ppt"]
    assert row.stock_btn.isEnabled()
    assert _spin(tab, "ppt").unset
    row.stock_btn.click()
    assert _spin(tab, "ppt").value() == 160
    tab._zen.run_write.assert_not_called()
    assert "160 W" in row.stock_btn.toolTip()


def test_buttons_disabled_when_unknown():
    tab = _tab()
    row = _rows(tab)["edc"]
    assert not row.stock_btn.isEnabled()
    assert not row.max_btn.isEnabled()
    assert "not known" in row.stock_btn.toolTip()


def test_igpu_stock_button_fills():
    from corecycler.power.igpu_clock import IgpuClockState

    tab = _tab()
    tab._show_igpu_clock(IgpuClockState("auto", 600, 2900, 600, 2900, 800))
    panel = tab._workload_panel
    panel._igpu_auto.setChecked(False)
    panel._igpu_mhz.setValue(1000)
    panel._igpu_stock.stock_btn.click()
    assert panel._igpu_mhz.value() == 2900
    assert panel._igpu_stock.max_btn.isEnabled()
    tab._zen.run_write.assert_not_called()


def test_stock_beside_not_set_box(isolated):
    tab = _tab()
    tab._on_slow({"persist": {}, "pbo": PboInfo(ppt_w=None, fused=FUSED)})
    assert _spin(tab, "ppt").specialValueText() == "Not set"
    rows = _rows(tab)
    assert rows["ppt"].note.text() == "Stock 160 W"
    assert rows["stapm_time"].note.text() == "Stock ?"
    assert rows["scalar"].note.text() == "Stock 1x"


def test_every_button_checkbox_and_spin_box_in_the_tab_has_a_tooltip():
    from PySide6.QtWidgets import QAbstractSpinBox, QCheckBox, QPushButton, QToolButton

    tab = _tab()
    kinds = (QPushButton, QCheckBox, QToolButton)
    buttons = [w.text() for k in kinds for w in tab.findChildren(k) if not w.toolTip().strip()]
    spins = [w.accessibleName() or w.prefix() for w in tab.findChildren(QAbstractSpinBox) if not w.toolTip().strip()]
    assert buttons == [] and spins == []
    names = {w.text() for k in kinds for w in tab.findChildren(k)}
    for label in ("Apply", "Save", "Try now", "Use at boot", "Stop at boot", "Change", "Stop re-applying",
                  "Allow extreme values", "Fill weak", "Clear limits", "Stock", "Max"):  # fmt: skip
        assert label in names


def test_persistence_buttons_pass_their_action():
    tab = _tab()
    for action, btn in tab._persist_btns.items():
        with patch.object(tab, "_persist") as persist:
            btn.click()
        persist.assert_called_once_with(action)
