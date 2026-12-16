"""Slot plans: mixed-workload rotation, clock steps, and the scheduler's segment runner."""

from __future__ import annotations

from typing import ClassVar

import pytest

from corecycler.engine import execution
from corecycler.engine import scheduler as scheduler_mod
from corecycler.engine.backends.base import FFTPreset, StressConfig, StressMode, StressResult
from corecycler.engine.backends.stress_ng import StressNgBackend
from corecycler.engine.freq_cap import FreqCapper
from corecycler.engine.scheduler import CoreScheduler, SchedulerConfig
from corecycler.engine.sequence import MIN_SEGMENT_SECONDS, Segment, Workload, build_plan, mix_entries
from corecycler.engine.topology import CPUTopology, PhysicalCore


class FakeBackend:
    def __init__(self, name: str) -> None:
        self.name = name
        self.cleaned: list[bool] = []

    def prepare(self, work_dir, config) -> None:
        pass

    def assert_prepared(self, work_dir) -> None:
        pass

    def cleanup(self, work_dir, *, preserve_on_error: bool = False) -> None:
        self.cleaned.append(preserve_on_error)


ALL_TOOLS = ("mprime", "stress-ng", "y-cruncher")


def resolver(installed=ALL_TOOLS):
    backends = {name: FakeBackend(name) for name in installed}
    return backends.get


def labels(plan: list[Segment]) -> list[str]:
    return [seg.label for seg in plan]


class TestRotation:
    def test_full_rotation_order(self):
        entries = mix_entries(resolver())
        plan = build_plan(300, entries, segment_seconds=20)
        assert labels(plan)[:8] == [
            "mprime SSE small FFT",
            "mprime AVX2 small FFT",
            "stress-ng matrixprod",
            "y-cruncher",
            "mprime SSE small FFT",
            "mprime AVX2 small FFT",
            "stress-ng fft",
            "y-cruncher",
        ]
        stress_ng = [lab for lab in labels(plan) if lab.startswith("stress-ng")]
        assert stress_ng == ["stress-ng matrixprod", "stress-ng fft", "stress-ng int64", "stress-ng l1cache"]

    def test_mprime_segments_use_small_fft_sse_then_avx2(self):
        entries = mix_entries(resolver())
        assert entries[0][0].config.mode is StressMode.SSE
        assert entries[1][0].config.mode is StressMode.AVX2
        assert {e[0].config.fft_preset for e in entries[:2]} == {FFTPreset.SMALL}

    def test_missing_tools_are_skipped(self):
        plan = build_plan(60, mix_entries(resolver(("stress-ng",))), segment_seconds=20)
        assert all(lab.startswith("stress-ng") for lab in labels(plan))
        no_ycruncher = build_plan(60, mix_entries(resolver(("mprime", "stress-ng"))), segment_seconds=20)
        assert "y-cruncher" not in labels(no_ycruncher)

    def test_nothing_installed_means_no_rotation(self):
        assert mix_entries(resolver(())) == []
        with pytest.raises(ValueError):
            build_plan(60, [], segment_seconds=20)


