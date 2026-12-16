"""The built-in, read-only Stock profile: list, plan, never on disk, copies, auto-switch id."""

from __future__ import annotations

import copy
import json
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from corecycler.gui.profiles_panel import ProfilesPanel
from corecycler.power import core_limits, fmax_floor, stock_values, zenwatt_profile
from corecycler.profiles import builtin, store
from corecycler.profiles import workload as wl
from corecycler.profiles.results import STOCK_CPU, STOCK_GPU, list_results

Q = "corecycler.gui.profiles_panel.QMessageBox.question"
YES = QMessageBox.StandardButton.Yes
NO = QMessageBox.StandardButton.No
FUSED = {
    "tdp_w": 120,
    "slow_w": 140,
    "fast_w": 160,
    "ppt_w": 160,
    "apu_slow_w": 80,
    "vdd_tdc_a": 200,
    "soc_tdc_a": 30,
    "tjmax_c": 100,
    "edc_a": 300,
}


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
    monkeypatch.setattr(fmax_floor, "hardware_max_mhz", lambda base=None: 5100)
    monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: 4150)
    p = _mk(tmp_path)
    p.refresh_stock(fused=FUSED)
    return p


@pytest.fixture
def unfed(tmp_path, monkeypatch):
    monkeypatch.setattr(fmax_floor, "hardware_max_mhz", lambda base=None: 5100)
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
    assert _names(panel)[0] == builtin.STOCK_KEY
    assert _texts(panel)[0] == "[Proven] Stock"
    assert not any(p.stem.startswith("Stock") for p in (tmp_path / "profiles").glob("*"))
    assert panel._current_name() != builtin.STOCK_KEY  # a user profile is still the default selection


def test_user_profile_named_stock_coexists(tmp_path, monkeypatch):
    monkeypatch.setattr(fmax_floor, "hardware_max_mhz", lambda base=None: None)
    p = _mk(tmp_path)
    store.create(tmp_path / "profiles", wl.WorkloadProfile(name="Stock", fmax_mhz=3000))
    p.reload()
    assert _texts(p)[0] == "[Proven] Stock (built-in)"
    assert "Stock" in _names(p) and builtin.STOCK_KEY in _names(p)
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


def test_stock_resets_every_field_with_a_known_stock_value():
    prof = builtin.stock_profile(FUSED)
    assert (prof.ppt_w, prof.tdc_a, prof.edc_a, prof.tctl_c) == (160, 200, 300, 100)
    assert (prof.apu_slow_w, prof.tdc_soc_a, prof.scalar) == (80, 30, 1)
    assert builtin.refusal(prof, FUSED) is None
    # No stock value exists for these: they stay Not set, and the note names them.
    for attr in ("stapm_time_s", "slow_time_s", "edc_soc_a", "apu_skin_c", "dgpu_skin_c", "mode"):
        assert getattr(prof, attr) is None
    assert "SoC EDC" in builtin.unknown_note(prof, FUSED)
    labels = [s.label for s in _plan(prof, list_results(rows=[])).steps]
    assert any("Set PBO" in t and "ppt 160" in t and "scalar 1" in t for t in labels)
    assert any("Set APU" in t and "apu_slow 80" in t for t in labels)


def test_unknown_fused_refuses_apply_try_and_says_why(unfed):
    assert builtin.stock_profile(None).stapm_w is None
    _select(unfed, builtin.STOCK_KEY)
    assert "Factory values not read yet" in unfed._status.text()
    with patch(Q) as q:
        for action in (unfed._apply, unfed._try_now):
            action()
            assert "Factory values not read yet" in unfed._status.text()
    q.assert_not_called()
    unfed._zen.run_write.assert_not_called()


def test_a_missing_core_field_after_the_read_refuses(unfed):
    partial = {k: v for k, v in FUSED.items() if k != "tdp_w"}
    unfed.refresh_stock(fused=partial)
    _select(unfed, builtin.STOCK_KEY)
    with patch(Q) as q:
        unfed._apply()
    q.assert_not_called()
    assert "STAPM" in unfed._status.text() and "can't apply Stock" in unfed._status.text()


def test_unreadable_hardware_max_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(fmax_floor, "hardware_max_mhz", lambda base=None: None)
    p = _mk(tmp_path)
    p.refresh_stock(fused=FUSED)
    _select(p, builtin.STOCK_KEY)
    with patch(Q) as q:
        p._apply()
    q.assert_not_called()
    assert "hardware maximum clock" in p._status.text()


def test_fmax_uses_the_same_hardware_max_as_the_clock_limit(panel):
    prof = builtin.stock_profile(FUSED)
    assert prof.fmax_mhz == fmax_floor.hardware_max_mhz() and prof.clock_limit_mhz is None


