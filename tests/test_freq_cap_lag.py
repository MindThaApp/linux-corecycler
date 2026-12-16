"""cpufreq applies a scaling_max_freq write later (a queued policy update):
a read straight after a write can still show the old value. Caps must never
record such a stale value as the original, and must never be left without a
record (tuner session 13: every CPU ended at a random 40-100 % limit)."""

from __future__ import annotations

import random
import threading

from corecycler.engine.clock_motion import ClockMotion, ClockMover
from corecycler.engine.freq_cap import FreqCapper, restore_stale

MAX = 5_187_500
MIN = 625_000


def make_sysfs(tmp_path, cpus=(0, 16)):
    base = tmp_path / "cpu"
    for cpu in cpus:
        d = base / f"cpu{cpu}" / "cpufreq"
        d.mkdir(parents=True)
        (d / "cpuinfo_max_freq").write_text(f"{MAX}\n")
        (d / "cpuinfo_min_freq").write_text(f"{MIN}\n")
        (d / "scaling_min_freq").write_text("2000000\n")
        (d / "scaling_max_freq").write_text(f"{MAX}\n")
    return base


def read_max(base, cpu):
    return int((base / f"cpu{cpu}" / "cpufreq" / "scaling_max_freq").read_text())


class LaggyCapper(FreqCapper):
    """A write lands in the file only after ``lag`` further reads of that
    CPU's scaling_max_freq (or at the next write): the kernel's queued update."""

    def __init__(self, base, state, lag=2):
        super().__init__(base, state)
        self.lag = lag
        self.pending: dict[int, list[int]] = {}
        self.settle_s = 0.5
        self.poll_s = 0.0

    def _land(self, cpu):
        value, _ = self.pending.pop(cpu)
        (self._base / f"cpu{cpu}" / "cpufreq" / "scaling_max_freq").write_text(str(value))

    def _write(self, cpu, value):
        if cpu in self.pending:
            self._land(cpu)
        self.pending[cpu] = [value, self.lag]

    def _read(self, cpu, name):
        if name == "scaling_max_freq" and cpu in self.pending:
            self.pending[cpu][1] -= 1
            if self.pending[cpu][1] < 0:
                self._land(cpu)
        return super()._read(cpu, name)

    def settle(self):
        for cpu in list(self.pending):
            self._land(cpu)


class TestStaleReadback:
    def test_cap_restore_cycles_never_ratchet_the_original_down(self, tmp_path):
        base = make_sysfs(tmp_path)
        cap = LaggyCapper(base, tmp_path / "caps.json")
        for pct in (80, 60, 45, 70, 40):
            cap.apply((0, 16), pct)
            cap.restore()
        cap.settle()
        assert read_max(base, 0) == read_max(base, 16) == MAX
        assert not cap.has_recorded()

    def test_a_sweep_with_lagging_readback_ends_at_the_original(self, tmp_path):
        base = make_sysfs(tmp_path)
        cap = LaggyCapper(base, tmp_path / "caps.json")
        mover = ClockMover(cap, (0, 16), ClockMotion(sweep=True, sweep_min_pct=40), rng=random.Random(3))
        for _segment in range(6):
            for _ in range(5):
                mover.step()
            cap.restore()
        cap.settle()
        assert read_max(base, 0) == read_max(base, 16) == MAX
        assert not cap.has_recorded()

    def test_values_within_one_perf_step_are_accepted_and_recorded(self, tmp_path):
        base = make_sysfs(tmp_path, cpus=(0,))
        (base / "cpu0" / "cpufreq" / "amd_pstate_highest_perf").write_text("166\n")
        cap = FreqCapper(base, tmp_path / "caps.json")
        real_write = FreqCapper._write

        def rounding(self, cpu, value):  # the driver snaps to its 31250 kHz perf steps
            real_write(self, cpu, -(-value // 31_250) * 31_250)

        cap._write = rounding.__get__(cap)
        assert cap.apply((0,), 40) is None
        assert read_max(base, 0) == 2_093_750
        assert cap.applied() == {0: 2_093_750}
        assert cap.restore() and read_max(base, 0) == MAX


class TestNothingWritesAfterRestore:
    def test_a_stopped_mover_cannot_write_after_restore(self, tmp_path):
        """stop() timed out while the mover thread was inside a write; the
        segment's restore ran; the late write must be refused, not land
        unrecorded."""
        base = make_sysfs(tmp_path)
        cap = FreqCapper(base, tmp_path / "caps.json")
        mover = ClockMover(cap, (0, 16), ClockMotion(sweep=True), rng=random.Random(1))
        cancel = threading.Event()
        cancel.set()  # stop() already asked the mover to stop
        assert cap.retarget((0, 16), 45, cancel=cancel) is not None
        assert read_max(base, 0) == MAX and not cap.has_recorded()
        # and a mover whose stop was requested never re-arms on start()
        assert mover.start(100) is None
        old = mover._stop
        mover.stop()
        assert old.is_set()
        cap.restore()
        assert mover.step() is not None  # the stopped mover's late step is refused
        assert read_max(base, 0) == read_max(base, 16) == MAX
        assert not cap.has_recorded()

    def test_restore_of_one_lane_leaves_the_other_lane_recorded(self, tmp_path):
        base = make_sysfs(tmp_path, cpus=(0, 1, 16, 17))
        cap = FreqCapper(base, tmp_path / "caps.json")
        assert cap.retarget((0, 16), 50) is None
        assert cap.retarget((1, 17), 60) is None
        assert cap.restore((0, 16))
        assert read_max(base, 0) == MAX and read_max(base, 1) == MAX * 60 // 100
        assert cap.has_recorded()
        assert restore_stale(FreqCapper(base, tmp_path / "caps.json"), keep_ceiling=lambda _c: False)
        assert read_max(base, 1) == read_max(base, 17) == MAX

    def test_a_cancelled_mover_never_starts_again(self, tmp_path):
        """scheduler.stop() cancels the movers: a worker thread that is then
        killed cannot leave a mover writing behind the final restore."""
        base = make_sysfs(tmp_path)
        cap = FreqCapper(base, tmp_path / "caps.json")
        mover = ClockMover(cap, (0, 16), ClockMotion(wobble_pct=10), rng=random.Random(2))
        assert mover.start(60) is None
        mover.cancel()
        mover.stop()
        assert cap.restore()
        assert mover.start(60) == "stopped"
        assert mover.step() == "stopped"
        assert read_max(base, 0) == MAX and not cap.has_recorded()

    def test_scheduler_stop_cancels_its_movers(self, tmp_path):
        from corecycler.engine.scheduler import CoreScheduler

        sched = CoreScheduler.__new__(CoreScheduler)
        sched._stop_event = threading.Event()
        mover = ClockMover(FreqCapper(make_sysfs(tmp_path), tmp_path / "c.json"), (0,), ClockMotion(sweep=True))
        sched._movers = [mover]
        sched.stop()
        assert mover.start(100) == "stopped"


class TestOldRecord:
    def test_a_record_from_before_test_caps_were_named_is_restored(self, tmp_path):
        base = make_sysfs(tmp_path)
        (base / "cpu0" / "cpufreq" / "scaling_max_freq").write_text("2075000")
        state = tmp_path / "caps.json"
        state.write_text('{"scaling_max_freq": {"0": 5187500}}')
        msg = restore_stale(FreqCapper(base, state))
        assert msg and "Restored" in msg
        assert read_max(base, 0) == MAX and not state.exists()
