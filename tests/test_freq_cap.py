"""Clock caps through cpufreq scaling_max_freq: math, record-before-write, restore."""

from __future__ import annotations

import json
import os

import pytest

from corecycler.engine import freq_cap
from corecycler.engine.freq_cap import FreqCapper, restore_stale, target_khz

MAX = 5_187_500
MIN = 625_000
_REAL_DEFAULT_PATH = freq_cap.default_state_path  # before the autouse isolation swaps it


def make_sysfs(tmp_path, cpus=(0, 16), *, scaling_min: int | None = 2_000_000, current: int = MAX):
    base = tmp_path / "cpu"
    for cpu in cpus:
        d = base / f"cpu{cpu}" / "cpufreq"
        d.mkdir(parents=True)
        (d / "cpuinfo_max_freq").write_text(f"{MAX}\n")
        (d / "cpuinfo_min_freq").write_text(f"{MIN}\n")
        (d / "scaling_max_freq").write_text(f"{current}\n")
        if scaling_min is not None:
            (d / "scaling_min_freq").write_text(f"{scaling_min}\n")
    return base


def read_max(base, cpu: int) -> int:
    return int((base / f"cpu{cpu}" / "cpufreq" / "scaling_max_freq").read_text())


@pytest.fixture
def capper(tmp_path):
    return FreqCapper(make_sysfs(tmp_path), tmp_path / "state" / "freq_caps.json")


class TestTargetMath:
    def test_percentage_of_the_hardware_maximum(self):
        assert target_khz(MAX, MIN, 80) == MAX * 80 // 100
        assert target_khz(MAX, MIN, 100) == MAX

    def test_never_below_the_minimum(self):
        assert target_khz(MAX, MIN, 10) == MIN
        assert target_khz(MAX, 3_000_000, 40) == 3_000_000

    def test_apply_clamps_to_scaling_min(self, tmp_path):
        base = make_sysfs(tmp_path, scaling_min=2_500_000)
        c = FreqCapper(base, tmp_path / "s.json")
        assert c.apply((0, 16), 40) is None
        assert read_max(base, 0) == 2_500_000

    def test_apply_clamps_to_cpuinfo_min_without_scaling_min(self, tmp_path):
        base = make_sysfs(tmp_path, scaling_min=None)
        c = FreqCapper(base, tmp_path / "s.json")
        assert c.apply((0,), 10) is None
        assert read_max(base, 0) == MIN


class TestApplyRestore:
    def test_cap_then_restore(self, capper, tmp_path):
        base = tmp_path / "cpu"
        assert capper.apply((0, 16), 60) is None
        assert read_max(base, 0) == read_max(base, 16) == MAX * 60 // 100
        assert capper.has_recorded()
        assert capper.restore() is True
        assert read_max(base, 0) == read_max(base, 16) == MAX
        assert not capper.state_file.exists()
        assert not capper.has_recorded()

    def test_originals_are_recorded_before_any_write(self, capper, monkeypatch):
        seen = []
        real_write = FreqCapper._write

        def spy(self, cpu, value):
            seen.append(json.loads(self.state_file.read_text()))
            real_write(self, cpu, value)

        monkeypatch.setattr(FreqCapper, "_write", spy)
        capper.apply((0, 16), 80)
        assert seen[0]["scaling_max_freq"] == {"0": MAX, "16": MAX}

    def test_a_cpu_already_below_the_target_is_left_alone(self, tmp_path):
        base = make_sysfs(tmp_path, current=2_100_000)
        c = FreqCapper(base, tmp_path / "s.json")
        assert c.apply((0,), 80) is None
        assert read_max(base, 0) == 2_100_000
        assert c.restore()
        assert read_max(base, 0) == 2_100_000

    def test_an_unrestored_cap_keeps_the_true_original(self, capper, tmp_path):
        base = tmp_path / "cpu"
        capper.apply((0,), 80)
        capper.apply((0,), 40)  # second cap before any restore
        capper.restore()
        assert read_max(base, 0) == MAX

    def test_restore_with_no_record_does_nothing(self, capper, tmp_path):
        assert capper.restore() is True
        assert read_max(tmp_path / "cpu", 0) == MAX

    def test_a_failed_restore_stays_recorded(self, capper, monkeypatch):
        capper.apply((0,), 60)

        def broken(self, cpu, value):
            raise OSError("EBUSY")

        monkeypatch.setattr(FreqCapper, "_write", broken)
        assert capper.restore() is False
        assert capper.has_recorded()


