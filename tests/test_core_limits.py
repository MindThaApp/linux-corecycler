"""Per-core clock limits: topology, record, profile files, apply, boot, fill from results."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from corecycler.engine import freq_cap
from corecycler.engine.freq_cap import FreqCapper
from corecycler.power import boot_profile, core_limits, zenwatt_profile
from corecycler.power.boot_profile import BootProfileStatus
from corecycler.power.zenwatt_profile import Extras
from corecycler.profiles import store
from corecycler.profiles import workload as wl
from corecycler.profiles.results import STOCK_CPU, STOCK_GPU, TuningResult, stock_result

STOCKS = [stock_result("cpu"), stock_result("gpu")]
MAX = 5_187_500
MIN = 625_000


def make_sysfs(tmp_path, cores=4, smt=True, current=MAX):
    """cpuN and cpuN+cores are SMT siblings (the AMD layout)."""
    base = tmp_path / "cpu"
    for c in range(cores):
        sib = [c, c + cores] if smt else [c]
        for cpu in sib:
            d = base / f"cpu{cpu}"
            (d / "cpufreq").mkdir(parents=True)
            (d / "topology").mkdir()
            (d / "topology" / "thread_siblings_list").write_text(",".join(map(str, sib)) + "\n")
            for name, v in (("cpuinfo_max_freq", MAX), ("cpuinfo_min_freq", MIN), ("scaling_max_freq", current)):
                (d / "cpufreq" / name).write_text(f"{v}\n")
    return base


def khz(base, cpu):
    return int((base / f"cpu{cpu}" / "cpufreq" / "scaling_max_freq").read_text())


@pytest.fixture
def sysfs(tmp_path):
    return make_sysfs(tmp_path)


@pytest.fixture
def capper(tmp_path, sysfs):
    return FreqCapper(sysfs, tmp_path / "state" / "caps.json")


# --- topology and "now" ------------------------------------------------------------


def test_sixteen_cores_map_to_their_two_threads(tmp_path):
    base = make_sysfs(tmp_path, cores=16)
    threads = core_limits.core_threads(base)
    assert len(threads) == 16
    assert threads[0] == (0, 16) and threads[15] == (15, 31)


def test_siblings_are_read_from_sysfs_not_assumed(tmp_path):
    base = make_sysfs(tmp_path, cores=2)
    for cpu, text in ((0, "0,3"), (3, "0,3"), (1, "1-2"), (2, "1-2")):
        (base / f"cpu{cpu}" / "topology" / "thread_siblings_list").write_text(text + "\n")
    assert core_limits.core_threads(base) == {0: (0, 3), 1: (1, 2)}


def test_no_topology_gives_no_cores(tmp_path):
    assert core_limits.core_threads(tmp_path / "nowhere") == {}
    assert core_limits.now_mhz(tmp_path / "nowhere") == {}


def test_now_is_the_lowest_thread_limit_in_mhz(sysfs):
    (sysfs / "cpu5" / "cpufreq" / "scaling_max_freq").write_text("4000000\n")
    now = core_limits.now_mhz(sysfs)
    assert now[0] == 5187 and now[1] == 4000


def test_validate_and_clean():
    assert core_limits.validate(None) == {}
    assert core_limits.validate({"1": 4000}) == {1: 4000}
    for bad in ([1], {"x": 4000}, {"1": 4000.5}, {"1": True}, {"1": 50}, {"1": 99999}):
        with pytest.raises(ValueError):
            core_limits.validate(bad)
    assert core_limits.clean({"1": 4000, "x": 1, "2": 3}) == {1: 4000}


def test_cpu_khz_hits_both_threads_and_refuses_unknown_cores(sysfs):
    assert core_limits.cpu_khz({1: 4800}, sysfs) == {1: 4_800_000, 5: 4_800_000}
    with pytest.raises(ValueError, match="core 9"):
        core_limits.cpu_khz({9: 4800}, sysfs)


# --- the record and the write ------------------------------------------------------


def test_limits_write_both_threads_and_nothing_else(capper, sysfs):
    ok, _ = core_limits.apply({1: 4_000, 2: 3_500}, capper)
    assert ok
    assert [khz(sysfs, c) for c in (1, 5, 2, 6)] == [4_000_000, 4_000_000, 3_500_000, 3_500_000]
    assert [khz(sysfs, c) for c in (0, 4, 3, 7)] == [MAX] * 4


def test_the_lower_of_all_core_limit_and_core_limit_wins(capper, sysfs):
    assert capper.set_ceiling(4_200_000) is None
    core_limits.apply({0: 4_800, 1: 3_800}, capper)
    assert khz(sysfs, 0) == 4_200_000  # the all-core limit is lower
    assert khz(sysfs, 1) == 3_800_000  # the core limit is lower
    assert khz(sysfs, 2) == 4_200_000
    assert capper.clear_ceiling()
    assert khz(sysfs, 0) == 4_800_000 and khz(sysfs, 2) == MAX and khz(sysfs, 1) == 3_800_000  # core limits stay


def test_a_new_set_replaces_the_old_one_and_empty_lifts_all(capper, sysfs):
    core_limits.apply({1: 4_000}, capper)
    core_limits.apply({2: 4_100}, capper)
    assert khz(sysfs, 1) == MAX and khz(sysfs, 2) == 4_100_000
    ok, _ = core_limits.apply({}, capper)
    assert ok and khz(sysfs, 2) == MAX
    assert not (capper.state_file).exists()  # nothing recorded any more


def test_a_limit_survives_a_test_cap_restore_and_all_lifts_with_restore_all(capper, sysfs):
    core_limits.apply({1: 4_000}, capper)
    assert capper.apply((1,), 50) is None
    assert capper.restore()
    assert khz(sysfs, 1) == 4_000_000
    assert capper.restore_all()
    assert khz(sysfs, 1) == MAX and capper.core_limits() == {}


def test_an_unwritable_cpu_refuses_and_leaves_nothing(capper, sysfs):
    (sysfs / "cpu5" / "cpufreq" / "scaling_max_freq").chmod(0o444)
    try:
        ok, msg = core_limits.apply({1: 4_000}, capper)
    finally:
        (sysfs / "cpu5" / "cpufreq" / "scaling_max_freq").chmod(0o644)
    assert not ok and "not writable" in msg
    assert khz(sysfs, 1) == MAX and capper.core_limits() == {}


def test_a_limit_from_an_earlier_boot_is_lifted_at_start(capper, sysfs, monkeypatch):
    monkeypatch.setattr(freq_cap, "_boot_id", lambda: "old")
    core_limits.apply({1: 4_000}, capper)
    monkeypatch.setattr(freq_cap, "_boot_id", lambda: "new")
    assert "per-core" in freq_cap.restore_stale(capper)
    assert khz(sysfs, 1) == MAX and capper.core_limits() == {}


# --- profile files -----------------------------------------------------------------


def test_sidecar_round_trip_and_validation():
    ex = Extras(core_max_mhz={1: 4000, 5: 3900})
    back = zenwatt_profile.parse_sidecar(zenwatt_profile.sidecar_text(ex))
    assert back.core_max_mhz == {1: 4000, 5: 3900}
    assert "core_max_mhz" not in zenwatt_profile.sidecar_text(Extras())
    bad = json.dumps({"schema": 1, "core_max_mhz": {"1": "fast"}})
    with pytest.raises(ValueError, match="core_max_mhz"):
        zenwatt_profile.parse_sidecar(bad)


def test_save_and_load_only_the_changed_cores(tmp_path):
    path = store.create(tmp_path, wl.WorkloadProfile("p", fmax_mhz=4500))
    assert "core_max_mhz" not in json.loads(zenwatt_profile.sidecar_path(path).read_text())
    prof = store.load(path)
    assert prof.core_max_mhz is None
    prof.core_max_mhz = {1: 4000, 5: 3900}
    store.save(path, prof)
    again = store.load(path)
    assert again.core_max_mhz == {1: 4000, 5: 3900}
    assert json.loads(zenwatt_profile.sidecar_path(path).read_text())["core_max_mhz"] == {"1": 4000, "5": 3900}
    again.core_max_mhz = None
    store.save(path, again)
    assert "core_max_mhz" not in json.loads(zenwatt_profile.sidecar_path(path).read_text())


def test_a_save_that_leaves_the_limits_alone_keeps_the_files_byte_identical(tmp_path):
    path = store.create(tmp_path, wl.WorkloadProfile("p", fmax_mhz=4500, igpu_max_mhz=2000))
    side = zenwatt_profile.sidecar_path(path)
    prof = store.load(path)
    prof.core_max_mhz = {1: 4000}
    store.save(path, prof)
    before = (path.read_bytes(), side.read_bytes())
    store.save(path, store.load(path))
    assert (path.read_bytes(), side.read_bytes()) == before


def test_a_profile_without_the_key_is_untouched_by_an_unrelated_save(tmp_path):
    path = store.create(tmp_path, wl.WorkloadProfile("p", fmax_mhz=4500))
    side = zenwatt_profile.sidecar_path(path)
    before = side.read_bytes()
    prof = store.load(path)
    store.save(path, prof)
    assert side.read_bytes() == before


# --- apply -------------------------------------------------------------------------


def test_the_plan_has_one_per_core_step_and_none_without_limits():
    plan = wl.plan_apply(
        wl.WorkloadProfile("p", cpu_result=STOCK_CPU, gpu_result=STOCK_GPU, core_max_mhz={5: 3900, 1: 4000}),
        STOCKS,
        allow_unproven=True,
    )
    steps = [s for s in plan.steps if s.core_mhz is not None]
    assert len(steps) == 1 and steps[0].core_mhz == ((1, 4000), (5, 3900))
    plain = wl.plan_apply(wl.WorkloadProfile("p"), STOCKS, allow_unproven=True)
    assert not any(s.core_mhz is not None for s in plain.steps)
    bad = wl.plan_apply(
        wl.WorkloadProfile("p", cpu_result=STOCK_CPU, gpu_result=STOCK_GPU, core_max_mhz={1: 20}),
        STOCKS,
        allow_unproven=True,
    )
    assert bad.refused


def test_apply_sends_the_limits_to_the_capper(capper, sysfs):
    zen, igpu = MagicMock(), MagicMock()
    zen.run_write.return_value = (True, "ok")
    prof = wl.WorkloadProfile(
        "p",
        cpu_result=None,
        gpu_result=None,
        fmax_mhz=None,
        stapm_w=None,
        slow_w=None,
        fast_w=None,
        igpu_set=False,
        core_max_mhz={1: 4000},
    )
    rep = wl.apply(prof, zen, igpu, STOCKS, preview=False, allow_unproven=True, is_tuning=lambda: False, capper=capper)
    assert rep.ok and any("C1 4000 MHz" in d for d in rep.done)
    assert khz(sysfs, 1) == 4_000_000 and khz(sysfs, 5) == 4_000_000
    zen.run_write.assert_not_called()


def test_apply_helper_calls_are_the_capper_only():
    cap = MagicMock()
    cap.base = "/nonexistent"
    cap.set_core_limits.return_value = None
    with patch.object(core_limits, "cpu_khz", return_value={1: 4_000_000, 5: 4_000_000}) as m:
        assert core_limits.apply({1: 4000}, cap)[0]
    m.assert_called_once()
    cap.set_core_limits.assert_called_once_with({1: 4_000_000, 5: 4_000_000})


def test_apply_reports_a_failed_write(capper):
    zen, igpu = MagicMock(), MagicMock()
    prof = wl.WorkloadProfile(
        "p",
        cpu_result=None,
        gpu_result=None,
        fmax_mhz=None,
        stapm_w=None,
        slow_w=None,
        fast_w=None,
        igpu_set=False,
        core_max_mhz={9: 4000},
    )
    rep = wl.apply(prof, zen, igpu, STOCKS, preview=False, allow_unproven=True, is_tuning=lambda: False, capper=capper)
    assert not rep.ok and "core 9" in rep.message


# --- boot --------------------------------------------------------------------------


def test_boot_run_applies_the_per_core_limits_from_the_profile_sidecar(tmp_path, capper, sysfs):
    toml = tmp_path / "daily.toml"
    toml.write_text("")
    zenwatt_profile.sidecar_path(toml).write_text(zenwatt_profile.sidecar_text(Extras(core_max_mhz={1: 3800})))
    boot = BootProfileStatus("daily", str(toml), None, None)
    with patch.object(freq_cap, "recorded_earlier_boot", return_value=False):
        assert boot_profile.run(["apply"], capper, boot) == 0
    assert khz(sysfs, 1) == 3_800_000 and khz(sysfs, 5) == 3_800_000 and khz(sysfs, 0) == MAX


def test_boot_run_keeps_the_all_core_limit_and_adds_the_core_limit(tmp_path, capper, sysfs):
    toml = tmp_path / "daily.toml"
    toml.write_text("")
    zenwatt_profile.sidecar_path(toml).write_text(zenwatt_profile.sidecar_text(Extras(core_max_mhz={1: 3800})))
    boot = BootProfileStatus("daily", str(toml), 4500, None)
    with patch.object(freq_cap, "recorded_earlier_boot", return_value=False):
        assert boot_profile.run(["resume"], capper, boot) == 0
    assert khz(sysfs, 0) == 4_500_000 and khz(sysfs, 1) == 3_800_000


def test_boot_run_without_any_limit_does_nothing(tmp_path):
    capper = MagicMock()
    toml = tmp_path / "daily.toml"
    toml.write_text("")
    assert boot_profile.run(["apply"], capper, BootProfileStatus("daily", str(toml), None, None)) == 0
    capper.set_ceiling.assert_not_called()
    capper.set_core_limits.assert_not_called()


def test_use_at_boot_installs_the_units_for_core_limits_alone(tmp_path):
    runs = []

    def run(argv, **kw):
        runs.append(argv)
        return MagicMock(returncode=0, stdout="", stderr="")

    bp = boot_profile.BootProfile(tmp_path / "root", run)
    installs = []
    bp._install = lambda *a: installs.append(a)  # type: ignore[method-assign]
    ok, msg = bp.enable(
        "daily", "/p.toml", None, None, python="/py", pythonpath="/src", owner="alice", core_limits=True
    )
    assert ok and "Per-core" in msg
    assert [i[0] for i in installs] == ["boot-conf", "cpu-clock"]
    installs.clear()
    ok, _ = bp.enable("daily", "/p.toml", None, None, python="/py", pythonpath="/src", owner="alice")
    assert ok and [i[0] for i in installs] == ["boot-conf"]


def test_set_boot_passes_the_core_limits_flag(tmp_path):
    toml = tmp_path / "p.toml"
    toml.write_text("")
    zenwatt_profile.sidecar_path(toml).write_text(zenwatt_profile.sidecar_text(Extras(core_max_mhz={1: 3800})))
    bp = MagicMock()
    bp.enable.return_value = (True, "ok")
    igpu = MagicMock()
    igpu.status.return_value = MagicMock(enabled=False)
    spec = MagicMock(python="/py", pythonpath="/src", owner="alice")
    res = zenwatt_profile.set_boot(toml, lambda: (True, "ok"), igpu, bp, spec)
    assert not res.failed
    assert bp.enable.call_args.kwargs["core_limits"] is True


# --- fill from results -------------------------------------------------------------


def _result(offsets, fmax=4500.0, rid="r1", created="2026-01-01"):
    return TuningResult(rid, "cpu", "Tuned", offsets, proven_fmax_mhz=fmax, created=created)


NOW = {c: 5187 for c in range(16)}


def test_fill_lowers_the_cores_the_result_did_not_prove():
    good = {str(c): -20 for c in (0, 2, 3, 4, 6, 11, 12)}
    out, msg = core_limits.fill_from_results([_result(good)], "r1", NOW)
    assert sorted(out) == [1, 5, 7, 8, 9, 10, 13, 14, 15]
    assert set(out.values()) == {4500} and "9 core" in msg


def test_fill_never_raises_a_limit_and_prefers_the_chosen_result():
    now = dict(NOW)
    now[1] = 4000  # already lower than the proven clock
    a = _result({"0": -1}, 4500.0, "a", "2026-01-01")
    b = _result({"0": -1}, 4300.0, "b", "2026-02-01")
    out, _ = core_limits.fill_from_results([a, b], "a", now)
    assert 1 not in out and out[2] == 4500
    out, _ = core_limits.fill_from_results([a, b], None, now)  # the newest
    assert out[2] == 4300


@pytest.mark.parametrize(
    "results",
    [[], [TuningResult("s", "cpu", "Stock", stock=True)], [_result({})], [_result({"0": -1}, fmax=None)]],
)
def test_fill_with_no_result_data_changes_nothing_and_says_so(results):
    out, msg = core_limits.fill_from_results(results, None, NOW)
    assert out == {} and "nothing filled" in msg


def test_fill_with_every_core_passed_changes_nothing():
    out, msg = core_limits.fill_from_results([_result({str(c): -5 for c in range(16)})], "r1", NOW)
    assert out == {} and "nothing filled" in msg


# --- the editor ----------------------------------------------------------------------

ROW = {
    "id": 1,
    "session_id": 1,
    "created_at": "2026-03-01T10:00:00",
    "snapshot_json": json.dumps({"offsets": {"0": -20, "2": -10}, "fmax_mhz": 4000.0, "recipe": {}}),
}
QUESTION = "corecycler.gui.profiles_panel.QMessageBox.question"


@pytest.fixture
def panel(tmp_path, sysfs):
    from PySide6.QtWidgets import QApplication

    from corecycler.gui.profiles_panel import ProfilesPanel

    QApplication.instance() or QApplication([])
    zen, ig = MagicMock(), MagicMock()
    zen.pbo_get.return_value = MagicMock(fmax_mhz=4800.0)
    zen.telemetry.return_value = None
    zen.run_write.return_value = (True, "ok")
    ig.read.return_value = MagicMock(range_max=2900, od_max=2900)
    ig.set_max.return_value = (True, "ok")
    ig.reset.return_value = (True, "ok")
    cap = FreqCapper(sysfs, tmp_path / "state" / "caps.json")
    p = ProfilesPanel(
        zen,
        ig,
        base=tmp_path,
        snapshot_rows=lambda: [ROW],
        is_tuning=lambda: False,
        async_io=False,
        directory=tmp_path / "profiles",
        capper=lambda: cap,
        cpu_sysfs=sysfs,
    )
    return p


def _row(panel, core):
    return panel._core_spins[core]


def _select(panel, name):
    for i in range(panel._list.count()):
        if panel._list.item(i).data(0x0100) == name:
            panel._list.setCurrentRow(i)
            return
    raise AssertionError(name)


def test_every_core_row_is_prefilled_with_its_current_limit(panel, sysfs):
    assert sorted(panel._core_spins) == [0, 1, 2, 3]
    assert {_row(panel, c).value() for c in range(4)} == {5187}
    assert panel._now["core2"].text() == "now 5187 MHz"
    assert panel._sections["core_limits"].toggle.text() == "Per-core limits"


def test_a_core_limit_in_the_profile_shows_instead_of_the_current_one(panel, tmp_path):
    path = store.create(tmp_path / "profiles", wl.WorkloadProfile("Mine", core_max_mhz={1: 4000}))
    panel.reload("Mine")
    assert path.exists()
    assert _row(panel, 1).value() == 4000 and _row(panel, 0).value() == 5187
    assert panel._now["core1"].text() == "now 5187 MHz"


def test_save_stores_only_the_changed_cores(panel, tmp_path):
    _select(panel, "Quiet")
    _row(panel, 2).setValue(4300)
    _row(panel, 3).setValue(5000)
    panel._save()
    prof = store.find("Quiet", tmp_path / "profiles").profile
    assert prof.core_max_mhz == {2: 4300, 3: 5000}
    panel.reload("Quiet")
    _row(panel, 3).setValue(4100)
    panel._save()
    assert store.find("Quiet", tmp_path / "profiles").profile.core_max_mhz == {2: 4300, 3: 4100}


def test_an_unrelated_save_does_not_add_limits(panel, tmp_path):
    _select(panel, "Quiet")
    panel._save()
    side = zenwatt_profile.sidecar_path(store.find("Quiet", tmp_path / "profiles").path)
    assert "core_max_mhz" not in json.loads(side.read_text())


def test_clear_limits_removes_the_stored_ones(panel, tmp_path):
    store.create(tmp_path / "profiles", wl.WorkloadProfile("Mine", core_max_mhz={1: 4000}))
    panel.reload("Mine")
    panel._clear_core_limits()
    assert _row(panel, 1).value() == 5187
    panel._save()
    assert store.find("Mine", tmp_path / "profiles").profile.core_max_mhz is None


def test_try_now_writes_the_limit_to_both_threads_without_saving(panel, tmp_path, sysfs):
    _select(panel, "Quiet")
    _row(panel, 1).setValue(3500)
    with patch(QUESTION, return_value=QMessageBox_YES()):
        panel._try_now()
    # Quiet's own Fmax holds every core at 3800; core 1 goes lower still
    assert khz(sysfs, 1) == 3_500_000 and khz(sysfs, 5) == 3_500_000 and khz(sysfs, 0) == 3_800_000
    assert panel._now["core1"].text() == "now 3500 MHz"
    assert store.find("Quiet", tmp_path / "profiles").profile.core_max_mhz is None


def test_apply_uses_the_saved_limit(panel, tmp_path, sysfs):
    store.create(tmp_path / "profiles", wl.WorkloadProfile("Mine", core_max_mhz={2: 4100}))
    panel.reload("Mine")
    with patch(QUESTION, return_value=QMessageBox_YES()):
        panel._apply()
    assert khz(sysfs, 2) == 4_100_000 and khz(sysfs, 6) == 4_100_000


def test_fill_from_results_lowers_the_weak_cores(panel):
    panel._cpu.setCurrentIndex(max(panel._cpu.findData(next(r.id for r in panel._results if not r.stock)), 0))
    panel._fill_core_from_results()
    # the snapshot proved cores 0 and 2 at 4000 MHz; 1 and 3 are weak
    assert [_row(panel, c).value() for c in range(4)] == [5187, 4000, 5187, 4000]
    assert panel._core_edits == {1: 4000, 3: 4000}


def test_fill_from_results_without_data_does_nothing_and_says_so(tmp_path, sysfs):
    from PySide6.QtWidgets import QApplication

    from corecycler.gui.profiles_panel import ProfilesPanel

    QApplication.instance() or QApplication([])
    p = ProfilesPanel(
        MagicMock(),
        MagicMock(),
        base=tmp_path,
        snapshot_rows=lambda: [],
        is_tuning=lambda: False,
        async_io=False,
        directory=tmp_path / "profiles",
        cpu_sysfs=sysfs,
    )
    p._fill_core_from_results()
    assert not p._core_edits and "nothing filled" in p._status.text()
    assert {_row(p, c).value() for c in range(4)} == {5187}


def QMessageBox_YES():  # noqa: N802
    from PySide6.QtWidgets import QMessageBox

    return QMessageBox.StandardButton.Yes


# --- the set always matches the profile ----------------------------------------------


def test_a_profile_without_limits_lifts_those_an_earlier_one_left(capper, sysfs):
    zen, igpu = MagicMock(), MagicMock()
    first = wl.WorkloadProfile(
        "a", cpu_result=None, gpu_result=None, fmax_mhz=None, stapm_w=None, slow_w=None, fast_w=None, igpu_set=False
    )
    first.core_max_mhz = {1: 4000}
    kw = {"preview": False, "allow_unproven": True, "is_tuning": lambda: False, "capper": capper}
    assert wl.apply(first, zen, igpu, STOCKS, **kw).ok and khz(sysfs, 1) == 4_000_000
    first.core_max_mhz = None
    plan = wl.plan_apply(first, STOCKS, allow_unproven=True, capper=capper)
    assert [s.label for s in plan.steps] == ["Lift per-core clock limits"]
    rep = wl.apply(first, zen, igpu, STOCKS, **kw)
    assert rep.ok and khz(sysfs, 1) == MAX and khz(sysfs, 5) == MAX and capper.core_limits() == {}
    assert not wl.plan_apply(first, STOCKS, allow_unproven=True, capper=capper).steps  # nothing left to lift


def test_a_profile_with_other_limits_replaces_the_set_exactly(capper, sysfs):
    core_limits.apply({1: 4000}, capper)
    core_limits.apply({2: 3900}, capper)
    assert khz(sysfs, 1) == MAX and capper.core_limits() == {2: 3_900_000, 6: 3_900_000}


def test_boot_without_core_limits_lifts_those_still_in_force(tmp_path, capper, sysfs):
    core_limits.apply({1: 3800}, capper)
    toml = tmp_path / "daily.toml"
    toml.write_text("")
    zenwatt_profile.sidecar_path(toml).write_text(zenwatt_profile.sidecar_text(Extras()))
    boot = BootProfileStatus("daily", str(toml), 4500, None)
    with patch.object(freq_cap, "recorded_earlier_boot", return_value=False):
        assert boot_profile.run(["resume"], capper, boot) == 0
    assert capper.core_limits() == {} and khz(sysfs, 1) == 4_500_000
