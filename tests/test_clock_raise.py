"""Raising Fmax or the iGPU clock above the clock the tuned values were
proven at: detection, back-off + re-test plan, deeper search, apply anyway."""

from __future__ import annotations

import json

import pytest

import corecycler.config.paths as paths_mod
from corecycler.history.db import HistoryDB
from corecycler.profiles import results as res
from corecycler.tuner import clock_raise as cr
from corecycler.tuner import persistence as tp
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.retest import build_snapshot
from corecycler.tuner.state import CoreState, TunerPhase
from tests.test_tuner_retest_engine import make_engine

PROVEN = {0: -20, 1: -15, 2: -3}


@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(paths_mod, "user_home", lambda: home)
    monkeypatch.setattr(res, "user_home", lambda: home)
    return home


@pytest.fixture
def db(tmp_path):
    d = HistoryDB(tmp_path / "h.db")
    yield d
    d.close()


def with_snapshot(db, offsets=None, fmax=4800.0, igpu=None):
    sid = tp.create_session(db, TunerConfig(), "b", "c")
    snap = build_snapshot(TunerConfig(), dict(PROVEN if offsets is None else offsets), env={}, fmax_mhz=fmax, power={})
    if igpu is not None:
        snap["igpu_clock_mhz"] = igpu
    tp.save_snapshot(db, sid, json.dumps(snap))
    return sid


class TestDetect:
    def test_fmax_above_proven(self, db):
        with_snapshot(db)
        p = cr.active_proven(db)
        assert p.fmax_mhz == 4800.0 and p.offsets == PROVEN
        assert cr.raise_reasons(p, new_fmax=5100) and not cr.raise_reasons(p, new_fmax=4800)
        assert not cr.raise_reasons(p, new_fmax=4820)  # read-back slack

    def test_igpu_above_proven(self, db):
        with_snapshot(db, igpu=1800)
        p = cr.active_proven(db)
        assert cr.raise_reasons(p, new_igpu=2200) and not cr.raise_reasons(p, new_igpu=1600)

    def test_stock_values_need_no_warning(self, db):
        with_snapshot(db, offsets={0: 0, 1: 0})
        assert cr.raise_reasons(cr.active_proven(db), new_fmax=6000) == []

    def test_no_snapshot_uses_session_confirmed_values_and_limits(self, db):
        sid = tp.create_session(db, TunerConfig(), "b", "c")
        tp.set_session_limits(db, sid, json.dumps({"fmax_mhz": 4500.0, "igpu_clock_mhz": 1500}))
        tp.save_core_state(db, sid, CoreState(core_id=0, phase=TunerPhase.CONFIRMED, best_offset=-12))
        tp.save_core_state(db, sid, CoreState(core_id=1, phase=TunerPhase.COARSE_SEARCH, best_offset=-9))
        p = cr.active_proven(db)
        assert p.offsets == {0: -12} and p.fmax_mhz == 4500.0 and p.igpu_mhz == 1500

    def test_igpu_from_newest_gpu_result(self, db):
        with_snapshot(db)
        gpu = res.TuningResult(id="gpu-1", kind="gpu", name="g", proven_igpu_mhz=2000, created="2026-12-01")
        assert cr.active_proven(db, [gpu]).igpu_mhz == 2000


class TestBackOffAndRetest:
    def test_back_off_never_past_zero(self, db):
        with_snapshot(db)
        p = cr.active_proven(db)
        assert cr.backed_off(p, 5) == {0: -15, 1: -10, 2: 0}
        assert cr.backed_off(p, 5, cores=[0]) == {0: -15, 1: -15, 2: -3}

    def test_retest_spec_starts_from_backed_off_values_at_the_new_fmax(self, db, topo_single_ccd, mock_backend):
        with_snapshot(db, offsets={0: -20, 1: -15, 2: -3, 3: -10})
        p = cr.active_proven(db)
        backed = cr.backed_off(p, 5)
        spec = cr.retest_spec(p, backed, None, new_fmax=5100)
        assert spec["starts"] == {"0": -15, "1": -10, "2": 0, "3": -5}
        assert set(spec["confirm"]) == {"0", "1", "2", "3"}
        assert "fmax" in spec["items"]
        eng = make_engine(db, topo_single_ccd, mock_backend)
        eng.start_retest(json.loads(json.dumps(spec)))
        states = eng.core_states
        assert {c: cs.current_offset for c, cs in states.items()} == {0: -15, 1: -10, 2: 0, 3: -5}
        assert all(cs.phase == TunerPhase.CONFIRMING for cs in states.values())

    def test_all_cores_backed_to_stock_still_start_at_stock(self, db):
        with_snapshot(db, offsets={0: -3, 1: -2})
        p = cr.active_proven(db)
        spec = cr.retest_spec(p, cr.backed_off(p, 5), None, new_fmax=5100)
        assert spec["starts"] == {"0": 0, "1": 0}  # never the deep tested values

    def test_retest_needs_a_tested_setup(self):
        assert cr.retest_spec(cr.Proven(offsets={0: -5}), {0: 0}, None) is None

    def test_deeper_search_config(self):
        cfg = cr.deeper_config(TunerConfig(coarse_step=4, inherit_current=True), {0: -15, 1: -10})
        assert cfg.start_offsets == {"0": -15, "1": -10} and cfg.coarse_step == 4 and not cfg.inherit_current
        assert cfg.validate() == []


class TestApplyAnyway:
    def test_flags_the_cpu_result_and_logs(self, db):
        sid = with_snapshot(db)
        p = cr.active_proven(db)
        flagged = cr.mark_unproven(p, new_fmax=5100, db=db)
        assert flagged == [f"cpu-snap-{p.snapshot_id}"]
        results = res.list_results(db)
        cpu = next(r for r in results if r.id == flagged[0])
        assert "5100" in cpu.unproven
        assert any("without a re-test" in e["message"] for e in tp.get_events(db, sid))

    def test_flags_gpu_results_below_the_new_clock(self, db):
        with_snapshot(db)
        low = res.add_gpu_result("low", 1500)
        high = res.add_gpu_result("high", 2500)
        flagged = cr.mark_unproven(cr.active_proven(db), new_igpu=2000, results=res.list_results(db))
        assert flagged == [low] and high not in flagged

    def test_flag_can_be_cleared(self, db):
        with_snapshot(db)
        p = cr.active_proven(db)
        (rid,) = cr.mark_unproven(p, new_fmax=5100)
        res.set_unproven(rid, "")
        assert not next(r for r in res.list_results(db) if r.id == rid).unproven
