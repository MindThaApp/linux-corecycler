"""Workload profiles: store, proof, plan ordering, apply, rollback."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from corecycler.profiles import results as res
from corecycler.profiles import workload as wl

CPU = res.TuningResult("cpu-snap-1", "cpu", "T", offsets={"0": -20, "1": -10}, proven_fmax_mhz=4500.0)
GPU = res.TuningResult("gpu-1", "gpu", "G", offsets={"igpu": -8}, proven_igpu_mhz=2400)
RESULTS = [res.stock_result("cpu"), CPU, res.stock_result("gpu"), GPU]


def _p(**kw):
    base = {"name": "p", "cpu_result": CPU.id, "gpu_result": GPU.id, "fmax_mhz": 4400, "igpu_max_mhz": 2400}
    return wl.WorkloadProfile(**{**base, **kw})


# --- store -------------------------------------------------------------------


def test_presets_seeded_once(tmp_path):
    names = [p.name for p in wl.list_profiles(tmp_path)]
    assert names[:2] == ["Game GPU-heavy", "Game CPU-heavy"] and len(names) == 6
    assert wl.delete_profile("Quiet", tmp_path)
    assert "Quiet" not in [p.name for p in wl.list_profiles(tmp_path)]  # not re-seeded
    quiet = wl.get_profile("Game GPU-heavy", tmp_path)
    assert quiet.flat_power and quiet.igpu_max_mhz == 2900 and quiet.fmax_mhz == 4200


def test_unique_names_and_replace_only_one(tmp_path):
    wl.add_profile(_p(name="mine"), tmp_path)
    with pytest.raises(ValueError):
        wl.add_profile(_p(name="mine", fmax_mhz=1000), tmp_path)
    assert wl.get_profile("mine", tmp_path).fmax_mhz == 4400
    wl.update_profile("mine", _p(name="mine", fmax_mhz=4300), tmp_path)
    assert wl.get_profile("mine", tmp_path).fmax_mhz == 4300
    assert len(wl.list_profiles(tmp_path)) == 7
    with pytest.raises(ValueError):
        wl.update_profile("mine", _p(name="Quiet"), tmp_path)
    copy = wl.duplicate_profile("mine", tmp_path)
    assert copy.name == "mine (2)"
    assert not list(tmp_path.glob("*.tmp"))


def test_rename_updates_autoswitch_references(tmp_path):
    wl.update_profile("Quiet", _p(name="Calm"), tmp_path)
    assert wl.load_store(tmp_path)["autoswitch"]["default"] == "Calm"


def test_corrupt_file_not_overwritten(tmp_path):
    (tmp_path / "workloads.json").write_text("{broken")
    assert wl.list_profiles(tmp_path) == []
    with pytest.raises(OSError):
        wl.add_profile(_p(), tmp_path)
    assert (tmp_path / "workloads.json").read_text() == "{broken"


def test_autoswitch_defaults_disabled(tmp_path):
    auto = wl.load_store(tmp_path)["autoswitch"]
    assert auto["enabled"] is False and auto["default"] == "Quiet"
    assert auto["rules"][0] == {"pattern": "Cities2.exe", "profile": "Game CPU-heavy"}


# --- proof ---------------------------------------------------------------------


def test_check_rules():
    assert wl.check(_p(), RESULTS).proven
    assert wl.check(_p(fmax_mhz=4500), RESULTS).proven
    st = wl.check(_p(fmax_mhz=4600), RESULTS)
    assert not st.proven and "4600" in st.reasons[0]
    assert not wl.check(_p(igpu_max_mhz=2500), RESULTS).proven
    stock = _p(cpu_result=res.STOCK_CPU, gpu_result=res.STOCK_GPU, fmax_mhz=9000, igpu_max_mhz=None)
    assert wl.check(stock, RESULTS).proven


def test_auto_igpu_counts_as_card_max():
    auto = _p(igpu_max_mhz=None)
    assert not wl.check(auto, RESULTS, card_max_mhz=2900).proven
    assert wl.check(auto, RESULTS, card_max_mhz=2400).proven
    assert not wl.check(auto, RESULTS, card_max_mhz=None).proven


def test_missing_result_unproven():
    assert not wl.check(_p(cpu_result="cpu-snap-9"), RESULTS).proven


# --- plan ------------------------------------------------------------------------


def _kinds(plan):
    out = []
    for s in plan.steps:
        if s.argv is None:
            out.append("igpu")
        elif s.argv[:2] == ("pbo", "set"):
            out.append("fmax")
        elif s.argv[:2] == ("co", "set") and "--core" in s.argv:
            out.append("cpuco")
        elif s.argv[:2] == ("co", "set"):
            out.append("gpuco")
        elif s.argv[:2] == ("apu", "set"):
            out.append("limits")
        else:
            out.append(" ".join(s.argv))
    return out


def test_plan_lowering_clocks_then_co_last():
    cur = wl.CurrentState(4800, 2900, (120, 120, 120))
    plan = wl.plan_apply(_p(stapm_w=45, slow_w=45, fast_w=55), RESULTS, cur)
    assert _kinds(plan) == ["limits", "fmax", "cpuco", "igpu", "gpuco"]
    assert plan.steps[0].argv[:2] == ("apu", "set")


def test_plan_raising_co_first_limits_last():
    cur = wl.CurrentState(3500, 1500, (45, 45, 55))
    plan = wl.plan_apply(_p(stapm_w=120, slow_w=120, fast_w=120), RESULTS, cur)
    assert _kinds(plan) == ["cpuco", "fmax", "gpuco", "igpu", "limits"]


def test_plan_mixed_domains_ordered_independently():
    cur = wl.CurrentState(4800, 1500, (120, 120, 120))
    plan = wl.plan_apply(_p(stapm_w=120, flat_power=True), RESULTS, cur)
    k = _kinds(plan)
    assert k.index("fmax") < k.index("cpuco") and k.index("gpuco") < k.index("igpu")


def test_unknown_current_treated_as_raising():
    k = _kinds(wl.plan_apply(_p(), RESULTS))
    assert k.index("cpuco") < k.index("fmax") and k[-1] == "limits"


def test_stock_resets_and_auto_igpu():
    stock = _p(cpu_result=res.STOCK_CPU, gpu_result=res.STOCK_GPU, igpu_max_mhz=None)
    plan = wl.plan_apply(stock, RESULTS, wl.CurrentState(4400, 2900, (45, 45, 55)), card_max_mhz=2900)
    assert ("co", "reset") in [s.argv for s in plan.steps]
    assert any(s.igpu == ("reset",) for s in plan.steps)


def test_flat_power_uses_stapm_for_all():
    plan = wl.plan_apply(_p(stapm_w=100, slow_w=30, fast_w=30, flat_power=True), RESULTS)
    argv = next(s.argv for s in plan.steps if s.argv and s.argv[:2] == ("apu", "set"))
    assert argv.count("100") == 3


def test_unproven_refused_unless_allowed():
    prof = _p(fmax_mhz=4700)
    plan = wl.plan_apply(prof, RESULTS)
    assert plan.refused and not plan.steps
    assert not wl.plan_apply(prof, RESULTS, allow_unproven=True).refused


def test_bad_limits_refused():
    assert wl.plan_apply(_p(stapm_w=500, flat_power=True), RESULTS).refused


# --- apply -------------------------------------------------------------------------


def _hw(fail_on=None):
    zen = MagicMock()
    calls = []

    def run_write(args, allow_extreme=False, preview=False):
        calls.append((tuple(args), preview))
        if fail_on and tuple(args)[:2] == fail_on and not preview:
            return False, "boom"
        return True, "ok"

    zen.run_write.side_effect = run_write
    igpu = MagicMock()
    igpu.set_max.return_value = (True, "ok")
    igpu.reset.return_value = (True, "ok")
    return zen, igpu, calls


def test_apply_previews_then_writes():
    zen, igpu, calls = _hw()
    rep = wl.apply(_p(), zen, igpu, RESULTS, is_tuning=lambda: False)
    assert rep.ok and len(rep.done) == 5
    flags = [pv for _, pv in calls]
    assert flags[:4] == [True] * 4 and flags[4:] == [False] * 4
    igpu.set_max.assert_called_once_with(2400)


def test_apply_rolls_back_on_failure():
    zen, igpu, calls = _hw(fail_on=("pbo", "set"))
    rep = wl.apply(_p(), zen, igpu, RESULTS, is_tuning=lambda: False, current=wl.CurrentState(4800, 2900, (45, 45, 55)))
    assert not rep.ok and rep.rolled_back
    assert (("rollback",), False) in calls
    igpu.reset.assert_called()


def test_apply_preview_failure_changes_nothing():
    zen, igpu, _ = _hw()
    zen.run_write.side_effect = lambda *a, **k: (False, "bad")
    rep = wl.apply(_p(), zen, igpu, RESULTS, is_tuning=lambda: False)
    assert not rep.ok and "nothing was changed" in rep.message
    igpu.set_max.assert_not_called()


def test_apply_refused_while_tuning_and_unproven():
    zen, igpu, calls = _hw()
    assert not wl.apply(_p(), zen, igpu, RESULTS, is_tuning=lambda: True).ok
    assert not wl.apply(_p(fmax_mhz=4700), zen, igpu, RESULTS, is_tuning=lambda: False).ok
    assert calls == []


def test_default_is_tuning_reads_lock(tmp_path, monkeypatch):
    import os

    import corecycler.service as svc

    monkeypatch.setattr(svc, "state_dir", lambda: tmp_path)
    assert not wl.default_is_tuning()
    (tmp_path / svc.LOCK_NAME).write_text(f"{os.getpid()}\nhost\napp\n")
    assert wl.default_is_tuning()
    (tmp_path / svc.LOCK_NAME).write_text("99999999\n")
    assert not wl.default_is_tuning()


def test_power_step_lifts_zensmu_100w_guard_only_for_power():
    # The app bounds watts itself (15-200 W) and the firmware clamps to the
    # board; zensmu's generic 100 W guard would refuse a stock 132 W STAPM.
    zen = MagicMock()
    seen = []

    def run_write(args, allow_extreme=False, preview=False):
        seen.append((args[0], allow_extreme))
        return True, "ok"

    zen.run_write.side_effect = run_write
    igpu = MagicMock()
    igpu.set_max.return_value = (True, "ok")
    igpu.reset.return_value = (True, "ok")
    wl.apply(_p(), zen, igpu, RESULTS, is_tuning=lambda: False)
    assert ("apu", True) in seen
    assert all(extreme is False for group, extreme in seen if group != "apu")
