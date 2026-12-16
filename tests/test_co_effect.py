"""CO effect check: all hardware is mocked."""

from __future__ import annotations

import contextlib
import os

import pytest

from corecycler.power import co_effect as ce
from corecycler.power.co_effect import CoEffectError, Snapshot


class Rig:
    """Fake machine: power/clock depend on the CO value last written."""

    def __init__(self, power_gain=0.0, clock_gain=0.0, jitter=0.0, sensors=True):
        self.co = 0
        self.t = 0.0
        self.energy = 0.0
        self.aperf = 0.0
        self.writes = []
        self.events = []
        self.power_gain, self.clock_gain, self.jitter, self.sensors = power_gain, clock_gain, jitter, sensors
        self.fail_write = False

    def write(self, vals):
        self.writes.append(dict(vals))
        if self.fail_write:
            return False
        self.co = next(iter(vals.values()))
        return True

    def sleep(self, s):
        self.t += s
        p = 20.0 * (1 - self.power_gain) if self.co < 0 else 20.0
        f = 5000.0 * (1 + self.clock_gain) if self.co < 0 else 5000.0
        j = self.jitter * (1, -1, 0.5)[((len(self.writes) - 1) // 2) % 3]
        self.energy += p * (1 + j) * s * 1e6
        self.aperf += f * 1e6 * s

    def sample(self):
        if not self.sensors:
            return Snapshot()
        return Snapshot(energy_uj=int(self.energy), aperf=int(self.aperf), temp_c=60.0)

    @contextlib.contextmanager
    def load(self, cpus):
        self.events.append(("load", list(cpus)))
        try:
            yield
        finally:
            self.events.append(("unload", None))


class Lock:
    def __init__(self):
        self.unlocked = False

    def unlock(self):
        self.unlocked = True


def run(rig, **kw):
    lock = kw.pop("lock", Lock())
    args = dict(
        seconds=4,
        rounds=3,
        writer=rig.write,
        sampler=rig.sample,
        load_runner=rig.load,
        lock_acquirer=lambda: lock,
        previous=lambda: {},
        proven=lambda: {},
        cores=lambda: [0, 1, 2, 3],
        cpu_for_core=lambda c: c,
        clock=lambda: rig.t,
        sleep=rig.sleep,
    )
    args.update(kw)
    core = args.pop("core_arg", None)
    offset = args.pop("offset", -30)
    return ce.measure_effect(core, offset, **args)


def test_ab_order_and_restore():
    rig = Rig(power_gain=0.06)
    res = run(rig, previous=lambda: {0: -10})
    seq = [list(w.values())[0] for w in rig.writes]
    assert seq[:-1] == [0, -30] * 3
    assert rig.writes[-1] == {0: -10}  # restored to the earlier shadow value
    assert rig.events[-1] == ("unload", None)
    assert res.verdict == ce.APPLIED


def test_restore_on_exception():
    rig = Rig()
    calls = []

    def boom(_):
        calls.append(1)
        raise RuntimeError("x")

    rig.sleep = lambda s: boom(s)
    with pytest.raises(RuntimeError):
        run(rig)
    assert rig.writes[-1] == {0: 0}
    assert rig.events[-1] == ("unload", None)


def test_other_cores_parked_and_restored():
    rig = Rig(power_gain=0.06)
    run(rig, core_arg=1, previous=lambda: {0: -20, 1: -5})
    assert rig.writes[0] == {1: 0, 0: 0}
    assert rig.writes[-1] == {1: -5, 0: -20}


def test_refuses_while_tuning():
    rig = Rig()
    with pytest.raises(CoEffectError, match="Tuning"):
        run(rig, lock=None)
    assert rig.writes == []


def test_lock_released():
    lock = Lock()
    run(Rig(power_gain=0.06), lock=lock)
    assert lock.unlocked


def test_offset_clamping():
    assert ce.clamp_offset(-45, None) == -30
    assert ce.clamp_offset(-30, -12) == -12
    assert ce.clamp_offset(-30, -40) == -30
    assert ce.clamp_offset(-30, None, all_core=True) == -20
    rig = Rig(power_gain=0.06)
    res = run(rig, offset=-45, proven=lambda: {0: -12})
    assert res.offset == -12 and res.warnings


def test_no_room_to_test():
    with pytest.raises(CoEffectError, match="no proven"):
        run(Rig(), proven=lambda: {0: 0})


def test_default_core_is_first_proven():
    assert ce.pick_core({3: -20, 5: -30, 1: 0}) == 3
    assert ce.pick_core({}) == 0


def test_all_core_capped_and_writes_all():
    rig = Rig(clock_gain=0.03)
    res = run(rig, all_core=True)
    assert res.offset == -20
    assert rig.writes[1] == {0: -20, 1: -20, 2: -20, 3: -20}
    assert rig.events[0] == ("load", [0, 1, 2, 3])
    assert res.verdict == ce.APPLIED


def test_not_applied_when_flat():
    res = run(Rig())
    assert res.verdict == ce.NOT_APPLIED


def test_unclear_when_noisy():
    res = run(Rig(power_gain=0.035, jitter=0.05))
    assert res.verdict == ce.UNCLEAR


def test_clock_signal_applies():
    assert run(Rig(clock_gain=0.03)).verdict == ce.APPLIED


def test_power_drop_with_clock_drop_not_credited():
    res = run(Rig(power_gain=0.10, clock_gain=-0.05))
    assert res.verdict != ce.APPLIED


def test_missing_sensors_unclear():
    res = run(Rig(sensors=False))
    assert res.verdict == ce.UNCLEAR and "sensor" in res.explanation


def test_write_failure_raises_and_restores():
    rig = Rig()
    rig.fail_write = True
    with pytest.raises(CoEffectError):
        run(rig)
    assert rig.events[-1] == ("unload", None)


def test_cli_exit_codes(monkeypatch, capsys):
    for verdict, code in ((ce.APPLIED, 0), (ce.NOT_APPLIED, 2), (ce.UNCLEAR, 3)):
        monkeypatch.setattr(
            ce, "measure_effect", lambda *a, v=verdict, **k: ce.CoEffectResult(0, -30, False, v, "because")
        )
        assert ce.cli_main(["--core", "0", "--offset", "-30"]) == code
    out = capsys.readouterr().out
    assert "Verdict" in out

    def fail(*a, **k):
        raise CoEffectError("busy")

    monkeypatch.setattr(ce, "measure_effect", fail)
    assert ce.cli_main([]) == 1


def test_summarize_energy_wrap():
    snaps = [
        Snapshot(energy_uj=990_000, energy_range_uj=1_000_000),
        Snapshot(energy_uj=10_000, energy_range_uj=1_000_000),
    ]
    s = ce.summarize(snaps, [0.0, 1.0])
    assert s.power_w == pytest.approx(0.02)


@pytest.mark.skipif(not os.environ.get("QT_QPA_PLATFORM"), reason="needs offscreen Qt")
def test_dialog_builds(qtbot=None):
    from PySide6.QtWidgets import QApplication

    from corecycler.gui.co_effect_dialog import CoEffectDialog

    QApplication.instance() or QApplication([])
    d = CoEffectDialog()
    res = ce.CoEffectResult(0, -30, False, ce.APPLIED, "ok")
    d._show_result(res)
    assert "Applied" in d._verdict.text()
    d._show_result("Tuning is running.")
    assert "Tuning" in d._verdict.text()


def test_per_core_limits_are_lifted_for_the_check_and_back_after_the_co_restore():
    rig = Rig(power_gain=0.06)
    order = []

    def write(vals):
        order.append(("co", dict(vals)))
        return rig.write(vals)

    res = run(
        rig,
        writer=write,
        previous=lambda: {0: -10},
        lift_limits=lambda: (order.append("lift"), (True, "lifted"))[1],
        put_back_limits=lambda: (order.append("back"), (True, ""))[1],
    )
    assert order[0] == "lift" and order[-1] == "back" and order[-2] == ("co", {0: -10})
    assert not ce.running() and res.verdict == ce.APPLIED


def test_the_check_refuses_when_the_limits_cannot_be_lifted():
    rig = Rig()
    lock = Lock()
    with pytest.raises(ce.CoEffectError, match="not starting"):
        run(rig, lock=lock, lift_limits=lambda: (False, "Per-core clock limits not set; not starting"))
    assert rig.writes == [] and lock.unlocked


def test_a_failed_put_back_is_a_warning_of_the_check():
    rig = Rig(power_gain=0.06)
    res = run(rig, put_back_limits=lambda: (False, "Per-core clock limits could not be put back"))
    assert "Per-core clock limits could not be put back" in res.warnings
