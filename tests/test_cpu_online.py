"""Cores option: topology, target sets, safe ordering, plan step, tuner refusal."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from corecycler.history.db import HistoryDB
from corecycler.power import cpu_online as co
from corecycler.profiles import results as res
from corecycler.profiles import workload as wl
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.engine import TunerEngine

N = 32


def make_sysfs(root, with_smt=True):
    """32 CPUs, 16 cores (sibling n+16), 2 CCDs of 8 cores."""
    for n in range(N):
        d = root / f"cpu{n}"
        (d / "topology").mkdir(parents=True)
        (d / "cache" / "index3").mkdir(parents=True)
        core = n % 16
        (d / "topology" / "thread_siblings_list").write_text(f"{core},{core + 16}\n")
        lo = 0 if core < 8 else 8
        (d / "cache" / "index3" / "shared_cpu_list").write_text(f"{lo}-{lo + 7},{lo + 16}-{lo + 23}\n")
        if n:
            (d / "online").write_text("1\n")
    if with_smt:
        (root / "smt").mkdir()
        (root / "smt" / "control").write_text("on\n")
    return root


@pytest.fixture
def sysfs(tmp_path):
    return make_sysfs(tmp_path / "cpu")


def online_set(root):
    return set(co.current_state(root).online)


def test_target_sets(sysfs):
    topo = co.read_topology(sysfs)
    assert len(topo.cores) == 16 and len(topo.ccds) == 2
    assert co.target_online("all", topo) == set(range(32))
    assert co.target_online("one_ccd", topo) == set(range(8)) | set(range(16, 24))
    assert co.target_online("smt_off", topo) == set(range(16))
    assert co.target_online("one_ccd_smt_off", topo) == set(range(8))
    assert "first CCD only (8 cores, 16 threads)" in co.describe("one_ccd", sysfs)


def test_apply_one_ccd_and_cpu0_kept(sysfs):
    rep = co.apply_mode("one_ccd", sysfs)
    assert rep.ok, rep.message
    assert online_set(sysfs) == set(range(8)) | set(range(16, 24))
    assert (sysfs / "cpu0").exists() and not (sysfs / "cpu0" / "online").exists()


def test_smt_off_uses_control_and_all_restores(sysfs):
    rep = co.apply_mode("smt_off", sysfs)
    assert rep.ok, rep.message
    assert (sysfs / "smt" / "control").read_text() == "off"
    # restore: control back on, every online file 1
    for n in range(16, 32):
        (sysfs / f"cpu{n}" / "online").write_text("0\n")
    rep = co.apply_mode("all", sysfs)
    assert rep.ok, rep.message
    assert (sysfs / "smt" / "control").read_text() == "on"
    assert online_set(sysfs) == set(range(32))


def test_smt_off_without_control_uses_online_files(tmp_path):
    root = make_sysfs(tmp_path / "c2", with_smt=False)
    assert co.apply_mode("one_ccd_smt_off", root).ok
    assert online_set(root) == set(range(8))


def test_online_before_offline(sysfs, monkeypatch):
    for n in range(8, 16):
        (sysfs / f"cpu{n}" / "online").write_text("0\n")
    log = []
    real = co._write
    monkeypatch.setattr(co, "_write", lambda p, v, e: (log.append((p.parent.name, v)), real(p, v, e))[1])
    assert co.apply_mode("one_ccd", sysfs).ok
    first_off = next(i for i, (_, v) in enumerate(log) if v == "0")
    assert all(v == "1" for _, v in log[:first_off])
    assert ("cpu0", "0") not in log


def test_failed_write_reported(sysfs):
    (sysfs / "cpu12" / "online").unlink()
    (sysfs / "cpu12" / "online").mkdir()  # writing to a directory fails
    rep = co.apply_mode("one_ccd_smt_off", sysfs)
    assert not rep.ok and "did not switch" in rep.message


def test_blocked_message(sysfs):
    assert co.cores_blocked(sysfs) is None
    (sysfs / "cpu9" / "online").write_text("0\n")
    assert "switched off" in co.cores_blocked(sysfs)
    (sysfs / "cpu9" / "online").write_text("1\n")
    (sysfs / "smt" / "control").write_text("off\n")
    assert co.cores_blocked(sysfs)


# --- profiles ---------------------------------------------------------------

CPU = res.stock_result("cpu")
GPU = res.stock_result("gpu")


def prof(**kw):
    return wl.WorkloadProfile("p", fmax_mhz=4400, igpu_max_mhz=2400, **kw)


def test_old_json_loads_as_all(tmp_path):
    old = {"name": "Old", "fmax_mhz": 4000}
    (tmp_path / wl.WORKLOADS_NAME).write_text(json.dumps({"seeded": True, "profiles": [old]}))
    assert wl.read_legacy(tmp_path)[0][0].cores == "all"
    bad = {"name": "Bad", "cores": "banana"}
    (tmp_path / wl.WORKLOADS_NAME).write_text(json.dumps({"seeded": True, "profiles": [bad]}))
    assert wl.read_legacy(tmp_path)[0][0].cores == "all"


def test_plan_contains_cores_step(sysfs):
    plan = wl.plan_apply(prof(cores="one_ccd"), [CPU, GPU], cpu_base=sysfs)
    assert [s.label for s in plan.steps if s.cores] == ["Cores: first CCD only (8 cores, 16 threads)"]
    assert plan.steps[0].cores == "one_ccd"  # first: per-core limits then reach every thread that runs
    plan = wl.plan_apply(prof(cores="nope"), [CPU, GPU], cpu_base=sysfs)
    assert plan.refused
    plan = wl.plan_apply(prof(), [CPU, GPU], cpu_base=sysfs)  # all, nothing off
    assert not any(s.cores for s in plan.steps)


def test_all_profile_restores(sysfs):
    co.apply_mode("one_ccd_smt_off", sysfs)
    plan = wl.plan_apply(prof(), [CPU, GPU], cpu_base=sysfs)
    assert any(s.cores == "all" for s in plan.steps)


def _zen():
    z = MagicMock()
    z.run_write.return_value = (True, "ok")
    return z


def test_apply_runs_cores_step(sysfs):
    ig = MagicMock()
    ig.set_max.return_value = (True, "ok")
    rep = wl.apply(
        prof(cores="smt_off"), _zen(), ig, [CPU, GPU], preview=False, is_tuning=lambda: False, cpu_base=sysfs
    )
    assert rep.ok, rep.message
    assert (sysfs / "smt" / "control").read_text() == "off"


def test_apply_refused_while_tuning(sysfs):
    rep = wl.apply(prof(cores="one_ccd"), _zen(), MagicMock(), [CPU, GPU], is_tuning=lambda: True, cpu_base=sysfs)
    assert not rep.ok and online_set(sysfs) == set(range(32))


# --- tuner ------------------------------------------------------------------


def test_tuner_refuses_start_and_resume(monkeypatch, topo_single_ccd, mock_backend):
    db = HistoryDB(":memory:")
    smu = MagicMock()
    smu.commands.co_range = (-60, 10)
    eng = TunerEngine(db=db, topology=topo_single_ccd, smu=smu, backend=mock_backend, config=TunerConfig())
    msgs = []
    eng.log_message.connect(msgs.append)
    monkeypatch.setattr(co, "cores_blocked", lambda base=co.SYS_CPU: co.BLOCKED_MESSAGE)
    eng.start()
    eng.resume(1)
    eng.start_retest({})
    assert msgs == [co.BLOCKED_MESSAGE] * 3
    assert eng.session_id is None
    db.close()


def test_smt_off_with_root_only_control_switches_siblings(sysfs):
    """Without root, smt/control stays root-only: the sibling threads go off one by one."""
    ctl = sysfs / "smt" / "control"
    ctl.chmod(0o444)
    try:
        rep = co.apply_mode("smt_off", sysfs)
    finally:
        ctl.chmod(0o644)
    assert rep.ok, rep.message
    assert ctl.read_text() == "on\n" and online_set(sysfs) == set(range(16))
