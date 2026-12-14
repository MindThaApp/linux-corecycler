"""ZenSmu wrapper and Power tab (subprocess always mocked)."""

from __future__ import annotations

import json
import subprocess
import sys as _sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from corecycler.power.zensmu import ZenSmu, parse_telemetry

FIXTURE = Path(__file__).parent / "fixtures" / "zensmu_telemetry.json"
RUN = "corecycler.power.zensmu.subprocess.run"


def _zen(**kw):
    return ZenSmu(binary="/usr/bin/zensmu", **kw)


def test_parse_fixture():
    r = parse_telemetry(FIXTURE.read_text())
    assert r is not None
    assert r.stapm_limit_w == pytest.approx(120, abs=0.1)
    assert r.fast_limit_w == 140.0
    assert r.slow_w is not None and r.tctl_c is not None


def test_missing_fields_are_none():
    r = parse_telemetry(json.dumps({"ppt_value_w": 5}))
    assert r.fast_w == 5.0 and r.stapm_w is None and r.tctl_c is None


def test_bad_json_is_none():
    assert parse_telemetry("not json") is None
    assert parse_telemetry("[1]") is None


def test_telemetry_runs_json_and_never_raises():
    ok = MagicMock(returncode=0, stdout=FIXTURE.read_text())
    with patch(RUN, return_value=ok) as run:
        assert _zen().telemetry() is not None
    assert run.call_args.args[0] == ["/usr/bin/zensmu", "telemetry", "--json"]
    with patch(RUN, side_effect=subprocess.TimeoutExpired("x", 5)):
        assert _zen().telemetry() is None
    with patch(RUN, return_value=MagicMock(returncode=0, stdout="garbage")):
        assert _zen().telemetry() is None


def test_missing_binary(monkeypatch):
    monkeypatch.delenv("CORECYCLER_ZENSMU_BIN", raising=False)
    with patch("corecycler.power.zensmu.shutil.which", return_value=None):
        z = ZenSmu()
        assert not z.available()
        assert z.telemetry() is None
        assert z.set_limits(50, 50, 50)[0] is False


def test_env_binary(monkeypatch, tmp_path):
    f = tmp_path / "zs"
    f.write_text("")
    monkeypatch.setenv("CORECYCLER_ZENSMU_BIN", str(f))
    assert ZenSmu().binary() == str(f)


def test_set_limits_argv():
    with patch(RUN, return_value=MagicMock(returncode=0, stdout="", stderr="")) as run:
        assert _zen().set_limits(60, 70, 80)[0]
        assert run.call_args.args[0] == [
            "/usr/bin/zensmu",
            "apu",
            "set",
            "--stapm",
            "60",
            "--slow",
            "70",
            "--fast",
            "80",
            "-y",
            "-q",
        ]
        _zen().set_limits(60, 70, 80, allow_extreme=True)
        assert run.call_args.args[0][-1] == "--allow-extreme"


def test_set_limits_failure_message():
    with patch(RUN, return_value=MagicMock(returncode=1, stdout="", stderr="denied")):
        assert _zen().set_limits(60, 70, 80) == (False, "denied")


@pytest.mark.parametrize("args", [(14, 50, 50), (50, 201, 50), (50, 50, 1000), (50.5, 50, 50)])
def test_range_validation(args):
    with patch(RUN) as run:
        assert _zen().set_limits(*args)[0] is False
        run.assert_not_called()


def test_dry_run_skips_subprocess():
    with patch(RUN) as run:
        assert _zen(dry_run=True).set_limits(60, 70, 80)[0] is True
        run.assert_not_called()


@pytest.mark.skipif(not hasattr(_sys.modules.get("PySide6", None), "__path__"), reason="needs PySide6")
def test_power_tab_disabled_without_zensmu(monkeypatch):
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    from corecycler.gui.power_tab import PowerTab

    monkeypatch.delenv("CORECYCLER_ZENSMU_BIN", raising=False)
    with patch("corecycler.power.zensmu.shutil.which", return_value=None):
        tab = PowerTab()
    assert not tab._apply_btn.isEnabled()
    assert not tab._spin["stapm"].isEnabled()
    assert not tab._missing.isHidden() or tab._missing.isVisibleTo(tab)
