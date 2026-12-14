"""Re-test sessions: start from proven values, run only the planned tests,
back off exactly like a normal tune, and write a new snapshot on success."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from corecycler.engine.freq_cap import FreqCapper
from corecycler.history.db import HistoryDB
from corecycler.tuner import engine as te
from corecycler.tuner import persistence as tp
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.engine import TunerEngine
from corecycler.tuner.retest import build_snapshot, build_spec, load_snapshot, plan_retest
from corecycler.tuner.state import CoreState, TunerPhase
from tests.test_crash_attribution import FakeSMU
from tests.test_tuner_slot_options import fake_sysfs

ENV = {"bios": "1.10", "kernel": "6.18.0", "cpu_model": "Test CPU", "zensmu_version": "", "app_version": ""}
POWER = {"stapm_w": 120.0, "slow_w": 140.0, "fast_w": 160.0}
PROVEN = {0: -20, 1: -15, 2: -25, 3: -10}
EXTRA_TIER = {"backend": "mprime", "stress_mode": "AVX2", "fft_preset": "LARGE"}


@pytest.fixture
def db(tmp_path):
    d = HistoryDB(tmp_path / "h.db")
    yield d
    d.close()


@pytest.fixture(autouse=True)
def _no_event_loop(monkeypatch):
    monkeypatch.setattr(te.QTimer, "singleShot", lambda _ms, _fn: None)


def snap(config=None, offsets=None, fmax=4800.0):
    return build_snapshot(
        config or TunerConfig(), dict(PROVEN if offsets is None else offsets), env=ENV, fmax_mhz=fmax, power=POWER
    )


def make_engine(db, topo, backend, **cfg):
    eng = TunerEngine(db, topo, FakeSMU(), backend, TunerConfig(cores_to_test=sorted(topo.cores), **cfg))
    eng._capture_setup = lambda _model: (dict(ENV), 4800.0, dict(POWER))
    eng._log_zensmu_limits = lambda: None
    eng.calls = []
    eng._start_worker = lambda core, duration, **kw: eng.calls.append((core, duration, kw))
    return eng


def retest(db, topo, backend, old, new, keys=None, **cfg):
    """Plan old -> new, start a re-test with the chosen items, return the engine."""
    eng = make_engine(db, topo, backend, **cfg)
    plan = plan_retest(old, new)
    spec = build_spec(plan, old, [i.key for i in plan.items] if keys is None else keys)
    eng.start_retest(json.loads(json.dumps(spec)))
    return eng, plan


class TestStart:
    def test_every_core_confirms_at_its_proven_value_without_search(self, db, topo_single_ccd, mock_backend):
        eng, _ = retest(db, topo_single_ccd, mock_backend, snap(fmax=4800.0), snap(fmax=5000.0))
        assert eng.status == "running"
        for c, v in PROVEN.items():
            cs = eng.core_states[c]
            assert (cs.phase, cs.current_offset, cs.best_offset, cs.baseline_offset) == (
                TunerPhase.CONFIRMING,
                v,
                v,
                0,
            )
        core, duration, _kw = eng.calls[0]
        assert (core, duration) == (0, eng._config.confirm_duration_seconds)
        # The tested core is isolated: every other core sits at stock.
        assert eng._smu.written == {0: -20, 1: 0, 2: 0, 3: 0}
        sess = tp.get_session(db, eng.session_id)
        assert json.loads(sess.retest_json)["items"] == ["fmax", "validation"]

    def test_no_search_phase_is_ever_entered(self, db, topo_single_ccd, mock_backend):
        eng, _ = retest(db, topo_single_ccd, mock_backend, snap(fmax=4800.0), snap(fmax=5000.0))
        search = {TunerPhase.NOT_STARTED, TunerPhase.COARSE_SEARCH, TunerPhase.FINE_SEARCH, TunerPhase.SETTLED}
        for _ in range(4 * 5):
            core = next(
                (
                    c
                    for c, cs in eng.core_states.items()
                    if cs.phase not in search and cs.phase not in (TunerPhase.HARDENED, TunerPhase.CONFIRMED)
                ),
                None,
            )
            if core is None:
                break
            eng._advance_core(core, True)
            assert eng.core_states[core].phase not in search
        assert all(cs.phase == TunerPhase.HARDENED for cs in eng.core_states.values())
        assert {c: cs.best_offset for c, cs in eng.core_states.items()} == PROVEN

    def test_an_edited_core_starts_at_the_edit_and_the_others_keep_proven_values(
        self, db, topo_single_ccd, mock_backend
    ):
        eng, _ = retest(db, topo_single_ccd, mock_backend, snap(), snap(offsets={**PROVEN, 2: -28}))
        cs2 = eng.core_states[2]
        assert (cs2.phase, cs2.current_offset) == (TunerPhase.CONFIRMING, -28)
        for c in (0, 1, 3):
            cs = eng.core_states[c]
            assert (cs.phase, cs.best_offset) == (TunerPhase.HARDENED, PROVEN[c])
        assert [call[0] for call in eng.calls] == [2]  # only the planned core is tested

    def test_unplanned_cores_hold_their_proven_values_during_validation(self, db, topo_single_ccd, mock_backend):
        eng, _ = retest(db, topo_single_ccd, mock_backend, snap(), snap(offsets={**PROVEN, 2: -28}))
        eng._apply_validation_offsets(2, -28)
        assert eng._smu.written == {0: -20, 1: -15, 2: -28, 3: -10}

    def test_an_empty_selection_refuses_to_start(self, db, topo_single_ccd, mock_backend):
        logs = []
        eng = make_engine(db, topo_single_ccd, mock_backend)
        eng.log_message.connect(logs.append)
        plan = plan_retest(snap(fmax=4800.0), snap(fmax=5000.0))
        eng.start_retest(build_spec(plan, snap(), []))
        assert eng.session_id is None
        assert any("Nothing to re-test" in m for m in logs)


class TestRestrictedSlots:
    def test_only_the_new_clock_steps_run(self, db, topo_single_ccd, mock_backend, tmp_path):
        old, new = TunerConfig(frequency_steps=[100, 80]), TunerConfig(frequency_steps=[100, 80, 60])
        eng, _ = retest(db, topo_single_ccd, mock_backend, snap(old), snap(new), frequency_steps=[100, 80, 60])
        _core, _duration, kw = eng.calls[0]
        assert kw["freq_steps"] == [60]
        eng._freq_cap = FreqCapper(fake_sysfs(tmp_path, (0,)), tmp_path / "caps.json")
        plan = eng._slot_plan(
            0,
            300,
            te.Workload("x", mock_backend, None),
            mixed=kw["mixed"],
            freq_steps=kw["freq_steps"],
            mix_ids=kw["mix_ids"],
        )
        assert [(s.freq_pct, s.seconds) for s in plan] == [(60, 300)]
        # Hardening is not part of this plan.
        assert all(eng.core_states[c].phase == TunerPhase.CONFIRMING for c in PROVEN)
        eng._advance_core(0, True)
        assert eng.core_states[0].phase == TunerPhase.HARDENED

    def test_only_the_added_workloads_run(self, db, topo_single_ccd, mock_backend):
        old = TunerConfig(workload_mix=True, mix_workloads=["mprime-sse", "mprime-avx2"])
        new = TunerConfig(workload_mix=True, mix_workloads=["mprime-sse", "mprime-avx2", "y-cruncher"])
        eng, _ = retest(
            db,
            topo_single_ccd,
            mock_backend,
            snap(old),
            snap(new),
            workload_mix=True,
            mix_workloads=["mprime-sse", "mprime-avx2", "y-cruncher"],
        )
        _core, _duration, kw = eng.calls[0]
        assert kw["mixed"] is True and kw["mix_ids"] == ["y-cruncher"]
        with patch.object(eng, "_mix_backend", return_value=mock_backend):
            plan = eng._slot_plan(
                0, 300, te.Workload("x", mock_backend, None), mixed=True, freq_steps=[], mix_ids=kw["mix_ids"]
            )
        assert {s.label for s in plan} == {"y-cruncher"}

    def test_a_normal_tune_keeps_the_full_rotation(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend, workload_mix=True, frequency_steps=[100, 60])
        eng._session_id = tp.create_session(db, eng._config, "", "")
        eng._core_states = {0: CoreState(core_id=0, phase=TunerPhase.CONFIRMING, current_offset=-5)}
        with patch.object(eng, "_pick_next_core", return_value=0):
            eng._run_next()
        kw = eng.calls[0][2]
        assert kw["mix_ids"] is None and kw["freq_steps"] == [100, 60] and kw["mixed"] is True

    def test_only_the_new_hardening_tier_runs(self, db, topo_single_ccd, mock_backend):
        old = TunerConfig()
        tiers = [*old.hardening_tiers, EXTRA_TIER]
        eng, _ = retest(
            db,
            topo_single_ccd,
            mock_backend,
            snap(old),
            snap(TunerConfig(hardening_tiers=tiers)),
            hardening_tiers=tiers,
        )
        cs = eng.core_states[0]
        assert (cs.phase, cs.hardening_tier_index, cs.current_offset) == (TunerPhase.HARDENING_T2, 3, -20)
        assert eng._get_active_stress_config(cs) == ("mprime", "AVX2", "LARGE")
        eng._advance_core(0, True)
        assert cs.phase == TunerPhase.HARDENED


class TestFailures:
    def test_a_failed_confirm_backs_off_toward_stock_and_reconfirms(self, db, topo_single_ccd, mock_backend):
        eng, _ = retest(db, topo_single_ccd, mock_backend, snap(fmax=4800.0), snap(fmax=5000.0))
        cs = eng.core_states[0]
        for _ in range(eng._config.max_confirm_retries):
            eng._advance_core(0, False)
        assert cs.phase == TunerPhase.FAILED_CONFIRM
        eng._advance_core(0, False)
        assert (cs.phase, cs.current_offset, cs.best_offset) == (TunerPhase.BACKOFF_PRECONFIRM, -19, -19)
        eng._advance_core(0, True)
        assert (cs.phase, cs.current_offset) == (TunerPhase.BACKOFF_CONFIRMING, -19)
        eng._advance_core(0, True)
        assert cs.phase == TunerPhase.HARDENING_T1 and cs.best_offset == -19

    def test_failures_all_the_way_settle_at_stock(self, db, topo_single_ccd, mock_backend):
        eng, _ = retest(
            db,
            topo_single_ccd,
            mock_backend,
            snap(offsets={**PROVEN, 3: -1}),
            snap(offsets={**PROVEN, 3: -1}, fmax=5000.0),
        )
        cs = eng.core_states[3]
        for _ in range(eng._config.max_confirm_retries + 1):
            eng._advance_core(3, False)
        assert cs.best_offset == 0 and cs.current_offset == 0

    def test_a_failed_hardening_tier_backs_off_and_retries_the_tier(self, db, topo_single_ccd, mock_backend):
        old = TunerConfig()
        tiers = [*old.hardening_tiers, EXTRA_TIER]
        eng, _ = retest(
            db,
            topo_single_ccd,
            mock_backend,
            snap(old),
            snap(TunerConfig(hardening_tiers=tiers)),
            hardening_tiers=tiers,
        )
        cs = eng.core_states[0]
        eng._advance_core(0, False)
        assert (cs.phase, cs.hardening_tier_index, cs.best_offset) == (TunerPhase.HARDENING_T2, 3, -19)


class TestValidationAndSnapshot:
    def test_only_planned_stages_run(self, db, topo_single_ccd, mock_backend):
        eng, _ = retest(db, topo_single_ccd, mock_backend, snap(TunerConfig(validate_memory=False)), snap())
        assert all(cs.phase == TunerPhase.HARDENED for cs in eng.core_states.values())
        ran = []
        eng._run_validation_memory = lambda: ran.append(6)
        eng._get_memory_backend = lambda: object()
        eng._run_validation_stage1 = lambda: ran.append(1)
        # Every core was carried, so start_retest went straight into validation.
        assert eng.status == "validating"
        for _ in range(6):
            if ran:
                break
            eng._run_validation_next()
        assert ran == [6]

    def test_a_retest_without_validation_finalizes_and_writes_a_snapshot(self, db, topo_single_ccd, mock_backend):
        old, new = TunerConfig(frequency_steps=[100, 80]), TunerConfig(frequency_steps=[100, 80, 60])
        eng, _ = retest(db, topo_single_ccd, mock_backend, snap(old), snap(new), frequency_steps=[100, 80, 60])
        eng._advance_core(1, False)  # core 1 fails once, retries
        for c in PROVEN:
            eng._advance_core(c, True)
        eng._complete_session()
        assert tp.get_session(db, eng.session_id).status == "completed"
        row = tp.get_latest_snapshot(db)
        assert row["session_id"] == eng.session_id
        written = load_snapshot(row["snapshot_json"])
        assert written["recipe"]["frequency_steps"] == [100, 80, 60]
        assert {int(k): v for k, v in written["offsets"].items()} == PROVEN

    def test_unticked_items_stay_owed_in_the_new_snapshot(self, db, topo_single_ccd, mock_backend):
        old, new = (
            TunerConfig(frequency_steps=[100]),
            TunerConfig(frequency_steps=[100, 60], confirm_duration_seconds=600),
        )
        eng, plan = retest(
            db,
            topo_single_ccd,
            mock_backend,
            snap(old),
            snap(new),
            keys=["steps"],
            frequency_steps=[100, 60],
            confirm_duration_seconds=600,
        )
        assert {"confirm_seconds", "hardening_seconds"} <= {i.key for i in plan.items}
        for c in PROVEN:
            eng._advance_core(c, True)
        eng._complete_session()
        written = load_snapshot(tp.get_latest_snapshot(db)["snapshot_json"])
        again = plan_retest(written, snap(new))
        assert {i.key for i in again.items} == {"confirm_seconds", "hardening_seconds"}

    def test_snapshot_only_after_a_passed_validation(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend)
        eng._session_id = tp.create_session(db, eng._config, "", "")
        eng._finalize_session(dict(PROVEN))
        assert tp.get_latest_snapshot(db) is None
        eng._finalize_session(dict(PROVEN), validated=True)
        assert load_snapshot(tp.get_latest_snapshot(db)["snapshot_json"])["offsets"] == {
            str(k): v for k, v in PROVEN.items()
        }

    def test_a_dirty_validation_never_writes_a_snapshot(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend)
        eng._session_id = tp.create_session(db, eng._config, "", "")
        eng._validation_dirty = True
        eng._finalize_session(dict(PROVEN), validated=True)
        assert tp.get_latest_snapshot(db) is None

    def test_a_passed_validation_pass_writes_the_snapshot(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend)
        eng._session_id = tp.create_session(db, eng._config, "", "")
        eng._core_states = {
            c: CoreState(core_id=c, phase=TunerPhase.HARDENED, current_offset=v, best_offset=v)
            for c, v in PROVEN.items()
        }
        eng._validation_stage = 8
        eng._run_validation_next()
        assert tp.get_session(db, eng.session_id).status == "completed"
        assert tp.get_latest_snapshot(db) is not None


class TestResumeEvidence:
    def test_carried_cores_are_not_demoted_but_planned_ones_need_proof(self, db, topo_single_ccd, mock_backend):
        eng, _ = retest(db, topo_single_ccd, mock_backend, snap(), snap(offsets={**PROVEN, 2: -28}))
        eng.core_states[2].phase = TunerPhase.HARDENED  # claimed without a logged pass
        eng._reconcile_confirmed_evidence()
        for c in (0, 1, 3):
            assert eng.core_states[c].phase == TunerPhase.HARDENED
        assert eng.core_states[2].phase == TunerPhase.CONFIRMING

    def test_a_carried_core_more_aggressive_than_its_tested_value_is_demoted(self, db, topo_single_ccd, mock_backend):
        eng, _ = retest(db, topo_single_ccd, mock_backend, snap(), snap(offsets={**PROVEN, 2: -28}))
        eng.core_states[0].best_offset = -30
        eng._reconcile_confirmed_evidence()
        assert eng.core_states[0].phase == TunerPhase.CONFIRMING


class TestSessionRecordsLimits:
    """The Fmax and power limits a session starts under are stored on it, so
    the background service can put them back after a reboot."""

    def _engine(self, db, topo, backend, limits):
        eng = TunerEngine(db, topo, FakeSMU(), backend, TunerConfig(cores_to_test=sorted(topo.cores)))
        eng._read_limits = lambda: limits
        eng._read_igpu_cap = lambda: None
        eng._start_worker = lambda *a, **k: None
        return eng

    def test_start_stores_fmax_and_power_limits(self, db, topo_single_ccd, mock_backend):
        eng = self._engine(db, topo_single_ccd, mock_backend, (4800.0, dict(POWER)))
        eng.start()
        stored = json.loads(tp.get_session(db, eng.session_id).limits_json)
        assert stored == {"fmax_mhz": 4800.0, **POWER}

    def test_nothing_readable_stores_nothing(self, db, topo_single_ccd, mock_backend):
        none = {"stapm_w": None, "slow_w": None, "fast_w": None}
        eng = self._engine(db, topo_single_ccd, mock_backend, (None, none))
        eng.start()
        assert tp.get_session(db, eng.session_id).limits_json == ""
