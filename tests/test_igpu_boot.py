import os
import stat
import subprocess
from types import SimpleNamespace

import pytest

from corecycler.power import igpu_boot
from corecycler.power.igpu_boot import APPLY_SCRIPT, MARKER, IgpuBoot
from tests.test_igpu_clock import make


class Runner:
    def __init__(self, rc=0):
        self.calls = []
        self.rc = rc

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        assert isinstance(argv, list) and kw.get("timeout")
        return SimpleNamespace(returncode=self.rc, stdout="", stderr="boom" if self.rc else "")


def p(root, rel):
    return root / rel


def test_enable_writes_files_and_calls_systemctl(tmp_path):
    run = Runner()
    ok, _ = IgpuBoot(tmp_path, run).enable(2400, 5)
    assert ok
    conf = p(tmp_path, "etc/corecycler/igpu-clock.conf")
    assert conf.read_text() == f"{MARKER}\nMAX_MHZ=2400\nCHECK_MINUTES=5\n"
    script = p(tmp_path, "usr/local/lib/corecycler/igpu-clock-apply.sh")
    assert stat.S_IMODE(script.stat().st_mode) == 0o755 and script.read_text() == APPLY_SCRIPT
    units = p(tmp_path, "etc/systemd/system")
    for name in (
        "corecycler-igpu-clock.service",
        "corecycler-igpu-clock-resume.service",
        "corecycler-igpu-clock-check.service",
        "corecycler-igpu-clock-check.timer",
    ):
        assert stat.S_IMODE((units / name).stat().st_mode) == 0o644
        assert MARKER in (units / name).read_text()
    svc = (units / "corecycler-igpu-clock.service").read_text()
    assert "Type=oneshot" in svc and "ExecStart=/usr/local/lib/corecycler/igpu-clock-apply.sh\n" in svc
    assert "After=systemd-modules-load.service" in svc and "WantedBy=multi-user.target" in svc
    res = (units / "corecycler-igpu-clock-resume.service").read_text()
    assert "After=suspend.target hibernate.target hybrid-sleep.target suspend-then-hibernate.target" in res
    assert "WantedBy=suspend.target hibernate.target" in res
    assert "igpu-clock-apply.sh --check" in (units / "corecycler-igpu-clock-check.service").read_text()
    timer = (units / "corecycler-igpu-clock-check.timer").read_text()
    assert "OnBootSec=2min" in timer and "OnUnitActiveSec=5min" in timer and "AccuracySec=30s" in timer
    assert run.calls == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", "corecycler-igpu-clock.service", "corecycler-igpu-clock-resume.service"],
        ["systemctl", "enable", "--now", "corecycler-igpu-clock-check.timer"],
    ]
    assert not list(tmp_path.rglob(".*.tmp"))


@pytest.mark.parametrize("bad", [0, 99, 10001, "2400", 2400.0, True, None])
def test_enable_validates_mhz(tmp_path, bad):
    run = Runner()
    assert not IgpuBoot(tmp_path, run).enable(bad)[0]
    assert run.calls == [] and not list(tmp_path.rglob("*.conf"))


def test_enable_validates_interval(tmp_path):
    assert not IgpuBoot(tmp_path, Runner()).enable(2400, -1)[0]
    assert not IgpuBoot(tmp_path, Runner()).enable(2400, 5000)[0]


def test_zero_interval_no_timer(tmp_path):
    run = Runner()
    assert IgpuBoot(tmp_path, run).enable(2400, 0)[0]
    units = p(tmp_path, "etc/systemd/system")
    assert not (units / "corecycler-igpu-clock-check.timer").exists()
    assert not any(a == "--now" for c in run.calls if c[1] == "enable" for a in c)


def test_refuses_unmarked_file_and_writes_nothing(tmp_path):
    svc = p(tmp_path, "etc/systemd/system/corecycler-igpu-clock-resume.service")
    svc.parent.mkdir(parents=True)
    svc.write_text("[Unit]\nmine\n")
    run = Runner()
    ok, msg = IgpuBoot(tmp_path, run).enable(2400)
    assert not ok and "not managed" in msg
    assert svc.read_text() == "[Unit]\nmine\n" and run.calls == []
    assert not p(tmp_path, "etc/corecycler/igpu-clock.conf").exists()


def test_reenable_overwrites_own_files(tmp_path):
    b = IgpuBoot(tmp_path, Runner())
    assert b.enable(2400)[0] and b.enable(2000, 10)[0]
    assert "MAX_MHZ=2000" in p(tmp_path, "etc/corecycler/igpu-clock.conf").read_text()


def test_systemctl_failure_reported(tmp_path):
    ok, msg = IgpuBoot(tmp_path, Runner(rc=1)).enable(2400)
    assert not ok and "boom" in msg


def test_disable_removes_only_marked(tmp_path):
    b = IgpuBoot(tmp_path, Runner())
    b.enable(2400)
    mine = p(tmp_path, "etc/systemd/system/corecycler-igpu-clock-check.timer")
    mine.write_text("[Timer]\nuser edited\n")  # marker gone: must survive
    run = Runner()
    ok, _ = IgpuBoot(tmp_path, run).disable()
    assert ok and mine.exists()
    assert not p(tmp_path, "etc/corecycler/igpu-clock.conf").exists()
    assert not p(tmp_path, "usr/local/lib/corecycler/igpu-clock-apply.sh").exists()
    assert not p(tmp_path, "etc/systemd/system/corecycler-igpu-clock.service").exists()
    assert run.calls == [
        ["systemctl", "disable", "--now", "corecycler-igpu-clock-check.timer"],
        ["systemctl", "disable", "corecycler-igpu-clock.service", "corecycler-igpu-clock-resume.service"],
        ["systemctl", "daemon-reload"],
    ]