def test_auto_switch_skips_stock_until_ready_then_applies(unfed):
    unfed._rules.setRowCount(0)
    unfed._add_rule_row("game", builtin.STOCK_ID)
    unfed._save_rules()
    sw = unfed._make_switcher()
    sw._lister = lambda: ["game"]
    sw._need = 1
    assert sw.poll() is None and sw.current is None
    unfed._zen.run_write.assert_not_called()
    assert sw.poll() is None  # still waiting, and retried each poll
    unfed.refresh_stock(fused=FUSED)
    applied = []
    ok = wl.ApplyReport(True, "ok") if hasattr(wl, "ApplyReport") else None
    with patch("corecycler.gui.profiles_panel.wl.apply", lambda prof, *a, **k: applied.append(prof.name) or ok):
        assert sw.poll() == builtin.STOCK_ID
    assert applied == ["Stock"]


def test_user_file_named_at_stock_is_not_hijacked(panel, tmp_path):
    d = tmp_path / "profiles"
    toml = d / "@stock.toml"
    d.mkdir(exist_ok=True)
    toml.write_text(store.to_files(wl.WorkloadProfile(name="@stock", fmax_mhz=3000), None, None, [], None)[0])
    zenwatt_profile.sidecar_path(toml).write_text(
        store.to_files(wl.WorkloadProfile(name="@stock", fmax_mhz=3000), None, None, [], None)[1]
    )
    panel.reload()
    assert builtin.STOCK_KEY in _names(panel) and "@stock" in _names(panel)
    _select(panel, "@stock")
    assert not panel._is_stock() and panel._fields.isEnabled() and panel._rename_btn.isEnabled()
    assert panel._entry().path == toml and panel._entry().profile.fmax_mhz == 3000
    _select(panel, builtin.STOCK_KEY)
    assert panel._is_stock() and panel._entry().path != toml
    assert "named @stock" in panel._status.text() or panel._at_note_shown
    # A rule value "@stock" still means the built-in; the file is not offered in rule choices.
    assert [v for v, _t in panel._choices()].count("@stock") == 1
    assert panel._make_switcher()  # builds
    # Renaming the file never rewrites rules that mean the built-in.
    panel._add_rule_row("game", builtin.STOCK_ID)
    panel._save_rules()
    assert store.rename_references(d, "@stock", "other") is None
    assert [r["profile"] for r in store.load_autoswitch(d)["rules"]][-1] == "@stock"


def test_stock_files_are_written_only_on_confirm_and_once(panel, tmp_path):
    path = builtin.builtin_path(tmp_path / "profiles")
    _select(panel, builtin.STOCK_KEY)
    assert panel.selected_path() == path and not path.exists()
    with patch("corecycler.gui.profiles_panel.QFileDialog.getSaveFileName", return_value=("", "")):
        panel._export()
    assert not path.exists()  # export cancelled: nothing written
    calls = []
    real = builtin.materialize
    with patch("corecycler.gui.profiles_panel.builtin.materialize", lambda *a, **k: calls.append(1) or real(*a, **k)):
        dest = tmp_path / "out.zenwatt-profile.zip"
        with patch("corecycler.gui.profiles_panel.QFileDialog.getSaveFileName", return_value=(str(dest), "")):
            panel._export()
    assert calls == [1] and path.exists() and dest.exists()


def test_stock_at_boot_shows_out_of_date_when_values_change(panel, tmp_path):
    path = panel.stock_files()
    panel._boot_source = lambda: str(path)
    panel._fill_profiles()
    assert panel._list.item(0).text() == "[Proven] Stock (at boot)"
    panel.refresh_stock(fused={**FUSED, "tdp_w": 110})
    panel._fill_profiles()
    assert "at boot, out of date: press Use at boot again" in panel._list.item(0).text()


def test_rename_references_leaves_the_stock_rule_alone(tmp_path):
    d = tmp_path / "p"
    store.save_autoswitch({"enabled": False, "rules": [{"pattern": "x", "profile": "@stock"}], "default": None}, d)
    assert store.rename_references(d, "@stock", "y") is None
    assert store.load_autoswitch(d)["rules"][0]["profile"] == "@stock"


def test_fused_values_reach_the_editor(panel):
    _select(panel, builtin.STOCK_KEY)
    panel.refresh_stock(fused=FUSED)
    assert panel._stapm.opt() == 120 and panel._fast.opt() == 160 and panel._fmax.opt() == 5100


