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
    monkeypatch.setattr(stock_values, "_changed", False)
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


def test_first_untouched_read_becomes_stock_and_board_cap_is_max(isolated):
    board_limits.remember("stapm", 150)
    tab = _tab()
    tab._persist_st = {"active_profile_exists": False}
    tab._on_sample(_reading())
    assert tab._apu_row["stapm"].note.text() == "Stock 132 W · Max 150 W"
    assert board_limits.load()["stock_stapm"] == 132


def test_max_hidden_when_unknown():
    tab = _tab()
    tab._persist_st = {}
    tab._on_sample(_reading())
    assert tab._apu_row["slow"].note.text() == "Stock 142 W"


def test_stock_beside_not_readable_cell(isolated):
    board_limits.remember("stock_ppt", 120)
    tab = _tab()
    assert tab._pbo["ppt"].specialValueText() == "not readable"
    assert tab._pbo_row["ppt"].note.text() == "Stock 120 W"
    assert tab._apu_row["tdc_soc"].note.text() == "Stock ?"
    assert tab._pbo_row["scalar"].note.text() == "Stock 1x"


def test_value_set_here_is_never_stored_as_stock():
    tab = _tab()
    tab._persist_st = {}
    stock_values.mark_changed()
    tab._on_sample(_reading(stapm=99.0))
    assert "stock_stapm" not in board_limits.load()
    assert tab._apu_row["stapm"].note.text() == "Stock ?"


def test_saved_profile_or_unknown_persist_blocks_learning():
    tab = _tab()
    tab._on_sample(_reading())  # persistence status not read yet
    tab._persist_st = {"active_profile_exists": True}
    tab._on_slow({"persist": {"active_profile_exists": True}, "pbo": PboInfo(ppt_w=200.0)})
    assert not any(k.startswith("stock_") for k in board_limits.load())


def test_run_confirmed_write_stops_learning():
    tab = _tab()
    tab._zen.run_write.return_value = (True, "ok")
    with patch("corecycler.gui.zensmu_tab.QMessageBox.question") as q:
        q.return_value = __import__("PySide6.QtWidgets", fromlist=["QMessageBox"]).QMessageBox.StandardButton.Yes
        tab._run_confirmed("t", ["x"])
    assert stock_values.changed()