class TestTimeSplit:
    @pytest.mark.parametrize("duration", [10, 30, 45, 60, 61, 300, 1800])
    def test_segments_add_up_to_the_slot(self, duration):
        plan = build_plan(duration, mix_entries(resolver()), segment_seconds=20)
        assert sum(seg.seconds for seg in plan) == pytest.approx(duration)

    def test_a_short_slot_still_reaches_every_tool(self):
        plan = build_plan(60, mix_entries(resolver()), segment_seconds=20)
        assert len(plan) == 4
        assert {seg.seconds for seg in plan} == {15}

    def test_segments_never_go_below_the_minimum(self):
        plan = build_plan(30, mix_entries(resolver()), segment_seconds=20)
        assert all(seg.seconds >= MIN_SEGMENT_SECONDS for seg in plan)
        assert len(plan) == 3

    def test_long_slot_uses_the_configured_segment_length(self):
        plan = build_plan(300, mix_entries(resolver()), segment_seconds=20)
        assert len(plan) == 15
        assert {seg.seconds for seg in plan} == {20}

    def test_single_workload_is_one_segment_per_step(self):
        only = [(Workload("mprime SSE SMALL", FakeBackend("mprime"), StressConfig()),)]
        plan = build_plan(300, only, segment_seconds=20, freq_steps=[100, 80, 60, 40])
        assert [(seg.freq_pct, seg.seconds) for seg in plan] == [(100, 75), (80, 75), (60, 75), (40, 75)]
        assert labels(plan)[1] == "mprime SSE SMALL at 80% clock"

    def test_mix_inside_clock_steps(self):
        plan = build_plan(300, mix_entries(resolver()), segment_seconds=20, freq_steps=[100, 60])
        assert sum(seg.seconds for seg in plan) == pytest.approx(300)
        assert {seg.freq_pct for seg in plan[: len(plan) // 2]} == {100}
        assert {seg.freq_pct for seg in plan[len(plan) // 2 :]} == {60}


class TestStressNgMethods:
    @pytest.fixture
    def backend(self):
        b = StressNgBackend()
        b._binary = "/usr/bin/stress-ng"
        return b

    def test_cpu_method_is_used(self, backend, tmp_path):
        cmd = backend.get_command(StressConfig(threads=2, method="int64"), tmp_path)
        assert cmd[cmd.index("--cpu-method") + 1] == "int64"
        assert "--verify" in cmd

    def test_cache_stressor_runs_on_its_own(self, backend, tmp_path):
        cmd = backend.get_command(StressConfig(threads=2, method="l1cache"), tmp_path)
        assert cmd[1:3] == ["--l1cache", "2"]
        assert "--cpu" not in cmd and "--verify" in cmd

    def test_no_method_keeps_the_mode_mapping(self, backend, tmp_path):
        cmd = backend.get_command(StressConfig(mode=StressMode.SSE, threads=1), tmp_path)
        assert cmd[cmd.index("--cpu-method") + 1] == "matrixprod"


# ---------------------------------------------------------------------------
# Scheduler segment runner
# ---------------------------------------------------------------------------


class ScriptedSupervisor:
    script: ClassVar[list] = []
    created: ClassVar[list] = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        ScriptedSupervisor.created.append(self)

    def run(self, lanes, config_for, duration):
        step = ScriptedSupervisor.script.pop(0)
        return step(self, lanes, config_for, duration)


@pytest.fixture(autouse=True)
def scripted(monkeypatch):
    ScriptedSupervisor.script = []
    ScriptedSupervisor.created = []
    monkeypatch.setattr(scheduler_mod, "Supervisor", ScriptedSupervisor)
    return ScriptedSupervisor


def ok(sup, lanes, config_for, duration):
    for one in lanes:
        config_for(one)
    return {one.core_id: StressResult(core_id=one.core_id, passed=True, duration_seconds=duration) for one in lanes}


def failing(msg):
    def step(sup, lanes, config_for, duration):
        return {
            one.core_id: StressResult(
                core_id=one.core_id,
                passed=False,
                duration_seconds=1.0,
                error_message=msg,
                error_type=execution.classify_error(msg),
            )
            for one in lanes
        }

    return step


def none(sup, lanes, config_for, duration):
    return {one.core_id: None for one in lanes}


class FakeCapper:
    """Records cap/restore calls; ``live`` is what a real capper would hold."""

    def __init__(self, refuse: str | None = None, raise_on_apply: bool = False) -> None:
        self.refuse = refuse
        self.raise_on_apply = raise_on_apply
        self.calls: list[tuple] = []
        self.live = False

    def apply(self, cpus, pct, cancel=None):
        self.calls.append(("apply", tuple(cpus), pct))
        if self.raise_on_apply:
            self.live = True  # partly written before the fault
            raise RuntimeError("boom")
        if self.refuse:
            return self.refuse
        self.live = True
        return None

    def restore(self, cpus=None):
        self.calls.append(("restore",))
        self.live = False
        return True


def make_topo():
    topo = CPUTopology()
    topo.cores[0] = PhysicalCore(core_id=0, ccd=0, ccx=None, logical_cpus=(0, 16))
    return topo


def make_scheduler(tmp_path, segments, *, freq_cap=None, primary=None):
    return CoreScheduler(
        topology=make_topo(),
        backend=primary or FakeBackend("primary"),
        stress_config=StressConfig(threads=2),
        scheduler_config=SchedulerConfig(seconds_per_core=60, cores_to_test=[0], stop_on_error=True),
        work_dir=tmp_path / "work",
        segments=segments,
        freq_cap=freq_cap,
    )


def three_segments(pcts=(100, 100, 100)):
    a, b, c = FakeBackend("mprime"), FakeBackend("stress-ng"), FakeBackend("y-cruncher")
    return [
        Segment(Workload("mprime SSE small FFT", a, StressConfig()), 20, pcts[0]),
        Segment(Workload("stress-ng fft", b, StressConfig(method="fft")), 20, pcts[1]),
        Segment(Workload("y-cruncher", c, StressConfig()), 20, pcts[2]),
    ]


class TestSegmentRunner:
    def test_all_segments_pass_one_pass_verdict(self, tmp_path, scripted):
        segs = three_segments()
        scripted.script = [ok, ok, ok]
        results = make_scheduler(tmp_path, segs).run()
        assert [r.passed for r in results[0]] == [True]
        assert [sup.kwargs["backend"].name for sup in scripted.created] == ["mprime", "stress-ng", "y-cruncher"]
        assert all(seg.workload.backend.cleaned == [False] for seg in segs)

    def test_each_segment_runs_its_own_length_on_the_same_lane(self, tmp_path, scripted):
        seen = []

        def capture(sup, lanes, config_for, duration):
            seen.append((lanes[0].cpus, duration, config_for(lanes[0]).threads, config_for(lanes[0]).method))
            return ok(sup, lanes, config_for, duration)

        scripted.script = [capture, capture, capture]
        make_scheduler(tmp_path, three_segments()).run()
        assert seen == [((0, 16), 20, 2, None), ((0, 16), 20, 2, "fft"), ((0, 16), 20, 2, None)]

    def test_any_failing_segment_fails_the_slot_and_names_the_workload(self, tmp_path, scripted):
        segs = three_segments()
        scripted.script = [ok, failing("stress-ng error: 1 FAILED")]
        results = make_scheduler(tmp_path, segs).run()
        (result,) = results[0]
        assert result.passed is False
        assert result.error_message == "stress-ng fft: stress-ng error: 1 FAILED"
        assert result.error_type == execution.classify_error("stress-ng error: 1 FAILED")
        assert len(scripted.created) == 2  # the y-cruncher segment never ran
        assert segs[1].workload.backend.cleaned == [True]

    def test_a_computation_error_keeps_its_type(self, tmp_path, scripted):
        scripted.script = [failing("mprime error: FATAL ERROR: Rounding was 0.5")]
        (result,) = make_scheduler(tmp_path, three_segments()).run()[0]
        assert result.error_type == "computation"
        assert result.error_message.startswith("mprime SSE small FFT: ")

    def test_a_startup_fault_stays_a_startup_fault(self, tmp_path, scripted):
        scripted.script = [ok, failing("Failed to start stress test: binary not found")]
        (result,) = make_scheduler(tmp_path, three_segments()).run()[0]
        assert result.passed is False
        assert result.error_type == "startup"
        assert "stress-ng fft" in result.error_message

    def test_a_stall_stays_a_stall(self, tmp_path, scripted):
        scripted.script = [failing("stall detected: near-zero CPU usage")]
        (result,) = make_scheduler(tmp_path, three_segments()).run()[0]
        assert result.error_type == "stall"

    def test_an_interrupted_segment_gives_no_invented_result(self, tmp_path, scripted):
        scripted.script = [ok, none]
        sched = make_scheduler(tmp_path, three_segments())
        assert sched.run()[0] == []
        assert sched.core_status[0].state == "pending"

    def test_stop_between_segments_ends_without_a_verdict(self, tmp_path, scripted):
        sched = make_scheduler(tmp_path, three_segments())

        def ok_then_stop(sup, lanes, config_for, duration):
            sched.stop()
            return ok(sup, lanes, config_for, duration)

        scripted.script = [ok_then_stop]
        assert sched.run()[0] == []
        assert len(scripted.created) == 1

    def test_no_segments_keeps_the_single_run(self, tmp_path, scripted):
        scripted.script = [ok]
        primary = FakeBackend("primary")
        results = make_scheduler(tmp_path, None, primary=primary).run()
        assert [r.passed for r in results[0]] == [True]
        assert scripted.created[0].kwargs["backend"] is primary
        assert scripted.created[0].kwargs["phase"].startswith("stress")


class TestClockStepsInTheRunner:
    def test_capped_steps_are_restored_after_a_pass(self, tmp_path, scripted):
        cap = FakeCapper()
        scripted.script = [ok, ok, ok]
        make_scheduler(tmp_path, three_segments((100, 80, 40)), freq_cap=cap).run()
        assert cap.calls == [("apply", (0, 16), 80), ("restore",), ("apply", (0, 16), 40), ("restore",)]
        assert not cap.live

    def test_capped_step_failure_restores_and_names_the_step(self, tmp_path, scripted):
        cap = FakeCapper()
        scripted.script = [ok, failing("stress-ng error: verification error")]
        (result,) = make_scheduler(tmp_path, three_segments((100, 60, 40)), freq_cap=cap).run()[0]
        assert result.passed is False
        assert result.error_message.startswith("stress-ng fft at 60% clock: ")
        assert not cap.live

    def test_an_exception_mid_segment_still_restores(self, tmp_path, scripted):
        cap = FakeCapper()

        def explode(sup, lanes, config_for, duration):
            raise RuntimeError("harness bug")

        scripted.script = [explode]
        with pytest.raises(RuntimeError):
            make_scheduler(tmp_path, three_segments((60, 100, 100)), freq_cap=cap).run()
        assert cap.calls[-1] == ("restore",)
        assert not cap.live

    def test_stop_during_a_capped_step_restores(self, tmp_path, scripted):
        cap = FakeCapper()
        sched = make_scheduler(tmp_path, three_segments((40, 100, 100)), freq_cap=cap)

        def stopped(sup, lanes, config_for, duration):
            sched.stop()
            return none(sup, lanes, config_for, duration)

        scripted.script = [stopped]
        assert sched.run()[0] == []
        assert not cap.live

    def test_a_refused_cap_runs_uncapped_without_changing_the_verdict(self, tmp_path, scripted):
        cap = FakeCapper(refuse="cpu0 scaling_max_freq is not writable")
        scripted.script = [ok, ok, ok]
        results = make_scheduler(tmp_path, three_segments((100, 80, 60)), freq_cap=cap).run()
        assert [r.passed for r in results[0]] == [True]
        assert ("restore",) not in cap.calls
        assert len(scripted.created) == 3

    def test_an_apply_exception_is_a_refusal_and_is_undone(self, tmp_path, scripted):
        cap = FakeCapper(raise_on_apply=True)
        scripted.script = [ok, ok, ok]
        results = make_scheduler(tmp_path, three_segments((80, 100, 100)), freq_cap=cap).run()
        assert [r.passed for r in results[0]] == [True]
        assert not cap.live

    def test_real_capper_on_a_fake_sysfs_ends_uncapped(self, tmp_path, scripted):
        base = tmp_path / "cpu"
        for cpu in (0, 16):
            d = base / f"cpu{cpu}" / "cpufreq"
            d.mkdir(parents=True)
            (d / "cpuinfo_max_freq").write_text("5000000")
            (d / "cpuinfo_min_freq").write_text("600000")
            (d / "scaling_max_freq").write_text("5000000")
        cap = FreqCapper(base, tmp_path / "caps.json")
        during = []

        def look(sup, lanes, config_for, duration):
            during.append(int((base / "cpu16" / "cpufreq" / "scaling_max_freq").read_text()))
            return ok(sup, lanes, config_for, duration)

        scripted.script = [look, look, failing("mprime error: FATAL ERROR")]
        (result,) = make_scheduler(tmp_path, three_segments((100, 60, 40)), freq_cap=cap).run()[0]
        assert during == [5_000_000, 3_000_000]
        assert result.passed is False and "at 40% clock" in result.error_message
        assert int((base / "cpu0" / "cpufreq" / "scaling_max_freq").read_text()) == 5_000_000
        assert not cap.has_recorded()