def test_status(tmp_path):
    assert IgpuBoot(tmp_path, Runner()).status() == (False, None, 5)
    IgpuBoot(tmp_path, Runner()).enable(2400, 7)
    run = Runner()
    st = IgpuBoot(tmp_path, run).status()
    assert st == (True, 2400, 7) and run.calls == [["systemctl", "is-enabled", "corecycler-igpu-clock.service"]]
    assert IgpuBoot(tmp_path, Runner(rc=1)).status() == (False, 2400, 7)


def test_status_ignores_unmarked_conf(tmp_path):
    c = p(tmp_path, "etc/corecycler/igpu-clock.conf")
    c.parent.mkdir(parents=True)
    c.write_text("MAX_MHZ=2400\n")
    assert IgpuBoot(tmp_path, Runner()).status().enabled is False


def test_dry_run_writes_nothing(tmp_path):
    run = Runner()
    b = IgpuBoot(tmp_path, run, dry_run=True)
    assert b.enable(2400)[0] and b.disable()[0]
    assert run.calls == [] and not list(tmp_path.rglob("*"))


def test_script_syntax():
    r = subprocess.run(["sh", "-n"], input=APPLY_SCRIPT, text=True, capture_output=True)
    assert r.returncode == 0, r.stderr


# --- run the script against a fake sysfs ---


def _env(tmp_path, mhz=2400, od=None, level="auto"):
    drm = tmp_path / "sys/class/drm"
    dev = make(drm)
    if od:
        (dev / "pp_od_clk_voltage").write_text(od)
    (dev / "power_dpm_force_performance_level").write_text(level + "\n")
    conf = tmp_path / "etc/corecycler/igpu-clock.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text(f"{MARKER}\nMAX_MHZ={mhz}\n")
    script = tmp_path / "apply.sh"
    script.write_text(APPLY_SCRIPT)
    trace = tmp_path / "trace"
    env = {
        **os.environ,
        "CORECYCLER_SYSFS_ROOT": str(tmp_path),
        "CORECYCLER_ETC_ROOT": str(tmp_path),
        "CORECYCLER_WAIT": "0",
        "CORECYCLER_TRACE": str(trace),
    }
    return dev, script, env, trace


def _run(script, env, *args):
    return subprocess.run(["sh", str(script), *args], env=env, capture_output=True, text=True, timeout=20)


def _trace(trace):
    return trace.read_text().splitlines() if trace.exists() else []


def test_script_applies_sequence(tmp_path):
    _, script, env, trace = _env(tmp_path)
    r = _run(script, env)
    assert r.returncode == 0, r.stderr
    assert _trace(trace) == [
        "power_dpm_force_performance_level manual",
        "pp_od_clk_voltage s 1 2400",
        "pp_od_clk_voltage c",
    ]


def test_script_out_of_range_resets(tmp_path):
    _, script, env, trace = _env(tmp_path, mhz=9000)
    r = _run(script, env)
    assert r.returncode == 1 and "outside" in r.stderr
    assert _trace(trace) == [
        "pp_od_clk_voltage r",
        "pp_od_clk_voltage c",
        "power_dpm_force_performance_level auto",
    ]


def test_script_write_failure_resets(tmp_path):
    dev, script, env, trace = _env(tmp_path)
    (dev / "power_dpm_force_performance_level").unlink()
    (dev / "power_dpm_force_performance_level").mkdir()  # writing a directory fails
    r = _run(script, env)
    assert r.returncode == 1
    assert _trace(trace)[0] == "power_dpm_force_performance_level manual"
    assert "pp_od_clk_voltage r" in _trace(trace)


def test_script_bad_conf_and_no_card(tmp_path):
    _, script, env, trace = _env(tmp_path)
    (tmp_path / "etc/corecycler/igpu-clock.conf").write_text("MAX_MHZ=24x0\n")
    assert _run(script, env).returncode == 1 and _trace(trace) == []
    (tmp_path / "etc/corecycler/igpu-clock.conf").write_text("MAX_MHZ=2400\n")
    env["CORECYCLER_SYSFS_ROOT"] = str(tmp_path / "nothing")
    r = _run(script, env)
    assert r.returncode == 1 and "no amdgpu" in r.stderr


def test_check_no_write_when_matching(tmp_path):
    od = "OD_SCLK:\n0:        600Mhz\n1:       2400Mhz\nOD_RANGE:\nSCLK:     600Mhz       2900Mhz\n"
    _, script, env, trace = _env(tmp_path, od=od, level="manual")
    assert _run(script, env, "--check").returncode == 0
    assert _trace(trace) == []


def test_check_reapplies_on_drift(tmp_path):
    _, script, env, trace = _env(tmp_path)  # auto, 2900: drifted
    r = _run(script, env, "--check")
    assert r.returncode == 0 and "re-applied after drift (was auto, 2900 MHz)" in r.stderr
    assert _trace(trace)[1] == "pp_od_clk_voltage s 1 2400"


def test_check_drift_failure_resets(tmp_path):
    _, script, env, trace = _env(tmp_path, mhz=9000)
    r = _run(script, env, "--check")
    assert r.returncode == 1 and "pp_od_clk_voltage r" in _trace(trace)


def test_module_constants_sane():
    assert igpu_boot.MIN_MHZ < igpu_boot.MAX_MHZ
