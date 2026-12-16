"""ZenSMU boxes show "Stock X · Max Y" beside the value, learned only from untouched reads."""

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
    zen.profile_list.return_value = []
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


def test_stock_comes_from_fused_and_board_cap_is_max(isolated):
    board_limits.remember("stapm", 150)
    tab = _tab()
    tab._on_slow({"persist": {}, "pbo": PboInfo(ppt_w=152.0, fused=FUSED)})
    assert tab._apu_row["stapm"].note.text() == "Stock 55 W · Max 150 W"
    assert tab._pbo_row["ppt"].note.text() == "Stock 160 W"
    assert tab._apu_row["tdc_soc"].note.text() == "Stock 55 A"
    assert tab._pbo_row["edc"].note.text() == "Stock ?"  # null in fused
    assert tab._pbo_row["fmax"].note.text() == "Stock ?"


def test_nothing_is_written_to_board_limits(isolated):
    tab = _tab()
    tab._on_sample(_reading())
    tab._on_slow({"persist": {}, "pbo": PboInfo(ppt_w=152.0, fused=FUSED)})
    assert not isolated.exists()


def test_stock_button_fills_box_without_writing():
    tab = _tab()
    tab._on_slow({"persist": {}, "pbo": PboInfo(ppt_w=152.0, fused=FUSED)})
    row = tab._pbo_row["ppt"]
    assert row.stock_btn.isEnabled()
    row.stock_btn.click()
    assert tab._pbo["ppt"].value() == 160
    assert tab._pbo["ppt"].editing
    tab._zen.run_write.assert_not_called()
    assert "160 W" in row.stock_btn.toolTip()


def test_buttons_disabled_when_unknown():
    tab = _tab()
    row = tab._pbo_row["edc"]
    assert not row.stock_btn.isEnabled()
    assert not row.max_btn.isEnabled()
    assert "not known" in row.stock_btn.toolTip()


def test_igpu_stock_button_fills():
    tab = _tab()
    tab._igpu_clk.setRange(600, 2900)
    tab._igpu_clk.setValue(1000)
    tab._igpu_stock_btn.click()
    assert tab._igpu_clk.value() == 2900
    tab._zen.run_write.assert_not_called()


def test_stock_beside_not_readable_cell(isolated):
    tab = _tab()
    tab._on_slow({"persist": {}, "pbo": PboInfo(ppt_w=None, fused=FUSED)})
    assert tab._pbo["ppt"].specialValueText() == "not readable"
    assert tab._pbo_row["ppt"].note.text() == "Stock 160 W"
    assert tab._apu_row["stapm_time"].note.text() == "Stock ?"
    assert tab._pbo_row["scalar"].note.text() == "Stock 1x"
