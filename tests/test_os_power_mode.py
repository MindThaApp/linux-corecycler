"""OS power mode (powerprofilesctl) and its place in profiles."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from corecycler.power import os_power_mode, zenwatt_profile
from corecycler.power.zenwatt_profile import Extras
from corecycler.profiles import results as res
from corecycler.profiles import workload as wl

EXE = "/usr/bin/powerprofilesctl"
FIX = Path(__file__).parent / "fixtures"


class Runner:
    def __init__(self, rc=0, out="", err="", exc=None):
        self.calls, self.rc, self.out, self.err, self.exc = [], rc, out, err, exc

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        if self.exc:
            raise self.exc
        return SimpleNamespace(returncode=self.rc, stdout=self.out, stderr=self.err)


def _which():
    return patch("corecycler.power.os_power_mode.shutil.which", return_value=EXE)


def test_get_set_and_modes():
    with _which():
        r = Runner(out="balanced\n")
        assert os_power_mode.get(r) == "balanced"
        assert r.calls[0][0] == [EXE, "get"] and r.calls[0][1]["timeout"] > 0
        r = Runner()
        assert os_power_mode.set_mode("performance", r)[0]
        assert r.calls[0][0] == [EXE, "set", "performance"]
        assert os_power_mode.modes(Runner(out="* balanced:\n  x\n\n  performance:\n  y\n")) == [
            "balanced",
            "performance",
        ]


def test_errors_never_raise():
    with _which():
        assert os_power_mode.get(Runner(rc=1, err="no")) is None
        assert os_power_mode.get(Runner(out="weird")) is None
        assert os_power_mode.get(Runner(exc=subprocess.TimeoutExpired("x", 1))) is None
        ok, msg = os_power_mode.set_mode("balanced", Runner(rc=1, err="denied"))
        assert not ok and msg == "denied"
        assert not os_power_mode.set_mode("balanced", Runner(exc=OSError("gone")))[0]
        r = Runner()
        assert not os_power_mode.set_mode("turbo", r)[0] and not r.calls
    with patch("corecycler.power.os_power_mode.shutil.which", return_value=None):
        assert not os_power_mode.available() and os_power_mode.get(Runner()) is None
        assert not os_power_mode.set_mode("balanced", Runner())[0]


def test_root_runs_directly_without_runuser():
    r = Runner()
    with _which(), patch("os.geteuid", return_value=0), patch.dict("os.environ", {"SUDO_USER": "alice"}):
        os_power_mode.set_mode("balanced", r)
    assert r.calls[0][0] == [EXE, "set", "balanced"]


def test_sidecar_round_trip_and_old_sidecar():
    ex = Extras(3550, 2600, "power-saver")
    assert zenwatt_profile.parse_sidecar(zenwatt_profile.sidecar_text(ex)) == ex
    old = json.dumps({"schema": 1, "cpu_clock_limit_mhz": 3550, "igpu_max_mhz": None})
    assert zenwatt_profile.parse_sidecar(old) == Extras(3550, None, None)
    bad = json.dumps({"schema": 1, "os_power_mode": "turbo"})
    try:
        zenwatt_profile.parse_sidecar(bad)
        raise AssertionError("accepted")
    except ValueError:
        pass


def _apply(tmp_path, extras):
    toml = tmp_path / "p.toml"
    toml.write_text((FIX / "zensmu_profile.toml").read_text())
    zenwatt_profile.sidecar_path(toml).write_text(zenwatt_profile.sidecar_text(extras))
    capper = MagicMock()
    igpu = MagicMock()
    igpu.read.return_value = None
    with (
        patch("corecycler.power.fmax_floor.lift", return_value=True),
        patch("corecycler.power.os_power_mode.set_mode", return_value=(True, "")) as setm,
    ):
        res = zenwatt_profile.apply_now(toml, lambda: True, MagicMock(), capper, igpu)
    return res, setm


def test_apply_sets_mode_last_and_skips_when_unset(tmp_path):
    res, setm = _apply(tmp_path, Extras(None, None, "performance"))
    assert res.ok and res.applied[-1] == "OS power mode Performance"
    setm.assert_called_once_with("performance")
    res, setm = _apply(tmp_path / "b", Extras(None, None, None)) if (tmp_path / "b").mkdir() is None else None
    assert res.ok and not setm.called


def test_apply_reports_failed_mode(tmp_path):
    toml = tmp_path / "p.toml"
    toml.write_text((FIX / "zensmu_profile.toml").read_text())
    zenwatt_profile.sidecar_path(toml).write_text(zenwatt_profile.sidecar_text(Extras(None, None, "balanced")))
    igpu = MagicMock()
    igpu.read.return_value = None
    with (
        patch("corecycler.power.fmax_floor.lift", return_value=True),
        patch("corecycler.power.os_power_mode.set_mode", return_value=(False, "denied")),
    ):
        res = zenwatt_profile.apply_now(toml, lambda: True, MagicMock(), MagicMock(), igpu)
    assert res.failed == ("OS power mode Balanced", "denied")


def test_capture_extras_reads_current_mode():
    with (
        patch("corecycler.power.fmax_floor.limit_mhz", return_value=None),
        patch("corecycler.power.os_power_mode.get", return_value="balanced"),
    ):
        assert zenwatt_profile.capture_extras(MagicMock(), None).os_power_mode == "balanced"


def _plan(p, tmp_path):
    stock = [res.stock_result("cpu"), res.stock_result("gpu")]
    return wl.plan_apply(p, stock, None, True, None, cpu_base=tmp_path)


def test_workload_profile_carries_mode(tmp_path):
    plan = _plan(wl.WorkloadProfile("Game", os_power_mode="performance"), tmp_path)
    assert [s.os_mode for s in plan.steps if s.os_mode] == ["performance"] and plan.steps[-1].os_mode
    assert not [s for s in _plan(wl.WorkloadProfile("X"), tmp_path).steps if s.os_mode]
    assert wl._clean_profile({"name": "Old"}).os_power_mode is None  # stored before the field existed
    assert wl._clean_profile({"name": "Bad", "os_power_mode": "turbo"}).os_power_mode is None
