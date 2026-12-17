"""Fmax below the firmware floor: SMU at the floor plus a Linux clock limit."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from corecycler.engine import freq_cap
from corecycler.engine.freq_cap import FreqCapper, restore_stale
from corecycler.power import board_limits, fmax_floor
from corecycler.power.zensmu import PboInfo
from corecycler.profiles import results as res
from corecycler.profiles import workload as wl

MAX = 5_187_500
CPUS = (0, 1, 16, 17)


class FakeZen:
    """An SMU that never takes an Fmax below its floor."""

    dry_run = False

    def __init__(self, floor: float = 4150.0):
        self.floor = floor
        self.fmax = 5187.0
        self.calls: list[tuple] = []

    def run_write(self, args, allow_extreme=False, preview=False):
        self.calls.append((tuple(args), preview))
        if not preview and "--fmax" in args:
            self.fmax = max(float(args[args.index("--fmax") + 1]), self.floor)
        if not preview and list(args[:2]) in (["pbo", "reset"], ["reset", "--stock"]):
            self.fmax = 5187.0
        return True, "ok"

    def pbo_get(self):
        return PboInfo(fmax_mhz=self.fmax)

    def fmax_writes(self):
        return [a[a.index("--fmax") + 1] for a, pv in self.calls if "--fmax" in a and not pv]


@pytest.fixture
def sysfs(tmp_path):
    base = tmp_path / "cpu"
    for cpu in CPUS:
        d = base / f"cpu{cpu}" / "cpufreq"
        d.mkdir(parents=True)
        (d / "cpuinfo_max_freq").write_text(f"{MAX}\n")
        (d / "cpuinfo_min_freq").write_text("625000\n")
        (d / "scaling_min_freq").write_text("2000000\n")
        (d / "scaling_max_freq").write_text(f"{MAX}\n")
    return base


@pytest.fixture
def capper(sysfs, tmp_path):
    return FreqCapper(sysfs, tmp_path / "caps.json")


def maxes(base):
    return {c: int((base / f"cpu{c}" / "cpufreq" / "scaling_max_freq").read_text()) for c in CPUS}


class TestFloor:
    def test_a_clamped_read_back_teaches_the_floor_beside_the_power_ceilings(self):
        assert fmax_floor.learn(4000, 4150.0) == 4150
        assert board_limits.load()[fmax_floor.FLOOR_KEY] == 4150
        assert fmax_floor.floor_mhz() == 4150

    def test_an_honoured_value_below_the_known_floor_forgets_it(self):
        fmax_floor.learn(4000, 4150.0)
        assert fmax_floor.learn(3900, 3900.0) is None
        assert fmax_floor.floor_mhz() is None

    def test_split_and_hint(self):
        assert fmax_floor.split(3550, 4150) == (4150, 3550)
        assert fmax_floor.split(4150, 4150) == (4150, None)
        assert fmax_floor.split(3550, None) == (3550, None)
        assert fmax_floor.hint(3550, 4150) == "Firmware floor 4150 MHz; Linux clock limit used for 3550"
        assert fmax_floor.hint(4200, 4150) is None


class TestApplyFmax:
    def test_first_request_below_the_floor_learns_it_and_caps_linux(self, capper, sysfs):
        zen = FakeZen()
        r = fmax_floor.apply_fmax(zen, 4000, capper)
        assert r.ok and r.limit_mhz == 4000 and "firmware floor 4150" in r.message
        assert fmax_floor.floor_mhz() == 4150
        assert set(maxes(sysfs).values()) == {4_000_000}

    def test_known_floor_sets_the_smu_to_the_floor(self, capper, sysfs):
        fmax_floor.learn(4000, 4150.0)
        zen = FakeZen()
        r = fmax_floor.apply_fmax(zen, 3550, capper)
        assert r.ok and r.limit_mhz == 3550
        assert zen.fmax_writes() == ["4150"]
        assert set(maxes(sysfs).values()) == {3_550_000}
        assert capper.ceiling_khz() == 3_550_000

    def test_raising_to_the_floor_or_above_lifts_the_limit(self, capper, sysfs):
        zen = FakeZen()
        fmax_floor.apply_fmax(zen, 3550, capper)
        r = fmax_floor.apply_fmax(zen, 4800, capper)
        assert r.ok and r.limit_mhz is None
        assert set(maxes(sysfs).values()) == {MAX}
        assert not capper.has_recorded()

    def test_reset_lifts_the_limit(self, capper, sysfs):
        fmax_floor.apply_fmax(FakeZen(), 3550, capper)
        assert fmax_floor.lift(capper)
        assert set(maxes(sysfs).values()) == {MAX} and not capper.has_recorded()

    def test_a_refused_linux_limit_leaves_nothing_capped(self, tmp_path):
        r = fmax_floor.apply_fmax(FakeZen(), 3550, FreqCapper(tmp_path / "none", tmp_path / "c.json"))
        assert not r.ok and "Linux clock limit 3550 MHz failed" in r.message

    def test_dry_run_touches_no_cpu(self, capper, sysfs):
        zen = FakeZen()
        zen.dry_run = True
        assert fmax_floor.apply_fmax(zen, 3550, capper).ok
        assert set(maxes(sysfs).values()) == {MAX} and not capper.has_recorded()


class TestComposesWithTestCaps:
    def test_a_test_cap_under_the_ceiling_restores_to_the_ceiling(self, capper, sysfs):
        fmax_floor.apply_fmax(FakeZen(), 3550, capper)
        assert capper.apply((0, 16), 50) is None
        assert maxes(sysfs)[0] == MAX // 2
        assert capper.restore((0, 16))
        assert set(maxes(sysfs).values()) == {3_550_000}
        assert fmax_floor.lift(capper)
        assert set(maxes(sysfs).values()) == {MAX}

    def test_lifting_the_ceiling_keeps_a_live_test_cap(self, capper, sysfs):
        fmax_floor.apply_fmax(FakeZen(), 3550, capper)
        capper.apply((0, 16), 50)
        assert fmax_floor.lift(capper)
        assert maxes(sysfs)[0] == MAX // 2 and maxes(sysfs)[1] == MAX
        assert capper.restore() and set(maxes(sysfs).values()) == {MAX}


class TestStartup:
    def test_kept_while_the_smu_still_sits_at_the_floor(self, capper, sysfs, tmp_path):
        fmax_floor.apply_fmax(FakeZen(), 3550, capper)
        msg = restore_stale(FreqCapper(sysfs, tmp_path / "caps.json"), keep_ceiling=lambda _k: True)
        assert msg and "kept" in msg
        assert set(maxes(sysfs).values()) == {3_550_000}

    def test_lifted_when_the_fmax_no_longer_stands(self, capper, sysfs, tmp_path):
        fmax_floor.apply_fmax(FakeZen(), 3550, capper)
        msg = restore_stale(FreqCapper(sysfs, tmp_path / "caps.json"), keep_ceiling=lambda _k: False)
        assert msg and "Lifted" in msg
        assert set(maxes(sysfs).values()) == {MAX}

    def test_lifted_after_a_reboot(self, capper, sysfs, tmp_path, monkeypatch):
        fmax_floor.apply_fmax(FakeZen(), 3550, capper)
        monkeypatch.setattr(freq_cap, "_boot_id", lambda: "another-boot")
        restore_stale(FreqCapper(sysfs, tmp_path / "caps.json"), keep_ceiling=lambda _k: True)
        assert set(maxes(sysfs).values()) == {MAX}

    def test_still_valid_reads_the_live_fmax(self):
        fmax_floor.learn(4000, 4150.0)
        zen = FakeZen()
        zen.fmax = 4150.0
        assert fmax_floor.ceiling_still_valid(3_550_000, zen)
        zen.fmax = 5187.0
        assert not fmax_floor.ceiling_still_valid(3_550_000, zen)
        assert not fmax_floor.ceiling_still_valid(4_200_000, FakeZen())

    def test_sync_lifts_after_a_rollback_to_stock(self, capper, sysfs):
        zen = FakeZen()
        fmax_floor.apply_fmax(zen, 3550, capper)
        zen.fmax = 5187.0  # rolled back
        assert fmax_floor.sync(zen, capper)
        assert set(maxes(sysfs).values()) == {MAX}


class TestWorkloadProfile:
    CPU = res.TuningResult("cpu-snap-1", "cpu", "T", offsets={"0": -20}, proven_fmax_mhz=4500.0)
    GPU = res.TuningResult("gpu-1", "gpu", "G", offsets={"igpu": -8}, proven_igpu_mhz=2400)

    def test_a_profile_below_the_floor_applies_the_same_way(self, capper, sysfs):
        fmax_floor.learn(4000, 4150.0)
        zen = FakeZen()
        igpu = MagicMock()
        igpu.set_max.return_value = (True, "ok")
        igpu.reset.return_value = (True, "ok")
        prof = wl.WorkloadProfile(
            name="Sustained", cpu_result=self.CPU.id, gpu_result=self.GPU.id, fmax_mhz=3550, igpu_max_mhz=2400
        )
        results = [res.stock_result("cpu"), self.CPU, res.stock_result("gpu"), self.GPU]
        plan = wl.plan_apply(prof, results)
        step = next(s for s in plan.steps if s.fmax is not None)
        assert "--fmax" in step.argv and step.argv[step.argv.index("--fmax") + 1] == "4150"
        assert "Linux clock limit 3550" in step.label
        rep = wl.apply(prof, zen, igpu, results, is_tuning=lambda: False, capper=capper)
        assert rep.ok, rep.message
        assert set(maxes(sysfs).values()) == {3_550_000}


class TestNoReadBackNoFloor:
    """Floor unknown and the SMU read-back unavailable: Apply keeps the limit
    the profile stores, the same one Use at boot applies."""

    def _zen(self):
        zen = FakeZen()
        zen.pbo_get = lambda: None  # no read-back
        return zen

    def test_the_stored_limit_is_kept(self, capper, sysfs):
        r = fmax_floor.apply_fmax(self._zen(), 3550, capper, stored_limit=3550)
        assert r.ok and r.limit_mhz == 3550
        assert set(maxes(sysfs).values()) == {3_550_000}

    def test_no_stored_limit_lifts_it(self, capper, sysfs):
        fmax_floor.apply_fmax(self._zen(), 3550, capper, stored_limit=3550)
        r = fmax_floor.apply_fmax(self._zen(), 4800, capper, stored_limit=None)
        assert r.ok and r.limit_mhz is None and set(maxes(sysfs).values()) == {MAX}

    def test_a_known_floor_ignores_the_stored_limit(self, capper, sysfs):
        fmax_floor.learn(4000, 4150.0)
        r = fmax_floor.apply_fmax(self._zen(), 4800, capper, stored_limit=3550)
        assert r.ok and r.limit_mhz is None

    def test_a_profile_apply_passes_its_stored_limit(self, capper, sysfs):
        prof = wl.WorkloadProfile("p", cpu_result=None, gpu_result=None, fmax_mhz=3550, igpu_set=False)
        prof.clock_limit_mhz = 3550
        prof.stapm_w = prof.slow_w = prof.fast_w = None
        prof.cores = None
        rep = wl.apply(prof, self._zen(), MagicMock(), [], is_tuning=lambda: False, capper=capper)
        assert rep.ok, rep.message
        assert set(maxes(sysfs).values()) == {3_550_000}


class VerifyingZen(FakeZen):
    """zensmu as it runs: a write below the floor fails its read-after-write
    check, zensmu puts the old value back, and the read-back as a normal user
    may be unavailable. Power limits above 100 W need --allow-extreme."""

    def __init__(self, readable: bool = True):
        super().__init__()
        self.readable = readable

    def run_write(self, args, allow_extreme=False, preview=False):
        self.calls.append((tuple(args), preview))
        if args[:2] == ["apu", "set"] and not allow_extreme:
            for flag in ("--stapm", "--slow", "--fast"):
                if flag in args and int(args[args.index(flag) + 1]) > 100:
                    return False, "error: value exceeds conservative safety threshold; pass --allow-extreme"
        if not preview and "--fmax" in args:
            want = float(args[args.index("--fmax") + 1])
            if want < self.floor:
                return False, (
                    "error: read-after-write verification failed for pbo.fmax_mhz: "
                    f"requested {want:g} MHz, hardware reports {self.floor:g} MHz"
                )
            self.fmax = want
        if not preview and list(args[:1]) == ["rollback"]:
            self.fmax = 5187.0
        return True, "ok"

    def pbo_get(self):
        return PboInfo(fmax_mhz=self.fmax) if self.readable else None


class TestVerificationRefusal:
    """zensmu refuses an Fmax below the floor through its own read-back check
    (exit code 1, "hardware reports <floor>"): that report teaches the floor,
    the SMU goes to the floor and Linux holds the requested clock."""

    @pytest.mark.parametrize("readable", [True, False])
    def test_the_refusal_teaches_the_floor_and_the_linux_limit_holds(self, capper, sysfs, readable):
        zen = VerifyingZen(readable)
        r = fmax_floor.apply_fmax(zen, 3650, capper, stored_limit=3650)
        assert r.ok, r.message
        assert zen.fmax_writes() == ["3650", "4150"]
        assert fmax_floor.floor_mhz() == 4150
        assert r.limit_mhz == 3650 and set(maxes(sysfs).values()) == {3_650_000}

    def test_other_failures_still_fail(self, capper, sysfs):
        zen = VerifyingZen()
        zen.run_write = lambda *a, **k: (
            False,
            "read-after-write verification failed: requested 5500, hardware reports 5150",
        )
        r = fmax_floor.apply_fmax(zen, 5500, capper)
        assert not r.ok and fmax_floor.floor_mhz() is None
        assert set(maxes(sysfs).values()) == {MAX}

    @pytest.mark.parametrize("extreme", [True, False])
    def test_a_user_profile_with_high_power_and_low_fmax_applies(self, capper, sysfs, extreme):
        # "MAX TDP + my CO": 132/142/154 W, Fmax 3650 below the floor, per-core CO,
        # iGPU cap above the proven clock (applied anyway).
        cpu = res.TuningResult("cpu-u", "cpu", "T", offsets={str(c): -45 for c in range(16)}, proven_fmax_mhz=5150.0)
        gpu = res.TuningResult("gpu-1", "gpu", "G", offsets={"igpu": -10}, proven_igpu_mhz=2600)
        results = [res.stock_result("cpu"), cpu, res.stock_result("gpu"), gpu]
        prof = wl.WorkloadProfile(
            "MAX TDP + my CO", cpu_result=cpu.id, gpu_result=gpu.id, fmax_mhz=3650, igpu_max_mhz=2750,
            stapm_w=132, slow_w=142, fast_w=154, mode="max-performance", cores=None, clock_limit_mhz=3650,
        )  # fmt: skip
        zen = VerifyingZen(readable=False)
        igpu = MagicMock()
        igpu.set_max.return_value = (True, "ok")
        igpu.reset.return_value = (True, "ok")
        rep = wl.apply(
            prof, zen, igpu, results, allow_unproven=True, allow_extreme=extreme, is_tuning=lambda: False,
            current=wl.CurrentState(5150.0, 2900, (120, 120, 140)), card_max_mhz=2900, capper=capper,
        )  # fmt: skip
        assert rep.ok, rep.message
        assert not any(a[:1] == ("rollback",) for a, _ in zen.calls)
        assert set(maxes(sysfs).values()) == {3_650_000}


class TestClockLimitForSaving:
    def test_never_rounds_up_and_is_clamped_to_the_hardware_maximum(self, sysfs, monkeypatch):
        monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: None)
        assert fmax_floor.hardware_max_mhz(sysfs) == MAX // 1000
        assert fmax_floor.stored_split(4800.6, base=sysfs) == (4800.6, 4800)
        assert fmax_floor.stored_split(9000, base=sysfs) == (9000, MAX // 1000)
        assert fmax_floor.stored_split(None, base=sysfs) == (None, None)
        monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: 4150)
        assert fmax_floor.stored_split(3400.7, base=sysfs) == (4150, 3400)
        assert fmax_floor.stored_split(4800, base=sysfs) == (4800, None)
