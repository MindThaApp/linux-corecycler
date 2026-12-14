"""Tuner wiring for the mixed-workload and clock-step options."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from corecycler.engine.freq_cap import FreqCapper
from corecycler.history.db import HistoryDB
from corecycler.tuner import engine as te
from corecycler.tuner import persistence as tp
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.engine import TunerEngine
from corecycler.tuner.state import CoreState, TunerPhase

MAX = 5_000_000


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


def make_engine(db, topo, backend, **cfg) -> TunerEngine:
    eng = TunerEngine(db, topo, None, backend, TunerConfig(cores_to_test=[0], **cfg))
    eng._session_id = tp.create_session(db, eng._config, "", "")
    return eng


def fake_sysfs(tmp_path, cpus):
    base = tmp_path / "cpu"
    for cpu in cpus:
        d = base / f"cpu{cpu}" / "cpufreq"
        d.mkdir(parents=True)
        (d / "cpuinfo_max_freq").write_text(str(MAX))
        (d / "cpuinfo_min_freq").write_text("600000")
        (d / "scaling_max_freq").write_text(str(MAX))
    return base


def read_max(base, cpu):
    return int((base / f"cpu{cpu}" / "cpufreq" / "scaling_max_freq").read_text())


class TestDispatchByPhase:
    def dispatch(self, eng, phase, status="running"):
        eng._core_states = {0: CoreState(core_id=0, phase=phase, current_offset=-5)}
        eng._status = status
        calls = []
        with (
            patch.object(eng, "_pick_next_core", return_value=0),
            patch.object(eng, "_start_worker", side_effect=lambda *a, **k: calls.append(k)),
        ):
            eng._run_next()
        return calls[0]

    def test_options_off_change_nothing(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend)
        kw = self.dispatch(eng, TunerPhase.CONFIRMING)
        assert kw["mixed"] is False and not kw["freq_steps"]

    def test_search_gets_the_mix_but_no_clock_steps(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend, workload_mix=True, frequency_steps=[100, 60])
        for phase in (TunerPhase.COARSE_SEARCH, TunerPhase.FINE_SEARCH, TunerPhase.BACKOFF_PRECONFIRM):
            kw = self.dispatch(eng, phase)
            assert kw["mixed"] is True and kw["freq_steps"] is None, phase

    def test_confirm_gets_both(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend, workload_mix=True, frequency_steps=[100, 60])
        for phase in (TunerPhase.CONFIRMING, TunerPhase.BACKOFF_CONFIRMING):
            kw = self.dispatch(eng, phase)
            assert kw["mixed"] is True and kw["freq_steps"] == [100, 60], phase

    def test_hardening_and_validation_keep_their_own_load(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend, workload_mix=True, frequency_steps=[100, 60])
        kw = self.dispatch(eng, TunerPhase.HARDENING_T1)
        assert kw["mixed"] is False and kw["freq_steps"] is None
        kw = self.dispatch(eng, TunerPhase.CONFIRMED, status="validating")
        assert kw["mixed"] is False and kw["freq_steps"] is None


class TestStartWorker:
    def start(self, eng, **kw):
        captured = {}

        class CapScheduler:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        eng._core_states = {0: CoreState(core_id=0, phase=TunerPhase.CONFIRMING, current_offset=-5)}
        with patch.object(te, "CoreScheduler", CapScheduler), patch.object(te, "_TunerWorker"):
            eng._start_worker(0, 300, **kw)
        return captured

    def test_plain_slot_builds_no_plan(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend)
        assert "segments" not in self.start(eng)

    def test_mixed_slot_rotates_installed_tools(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend, workload_mix=True)
        with patch.object(eng, "_mix_backend", side_effect=lambda n: mock_backend if n != "y-cruncher" else None):
            kw = self.start(eng, mixed=True)
        labels = [seg.label for seg in kw["segments"]]
        assert labels[:3] == ["mprime SSE small FFT", "mprime AVX2 small FFT", "stress-ng matrixprod"]
        assert "y-cruncher" not in labels
        assert sum(seg.seconds for seg in kw["segments"]) == pytest.approx(300)
        assert kw["freq_cap"] is None

    def test_no_installed_mix_tool_falls_back_to_the_configured_run(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend, workload_mix=True)
        logs = []
        eng.log_message.connect(logs.append)
        with patch.object(eng, "_mix_backend", return_value=None):
            kw = self.start(eng, mixed=True)
        assert "segments" not in kw
        assert any("no rotation tool" in m for m in logs)

    def test_clock_steps_plan_caps_through_the_engine_capper(self, db, topo_single_ccd, mock_backend, tmp_path):
        eng = make_engine(db, topo_single_ccd, mock_backend, frequency_steps=[100, 80, 60, 40])
        eng._freq_cap = FreqCapper(fake_sysfs(tmp_path, (0,)), tmp_path / "caps.json")
        kw = self.start(eng, freq_steps=[100, 80, 60, 40])
        assert [(s.freq_pct, s.seconds) for s in kw["segments"]] == [(100, 75), (80, 75), (60, 75), (40, 75)]
        assert kw["freq_cap"] is eng._freq_cap
        assert eng._freq_cap_used is True

    def test_capped_slot_skips_the_stretch_check(self, db, topo_single_ccd, mock_backend, tmp_path):
        eng = make_engine(db, topo_single_ccd, mock_backend, frequency_steps=[100, 60])
        eng._freq_cap = FreqCapper(fake_sysfs(tmp_path, (0,)), tmp_path / "caps.json")
        with patch.object(te, "CoreScheduler"), patch.object(te, "_TunerWorker") as worker:
            eng._core_states = {0: CoreState(core_id=0, phase=TunerPhase.CONFIRMING, current_offset=-5)}
            eng._start_worker(0, 300, freq_steps=[100, 60])
            assert worker.call_args.kwargs["msr"] is None
            eng._start_worker(0, 60)
            assert worker.call_args.kwargs["msr"] is eng._msr

    def test_unavailable_clock_control_runs_uncapped(self, db, topo_single_ccd, mock_backend, tmp_path):
        eng = make_engine(db, topo_single_ccd, mock_backend, frequency_steps=[100, 60])
        eng._freq_cap = FreqCapper(tmp_path / "no-cpufreq", tmp_path / "caps.json")
        logs = []
        eng.log_message.connect(logs.append)
        kw = self.start(eng, freq_steps=[100, 60])
        assert "segments" not in kw
        assert eng._freq_cap_used is False
        assert any("lower clock steps unavailable" in m for m in logs)


class TestRestoreOnStop:
    def test_abort_restores_a_live_cap(self, db, topo_single_ccd, mock_backend, tmp_path):
        base = fake_sysfs(tmp_path, (0,))
        eng = make_engine(db, topo_single_ccd, mock_backend, frequency_steps=[100, 60])
        eng._freq_cap = FreqCapper(base, tmp_path / "caps.json")
        eng._freq_cap_used = True
        assert eng._freq_cap.apply((0,), 60) is None  # worker killed while capped
        eng.abort()
        assert read_max(base, 0) == MAX
        assert not eng._freq_cap.has_recorded()

    def test_a_failed_restore_is_reported(self, db, topo_single_ccd, mock_backend, tmp_path):
        base = fake_sysfs(tmp_path, (0,))
        eng = make_engine(db, topo_single_ccd, mock_backend)
        eng._freq_cap = FreqCapper(base, tmp_path / "caps.json")
        eng._freq_cap_used = True
        eng._freq_cap.apply((0,), 60)
        logs = []
        eng.log_message.connect(logs.append)
        with patch.object(FreqCapper, "_write", side_effect=OSError("EBUSY")):
            assert eng._restore_clock_caps() is False
        assert any("could not be restored" in m for m in logs)

    def test_unused_option_never_touches_the_record(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(db, topo_single_ccd, mock_backend)
        with patch.object(FreqCapper, "restore") as restore:
            eng.abort()
        restore.assert_not_called()


class TestConfig:
    def test_defaults_are_off(self):
        cfg = TunerConfig()
        assert cfg.workload_mix is False and cfg.frequency_steps == []
        assert cfg.validate() == []

    def test_round_trip(self):
        cfg = TunerConfig(workload_mix=True, mix_segment_seconds=30, frequency_steps=[100, 70])
        back = TunerConfig.from_json(cfg.to_json())
        assert (back.workload_mix, back.mix_segment_seconds, back.frequency_steps) == (True, 30, [100, 70])

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"mix_segment_seconds": 5},
            {"frequency_steps": [100, 5]},
            {"frequency_steps": [100, 120]},
            {"frequency_steps": [100, "80"]},
            {"frequency_steps": [100, True]},
            {"frequency_steps": [100] * 9},
            {"frequency_steps": [100, 80, 60, 40], "confirm_duration_seconds": 30},
        ],
    )
    def test_bad_values_are_rejected(self, kwargs):
        assert TunerConfig(**kwargs).validate()

    def test_default_gui_steps_validate(self):
        from corecycler.tuner.config import DEFAULT_FREQUENCY_STEPS

        assert TunerConfig(frequency_steps=list(DEFAULT_FREQUENCY_STEPS)).validate() == []


class TestStepSeconds:
    def test_step_seconds_set_each_step_length(self, db, topo_single_ccd, mock_backend, tmp_path):
        eng = make_engine(db, topo_single_ccd, mock_backend, frequency_steps=[100, 80, 60], frequency_step_seconds=120)
        eng._freq_cap = FreqCapper(fake_sysfs(tmp_path, (0,)), tmp_path / "caps.json")
        plan = eng._slot_plan(0, 300, te.Workload("x", mock_backend, None), mixed=False, freq_steps=[100, 80, 60])
        assert [(s.freq_pct, s.seconds) for s in plan] == [(100, 120), (80, 120), (60, 120)]

    def test_zero_keeps_the_split(self, db, topo_single_ccd, mock_backend, tmp_path):
        eng = make_engine(db, topo_single_ccd, mock_backend, frequency_steps=[100, 60])
        eng._freq_cap = FreqCapper(fake_sysfs(tmp_path, (0,)), tmp_path / "caps.json")
        plan = eng._slot_plan(0, 300, te.Workload("x", mock_backend, None), mixed=False, freq_steps=[100, 60])
        assert [s.seconds for s in plan] == [150, 150]

    def test_selected_workloads_filter_the_rotation(self, db, topo_single_ccd, mock_backend):
        eng = make_engine(
            db, topo_single_ccd, mock_backend, workload_mix=True, mix_workloads=["y-cruncher", "mprime-avx2"]
        )
        with patch.object(eng, "_mix_backend", return_value=mock_backend):
            plan = eng._slot_plan(0, 60, te.Workload("x", mock_backend, None), mixed=True, freq_steps=[])
        assert {s.label for s in plan} == {"mprime AVX2 small FFT", "y-cruncher"}
        assert plan[0].label == "mprime AVX2 small FFT"
