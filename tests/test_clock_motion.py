"""Clock wobble and sweep: moving caps on the core under test, always restored."""

from __future__ import annotations

import random
from unittest.mock import patch

import pytest

from corecycler.engine.backends.base import StressConfig
from corecycler.engine.clock_motion import ClockMotion, ClockMover
from corecycler.engine.freq_cap import FreqCapper, restore_stale
from corecycler.engine.scheduler import CoreScheduler, SchedulerConfig
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.state import CoreState, TunerPhase
from tests.test_slot_plan import FakeBackend, failing, make_topo, ok, scripted, three_segments  # noqa: F401
from tests.test_tuner_slot_options import db, fake_sysfs, make_engine, read_max  # noqa: F401

MAX = 5_000_000


class RecordingCapper:
    def __init__(self, refuse: str | None = None):
        self.refuse = refuse
        self.calls: list[tuple] = []
        self.live = False

    def refusal(self, cpus):
        return self.refuse

    def retarget(self, cpus, pct, cancel=None):
        self.calls.append(("retarget", tuple(cpus), pct))
        if self.refuse:
            return self.refuse
        self.live = True
        return None

    def apply(self, cpus, pct, cancel=None):
        self.calls.append(("apply", tuple(cpus), pct))
        self.live = True

    def restore(self, cpus=None):
        self.calls.append(("restore",))
        self.live = False
        return True


def scheduler(tmp_path, segments, capper, motion):
    return CoreScheduler(
        topology=make_topo(),
        backend=FakeBackend("primary"),
        stress_config=StressConfig(threads=2),
        scheduler_config=SchedulerConfig(seconds_per_core=60, cores_to_test=[0], stop_on_error=True),
        work_dir=tmp_path / "work",
        segments=segments,
        freq_cap=capper,
        clock_motion=motion,
    )


class TestMover:
    def test_wobble_stays_within_pct_of_the_step(self):
        mover = ClockMover(RecordingCapper(), (0,), ClockMotion(wobble_pct=5), rng=random.Random(1))
        mover._base = 60
        values = {mover.next_pct() for _ in range(300)}
        assert min(values) >= 55 and max(values) <= 65 and len(values) > 5

    def test_wobble_never_above_100(self):
        mover = ClockMover(RecordingCapper(), (0,), ClockMotion(wobble_pct=5), rng=random.Random(2))
        mover._base = 100
        assert max(mover.next_pct() for _ in range(300)) <= 100

    def test_sweep_walks_the_whole_range_and_stays_inside(self):
        mover = ClockMover(RecordingCapper(), (0,), ClockMotion(sweep=True, sweep_min_pct=40), rng=random.Random(3))
        values = [mover.next_pct() for _ in range(2000)]
        assert min(values) >= 40 and max(values) <= 100
        assert min(values) <= 50 and max(values) >= 95
        assert all(abs(a - b) <= 15 for a, b in zip(values, values[1:], strict=False))

    def test_seeded_choices_repeat(self):
        def run(seed):
            m = ClockMover(RecordingCapper(), (0,), ClockMotion(sweep=True, seed=seed))
            return [m.next_pct() for _ in range(20)], [round(m.interval(), 3) for _ in range(5)]

        assert run(7) == run(7)

    def test_interval_between_2_and_6_seconds(self):
        m = ClockMover(RecordingCapper(), (0,), ClockMotion(wobble_pct=5), rng=random.Random(4))
        assert all(2.0 <= m.interval() <= 6.0 for _ in range(200))


class TestRunner:
    def test_each_segment_gets_a_moving_cap_and_is_restored(self, tmp_path, scripted):  # noqa: F811
        cap = RecordingCapper()
        scripted.script = [ok, ok, ok]
        scheduler(tmp_path, three_segments((100, 80, 60)), cap, ClockMotion(wobble_pct=5, seed=1)).run()
        retargets = [c for c in cap.calls if c[0] == "retarget"]
        assert [c[1] for c in retargets] == [(0, 16)] * 3  # only the core under test
        assert 95 <= retargets[0][2] <= 100 and 75 <= retargets[1][2] <= 85 and 55 <= retargets[2][2] <= 65
        assert cap.calls.count(("restore",)) == 3 and not cap.live

    def test_failure_names_the_cap_at_failure_time(self, tmp_path, scripted):  # noqa: F811
        cap = RecordingCapper()
        scripted.script = [failing("mprime error: FATAL ERROR")]
        (result,) = scheduler(tmp_path, three_segments((60, 100, 100)), cap, ClockMotion(wobble_pct=5, seed=1)).run()[0]
        pct = next(c[2] for c in cap.calls if c[0] == "retarget")
        assert result.passed is False
        assert f"(clock cap at {pct}% when it failed)" in result.error_message
        assert not cap.live

    def test_a_refused_cap_runs_uncapped(self, tmp_path, scripted):  # noqa: F811
        cap = RecordingCapper(refuse="not writable")
        scripted.script = [ok, ok, ok]
        results = scheduler(tmp_path, three_segments(), cap, ClockMotion(sweep=True, seed=1)).run()
        assert [r.passed for r in results[0]] == [True]
        assert not cap.live

    def test_real_capper_ends_at_the_original_after_a_sweep(self, tmp_path, scripted):  # noqa: F811
        base = tmp_path / "cpu"
        for cpu in (0, 16):
            d = base / f"cpu{cpu}" / "cpufreq"
            d.mkdir(parents=True)
            (d / "cpuinfo_max_freq").write_text(str(MAX))
            (d / "cpuinfo_min_freq").write_text("600000")
            (d / "scaling_max_freq").write_text(str(MAX))
        cap = FreqCapper(base, tmp_path / "caps.json")
        during = []

        def look(sup, lanes, config_for, duration):
            during.append(int((base / "cpu16" / "cpufreq" / "scaling_max_freq").read_text()))
            return ok(sup, lanes, config_for, duration)

        scripted.script = [look, look, look]
        scheduler(tmp_path, three_segments(), cap, ClockMotion(sweep=True, sweep_min_pct=40, seed=5)).run()
        assert all(2_000_000 <= v <= MAX for v in during)
        assert int((base / "cpu0" / "cpufreq" / "scaling_max_freq").read_text()) == MAX
        assert not cap.has_recorded()


