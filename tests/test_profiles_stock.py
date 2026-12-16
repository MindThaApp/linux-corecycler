"""The built-in, read-only Stock profile: list, plan, never on disk, copies, auto-switch id."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from corecycler.gui.profiles_panel import ProfilesPanel
from corecycler.power import core_limits, fmax_floor, stock_values
from corecycler.profiles import builtin, store
from corecycler.profiles import workload as wl
from corecycler.profiles.results import STOCK_CPU, STOCK_GPU, list_results

Q = "corecycler.gui.profiles_panel.QMessageBox.question"
YES = QMessageBox.StandardButton.Yes
FUSED = {"tdp_w": 120, "slow_w": 140, "fast_w": 160}


def _mk(tmp_path):
    QApplication.instance() or QApplication([])
    zen = MagicMock()
    zen.pbo_get.return_value = MagicMock(fmax_mhz=4800.0)
    zen.run_write.return_value = (True, "ok")
    zen.telemetry.return_value = None
    ig = MagicMock()
    ig.read.return_value = MagicMock(range_max=2900, od_max=2900)
    ig.set_max.return_value = (True, "ok")
    return ProfilesPanel(
        zen, ig, base=tmp_path, snapshot_rows=lambda: [], is_tuning=lambda: False, async_io=False,
        directory=tmp_path / "profiles",
    )  # fmt: skip


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.setattr(stock_values, "maximum", lambda key, path=None: 5100 if key == "fmax" else None)
    monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: 4150)
    return _mk(tmp_path)


def _names(p):
    return [p._list.item(i).data(0x0100) for i in range(p._list.count())]


def _texts(p):
    return [p._list.item(i).text() for i in range(p._list.count())]


def _select(p, name):
    p._list.setCurrentRow(_names(p).index(name))


def _plan(prof, results):
    cur = wl.CurrentState(fmax_mhz=4800.0, igpu_max_mhz=2000, limits=(100, 100, 100))
    return wl.plan_apply(prof, results, cur, False, 2900, capper=None, cpu_base=None)


def test_stock_is_first_proven_and_not_on_disk(panel, tmp_path):
    assert _names(panel)[0] == builtin.STOCK_ID
    assert _texts(panel)[0] == "[Proven] Stock"
    assert not any(p.stem.startswith("Stock") for p in (tmp_path / "profiles").glob("*"))
    assert panel._current_name() != builtin.STOCK_ID  # a user profile is still the default selection


def test_user_profile_named_stock_coexists(tmp_path, monkeypatch):
    monkeypatch.setattr(stock_values, "maximum", lambda key, path=None: None)
    p = _mk(tmp_path)
    store.create(tmp_path / "profiles", wl.WorkloadProfile(name="Stock", fmax_mhz=3000))
    p.reload()
    assert _texts(p)[0] == "[Proven] Stock (built-in)"
    assert "Stock" in _names(p) and builtin.STOCK_ID in _names(p)
    assert store.find("Stock", tmp_path / "profiles").profile.fmax_mhz == 3000  # untouched


def test_stock_plan_lifts_everything(panel, monkeypatch, tmp_path):
    prof = builtin.stock_profile(FUSED)
    assert (prof.stapm_w, prof.slow_w, prof.fast_w) == (120, 140, 160)
    assert (prof.cpu_result, prof.gpu_result) == (STOCK_CPU, STOCK_GPU)
    assert prof.fmax_mhz == 5100 and prof.igpu_max_mhz == stock_values.stock("igpu_clk") == 2900
    assert prof.os_power_mode == "balanced"
    monkeypatch.setattr(core_limits, "current", lambda capper=None: {0: 3000})
    results = list_results(base=tmp_path, rows=[])
    assert wl.check(prof, results, 2900).proven
    plan = _plan(prof, results)
    assert not plan.refused
    labels = [s.label for s in plan.steps]
    assert any("Reset core offsets" in t for t in labels)
    assert any(s.core_mhz == () for s in plan.steps)  # per-core limits lifted
    fmax = next(s for s in plan.steps if s.fmax is not None)
    assert fmax.fmax == 5100 and fmax.fmax_limit is None  # no Linux clock limit
    assert any("OS power mode to Balanced" in t for t in labels)
    assert any("iGPU offset to 0" in t for t in labels) and any("2900" in t for t in labels)
    assert any("120/140/160" in t for t in labels)


def test_stock_with_unknown_fused_leaves_power_not_set(panel):
    prof = builtin.stock_profile(None)
    assert (prof.stapm_w, prof.slow_w, prof.fast_w) == (None, None, None)
    assert "Not set" in builtin.unknown_note(prof)
    _select(panel, builtin.STOCK_ID)
    assert "Not set" in panel._status.text()
    assert panel._stapm.opt() is None


def test_fused_values_reach_the_editor(panel):
    _select(panel, builtin.STOCK_ID)
    panel.refresh_stock(fused=FUSED)
    assert panel._stapm.opt() == 120 and panel._fast.opt() == 160 and panel._fmax.opt() == 5100


def test_read_only_editor_and_disabled_buttons(panel):
    _select(panel, builtin.STOCK_ID)
    assert not panel._fields.isEnabled()
    for b in (panel._save_btn, panel._rename_btn, panel._delete_btn):
        assert not b.isEnabled() and "read-only" in b.toolTip()
    assert panel._dup_btn.isEnabled() and panel._try_btn.isEnabled() and panel._apply_btn.isEnabled()
    _select(panel, "Quiet")
    assert panel._fields.isEnabled() and panel._save_btn.isEnabled() and panel._delete_btn.isEnabled()
    assert "read-only" not in panel._save_btn.toolTip()


def test_rename_delete_save_do_nothing_for_stock(panel, tmp_path):
    _select(panel, builtin.STOCK_ID)
    before = sorted(p.name for p in (tmp_path / "profiles").glob("*"))
    with patch("corecycler.gui.profiles_panel.QInputDialog.getText") as ask, patch(Q) as q:
        panel._rename()
        panel._delete()
        panel._save()
    ask.assert_not_called()
    q.assert_not_called()
    assert sorted(p.name for p in (tmp_path / "profiles").glob("*")) == before


def test_duplicate_makes_unique_editable_copies(panel, tmp_path):
    _select(panel, builtin.STOCK_ID)
    panel._duplicate()
    _select(panel, builtin.STOCK_ID)
    panel._duplicate()
    names = {e.name for e in store.list_entries(tmp_path / "profiles")}
    assert {"Stock copy", "Stock copy (2)"} <= names
    copy = store.find("Stock copy", tmp_path / "profiles").profile
    assert copy.cpu_result == STOCK_CPU and copy.os_power_mode == "balanced" and copy.fmax_mhz == 5100
    _select(panel, "Stock copy")
    assert panel._fields.isEnabled() and panel._save_btn.isEnabled()


def test_apply_and_try_now_use_stock_values(panel):
    _select(panel, builtin.STOCK_ID)
    for action in (panel._apply, panel._try_now):
        with patch(Q, return_value=YES) as q:
            action()
        assert "Apply Stock?" in q.call_args.args[2] and "UNPROVEN" not in q.call_args.args[2]
    panel._igpu.set_max.assert_called_with(2900)


def test_try_now_writes_no_profile_file(panel, tmp_path):
    _select(panel, builtin.STOCK_ID)
    before = sorted(p.name for p in (tmp_path / "profiles").glob("*"))
    with patch(Q, return_value=YES):
        panel._try_now()
    assert sorted(p.name for p in (tmp_path / "profiles").glob("*")) == before


def test_autoswitch_id_round_trip(panel, tmp_path):
    store.create(tmp_path / "profiles", wl.WorkloadProfile(name="Stock", fmax_mhz=3000))
    panel.reload()
    panel._rules.setRowCount(0)
    panel._add_rule_row("game", builtin.STOCK_ID)
    panel._add_rule_row("other", "Stock")
    panel._save_rules()
    saved = json.loads((tmp_path / "profiles" / "autoswitch.json").read_text())
    assert [r["profile"] for r in saved["rules"]] == [builtin.STOCK_ID, "Stock"]
    panel.reload()
    assert panel._rules.rowCount() == 2
    combos = [panel._rules.cellWidget(i, 1) for i in range(2)]
    assert [c.currentData() for c in combos] == [builtin.STOCK_ID, "Stock"]
    assert combos[0].currentText() == "Stock (built-in)" and combos[1].currentText() == "Stock"
    sw = panel._make_switcher()
    assert sw.desired(["game"]) == builtin.STOCK_ID


def test_old_autoswitch_file_still_reads(panel, tmp_path):
    (tmp_path / "profiles" / "autoswitch.json").write_text(
        json.dumps({"enabled": False, "rules": [{"pattern": "x", "profile": "Quiet"}], "default": "Quiet"})
    )
    panel.reload()
    assert panel._rules.cellWidget(0, 1).currentData() == "Quiet" and panel._default.currentData() == "Quiet"


def test_selected_path_for_boot_is_beside_the_folder(panel, tmp_path):
    _select(panel, builtin.STOCK_ID)
    path = panel.selected_path()
    assert path == builtin.builtin_path(tmp_path / "profiles")
    assert path.parent != tmp_path / "profiles" and path.exists()
    assert store.load(path).os_power_mode == "balanced"
    assert not list((tmp_path / "profiles").glob("Stock*"))