def test_read_only_editor_and_disabled_buttons(panel):
    _select(panel, builtin.STOCK_KEY)
    assert not panel._fields.isEnabled()
    for b in (panel._save_btn, panel._rename_btn, panel._delete_btn):
        assert not b.isEnabled() and "read-only" in b.toolTip()
    assert panel._dup_btn.isEnabled() and panel._try_btn.isEnabled() and panel._apply_btn.isEnabled()
    _select(panel, "Quiet")
    assert panel._fields.isEnabled() and panel._save_btn.isEnabled() and panel._delete_btn.isEnabled()
    assert "read-only" not in panel._save_btn.toolTip()


def test_rename_delete_save_do_nothing_for_stock(panel, tmp_path):
    _select(panel, builtin.STOCK_KEY)
    before = sorted(p.name for p in (tmp_path / "profiles").glob("*"))
    with patch("corecycler.gui.profiles_panel.QInputDialog.getText") as ask, patch(Q) as q:
        panel._rename()
        panel._delete()
        panel._save()
    ask.assert_not_called()
    q.assert_not_called()
    assert sorted(p.name for p in (tmp_path / "profiles").glob("*")) == before


def test_duplicate_makes_unique_editable_copies(panel, tmp_path):
    _select(panel, builtin.STOCK_KEY)
    panel._duplicate()
    _select(panel, builtin.STOCK_KEY)
    panel._duplicate()
    names = {e.name for e in store.list_entries(tmp_path / "profiles")}
    assert {"Stock copy", "Stock copy (2)"} <= names
    copy = store.find("Stock copy", tmp_path / "profiles").profile
    assert copy.cpu_result == STOCK_CPU and copy.os_power_mode == "balanced" and copy.fmax_mhz == 5100
    _select(panel, "Stock copy")
    assert panel._fields.isEnabled() and panel._save_btn.isEnabled()


def test_apply_and_try_now_use_stock_values(panel):
    _select(panel, builtin.STOCK_KEY)
    for action in (panel._apply, panel._try_now):
        with patch(Q, return_value=YES) as q:
            action()
        assert "Apply Stock?" in q.call_args.args[2] and "UNPROVEN" not in q.call_args.args[2]
    panel._igpu.set_max.assert_called_with(2900)


def test_try_now_writes_no_profile_file(panel, tmp_path):
    _select(panel, builtin.STOCK_KEY)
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
    _select(panel, builtin.STOCK_KEY)
    assert panel.selected_path() == builtin.builtin_path(tmp_path / "profiles")
    path = panel.stock_files()
    assert path == builtin.builtin_path(tmp_path / "profiles")
    assert path.parent != tmp_path / "profiles" and path.exists()
    assert store.load(path).os_power_mode == "balanced"
    assert not list((tmp_path / "profiles").glob("Stock*"))


NULL_EDC = {**FUSED, "edc_a": None}


def test_a_null_edc_does_not_block_stock(unfed):
    unfed.refresh_stock(fused=NULL_EDC)
    prof = unfed.stock_snapshot()
    assert prof.edc_a is None and builtin.refusal(prof, NULL_EDC) is None
    _select(unfed, builtin.STOCK_KEY)
    with patch(Q, return_value=NO) as q:
        unfed._apply()
    text = q.call_args.args[2]
    assert "left as they were:" in text and "EDC" in text and "STAPM time" in text and "APU mode" in text
    with patch(Q, return_value=NO) as q:
        unfed._try_now()
    assert "left as they were:" in q.call_args.args[2]


def test_status_after_apply_names_the_leftovers(unfed):
    unfed.refresh_stock(fused=NULL_EDC)
    prof = unfed.stock_snapshot()
    unfed._after_apply(prof, wl.ApplyReport(True, "Applied Stock"))
    assert unfed._status.text().startswith("Applied Stock; left as they were: EDC")
    other = wl.WorkloadProfile(name="Mine")
    unfed._after_apply(other, wl.ApplyReport(True, "Applied Mine"))
    assert unfed._status.text() == "Applied Mine"


def test_list_label_follows_the_values_when_they_arrive(unfed):
    path = unfed.stock_files()
    unfed._boot_source = lambda: str(path)
    unfed.refresh_stock(fused=FUSED)
    unfed._fill_profiles()
    unfed.refresh_stock(fused={**FUSED, "tdp_w": 110})  # no refill: the item itself is updated
    assert "out of date" in unfed._list.item(0).text()