class TestRetargetAndCrash:
    def test_retarget_goes_up_and_down_never_above_the_original(self, tmp_path):
        base = fake_sysfs(tmp_path, [0])
        (base / "cpu0" / "cpufreq" / "scaling_max_freq").write_text("4000000")  # user's own limit
        cap = FreqCapper(base, tmp_path / "caps.json")
        assert cap.retarget([0], 50) is None and read_max(base, 0) == 2_500_000
        assert cap.retarget([0], 100) is None and read_max(base, 0) == 4_000_000
        assert cap.restore() and read_max(base, 0) == 4_000_000

    def test_a_crash_mid_motion_is_undone_at_the_next_start(self, tmp_path):
        base = fake_sysfs(tmp_path, [0])
        cap = FreqCapper(base, tmp_path / "caps.json")
        cap.retarget([0], 45)
        # the process dies here: no restore
        assert restore_stale(FreqCapper(base, tmp_path / "caps.json")) is not None
        assert read_max(base, 0) == MAX


class TestEngineWiring:
    def dispatch(self, eng, phase):
        eng._core_states = {0: CoreState(core_id=0, phase=phase, current_offset=-5)}
        eng._status = "running"
        calls = []
        with (
            patch.object(eng, "_pick_next_core", return_value=0),
            patch.object(eng, "_start_worker", side_effect=lambda *a, **k: calls.append(k)),
        ):
            eng._run_next()
        return calls[0]

    def test_confirm_only(self, db, topo_single_ccd, mock_backend):  # noqa: F811
        eng = make_engine(db, topo_single_ccd, mock_backend, clock_wobble_pct=5, frequency_steps=[100, 60])
        assert self.dispatch(eng, TunerPhase.CONFIRMING)["motion"].wobble_pct == 5
        assert "motion" not in self.dispatch(eng, TunerPhase.COARSE_SEARCH)
        assert "motion" not in self.dispatch(eng, TunerPhase.HARDENING_T1)

    def test_off_by_default(self, db, topo_single_ccd, mock_backend):  # noqa: F811
        eng = make_engine(db, topo_single_ccd, mock_backend)
        assert "motion" not in self.dispatch(eng, TunerPhase.CONFIRMING)

    def test_sweep_replaces_the_steps_and_marks_caps_for_restore(self, tmp_path, db, topo_single_ccd, mock_backend):  # noqa: F811
        eng = make_engine(db, topo_single_ccd, mock_backend, clock_sweep=True, frequency_steps=[100, 60])
        eng._freq_cap = FreqCapper(fake_sysfs(tmp_path, [0]), tmp_path / "caps.json")
        captured = {}
        with (
            patch("corecycler.tuner.engine.CoreScheduler", side_effect=lambda **kw: captured.update(kw)),
            patch("corecycler.tuner.engine._TunerWorker"),
        ):
            eng._start_worker(0, 300, freq_steps=[100, 60], motion=eng._clock_motion())
        assert captured["clock_motion"].sweep is True
        assert {seg.freq_pct for seg in captured["segments"]} == {100}
        assert captured["freq_cap"] is eng._freq_cap and eng._freq_cap_used

    def test_unwritable_clock_falls_back_without_motion(self, tmp_path, db, topo_single_ccd, mock_backend):  # noqa: F811
        eng = make_engine(db, topo_single_ccd, mock_backend, clock_wobble_pct=5)
        eng._freq_cap = FreqCapper(tmp_path / "missing", tmp_path / "caps.json")
        captured = {}
        logs = []
        eng.log_message.connect(logs.append)
        with (
            patch("corecycler.tuner.engine.CoreScheduler", side_effect=lambda **kw: captured.update(kw)),
            patch("corecycler.tuner.engine._TunerWorker"),
        ):
            eng._start_worker(0, 300, motion=eng._clock_motion())
        assert "clock_motion" not in captured
        assert any("unavailable" in m for m in logs)


class TestConfig:
    @pytest.mark.parametrize(("field", "value"), [("clock_wobble_pct", 60), ("clock_sweep_min_pct", 5)])
    def test_ranges(self, field, value):
        assert TunerConfig(**{field: value}).validate()

    def test_defaults_valid(self):
        assert TunerConfig(clock_wobble_pct=5, clock_sweep=True).validate() == []