class TestRefusal:
    def test_unwritable_sysfs_refuses_and_changes_nothing(self, capper, tmp_path):
        if os.geteuid() == 0:
            pytest.skip("root ignores file modes")
        base = tmp_path / "cpu"
        (base / "cpu0" / "cpufreq" / "scaling_max_freq").chmod(0o444)
        reason = capper.apply((0, 16), 60)
        assert reason and "not writable" in reason
        assert read_max(base, 0) == read_max(base, 16) == MAX
        assert not capper.has_recorded()

    def test_missing_cpufreq_refuses(self, tmp_path):
        c = FreqCapper(tmp_path / "nothing", tmp_path / "s.json")
        assert "unreadable" in c.refusal((0,))
        assert c.apply((0,), 60) is not None

    def test_a_driver_that_ignores_the_limit_is_refused_and_restored(self, capper, tmp_path, monkeypatch):
        base = tmp_path / "cpu"
        real_write = FreqCapper._write

        def ignoring(self, cpu, value):
            if value != MAX:  # the driver keeps its maximum
                value = MAX
            real_write(self, cpu, value)

        monkeypatch.setattr(FreqCapper, "_write", ignoring)
        reason = capper.apply((0, 16), 60)
        assert reason and "did not honour" in reason
        assert read_max(base, 0) == MAX
        assert not capper.has_recorded()

    def test_a_write_error_midway_restores_the_cpus_already_capped(self, capper, tmp_path, monkeypatch):
        base = tmp_path / "cpu"
        real_write = FreqCapper._write

        def fail_second(self, cpu, value):
            if cpu == 16 and value != MAX:
                raise OSError("EINVAL")
            real_write(self, cpu, value)

        monkeypatch.setattr(FreqCapper, "_write", fail_second)
        reason = capper.apply((0, 16), 60)
        assert reason and "write failed" in reason
        assert read_max(base, 0) == read_max(base, 16) == MAX
        assert not capper.has_recorded()

    def test_an_unwritable_record_refuses_before_touching_sysfs(self, tmp_path, monkeypatch):
        base = make_sysfs(tmp_path)
        c = FreqCapper(base, tmp_path / "s.json")

        def no_disk(self, caps):
            raise OSError("read-only file system")

        monkeypatch.setattr(FreqCapper, "_save", no_disk)
        assert "cannot record" in c.apply((0,), 60)
        assert read_max(base, 0) == MAX


class TestStaleCapAtStartup:
    def test_a_cap_left_by_a_dead_run_is_restored(self, tmp_path):
        base = make_sysfs(tmp_path)
        state = tmp_path / "s.json"
        FreqCapper(base, state).apply((0, 16), 40)  # the run dies here
        assert read_max(base, 0) < MAX
        msg = restore_stale(FreqCapper(base, state))
        assert msg and "Restored" in msg
        assert read_max(base, 0) == read_max(base, 16) == MAX
        assert not state.exists()

    def test_nothing_recorded_means_no_message(self, tmp_path):
        assert restore_stale(FreqCapper(make_sysfs(tmp_path), tmp_path / "s.json")) is None

    def test_a_corrupt_record_is_ignored(self, tmp_path):
        state = tmp_path / "s.json"
        state.write_text("{not json")
        assert restore_stale(FreqCapper(make_sysfs(tmp_path), state)) is None

    def test_default_record_lives_with_the_other_user_state(self, monkeypatch, tmp_path):
        monkeypatch.setattr("corecycler.config.paths.user_home", lambda: tmp_path)
        assert _REAL_DEFAULT_PATH() == tmp_path / ".local" / "share" / "corecycler" / "freq_caps.json"