def test_not_ready_is_said_once_per_wanted_profile(unfed, caplog):
    unfed._rules.setRowCount(0)
    unfed._add_rule_row("game", builtin.STOCK_ID)
    unfed._save_rules()
    sw = unfed._make_switcher()
    sw._lister = lambda: ["game"]
    sw._need = 1
    says = []
    unfed._say = says.append
    with caplog.at_level("WARNING"):
        for _ in range(4):
            sw.poll()
    assert len([r for r in caplog.records if "not ready" in r.message]) == 1
    assert len(says) == 1 and "Factory values not read yet" in says[0]
    unfed.refresh_stock(fused=FUSED)
    with patch("corecycler.gui.profiles_panel.wl.apply", lambda *a, **k: wl.ApplyReport(True, "ok")):
        assert sw.poll() == builtin.STOCK_ID
    assert unfed._ready_said is None


def test_only_stock_plans_carry_the_extreme_flag(tmp_path):
    results = list_results(base=tmp_path, rows=[])
    stock = builtin.stock_profile(FUSED)
    user = copy.deepcopy(stock)
    user.factory = False
    limit_steps = lambda plan: [s for s in plan.steps if s.argv and s.fmax is None and s.argv[0] in ("apu", "pbo")]  # noqa: E731
    sp, up = _plan(stock, results), _plan(user, results)
    assert limit_steps(sp) and all(s.extreme for s in limit_steps(sp))
    assert limit_steps(up) and not any(s.extreme for s in limit_steps(up))
    assert not any(s.extreme for s in sp.steps if s not in limit_steps(sp))


def _run_apply(prof, results, refuse_text=None):
    """apply() against a fake zensmu; returns (report, [(args, allow_extreme, preview)])."""
    calls = []
    zen = MagicMock()

    def run_write(args, allow_extreme=False, preview=False, **_kw):
        calls.append((list(args), allow_extreme, preview))
        if refuse_text and not allow_extreme and "--ppt" in args:
            return False, refuse_text
        return True, "ok"

    zen.run_write.side_effect = run_write
    ig = MagicMock()
    ig.set_max.return_value = (True, "ok")
    cur = wl.CurrentState(fmax_mhz=4800.0, igpu_max_mhz=2000, limits=(100, 100, 100))
    with (
        patch.object(wl.fmax_floor, "apply_fmax", return_value=MagicMock(ok=True, message="ok")),
        patch.object(wl.os_power_mode, "set_mode", return_value=(True, "ok")),
    ):
        rep = wl.apply(prof, zen, ig, results, is_tuning=lambda: False, current=cur, card_max_mhz=2900)
    return rep, calls


def _ppt_ext(calls):
    """allow_extreme of every call of the PBO step that sets the factory PPT."""
    return [ext for a, ext, _p in calls if "--ppt" in a]


def test_stock_applies_without_extreme_when_the_guard_does_not_refuse(tmp_path):
    results = list_results(base=tmp_path, rows=[])
    rep, calls = _run_apply(builtin.stock_profile(FUSED), results)
    assert rep.ok and _ppt_ext(calls) == [False, False]  # preview and write; no zenwatt-extreme, no password


def test_only_the_refused_step_escalates(tmp_path):
    results = list_results(base=tmp_path, rows=[])
    rep, calls = _run_apply(builtin.stock_profile(FUSED), results, "value exceeds the soft limit; use --allow-extreme")
    assert rep.ok
    assert _ppt_ext(calls) == [False, True, True]  # preview refused, retried with the flag, then written
    # the other steps (e.g. the Fmax step and the APU limits) keep their own rule
    assert not any(ext for a, ext, _p in calls if "--ppt" not in a and a[0] == "co")


def test_another_preview_failure_stays_a_failure(tmp_path):
    results = list_results(base=tmp_path, rows=[])
    rep, calls = _run_apply(builtin.stock_profile(FUSED), results, "zensmu: device busy")
    assert not rep.ok and "device busy" in rep.message
    assert _ppt_ext(calls) == [False]  # one preview, no retry with the flag


def test_a_user_profile_never_escalates_by_itself(tmp_path):
    results = list_results(base=tmp_path, rows=[])
    user = copy.deepcopy(builtin.stock_profile(FUSED))
    user.factory = False
    rep, calls = _run_apply(user, results, "exceeds the soft limit; use --allow-extreme")
    assert not rep.ok and _ppt_ext(calls) == [False]


def test_stock_copy_is_an_ordinary_profile(panel, tmp_path):
    _select(panel, builtin.STOCK_KEY)
    panel._duplicate()
    assert store.find("Stock copy", tmp_path / "profiles").profile.factory is False


def test_boot_writes_the_same_stock_that_was_checked(panel, tmp_path):
    snap = panel.stock_snapshot()
    panel.refresh_stock(fused={**FUSED, "tdp_w": 99})  # values change after the dialog was built
    path = panel.stock_files(None, snap)
    assert store.load(path).stapm_w == 120
    assert panel.stock_snapshot().stapm_w == 99
