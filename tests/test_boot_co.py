"""Per-core Curve Optimizer at boot goes through the app's own SMU driver, not ZenSMU."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from corecycler import access
from corecycler.access import zenwatt_helper as h
from corecycler.power import boot_profile, zenwatt_profile
from corecycler.power import zensmu as zs
from corecycler.power.boot_profile import BootProfileStatus
from corecycler.power.igpu_boot import IgpuBoot
from corecycler.profiles import workload as wl
from tests.test_one_password import ADMIN, Pkexec, as_user  # noqa: F401  (fixture)
from tests.test_zenwatt_profile import SPEC as TAB_SPEC
from tests.test_zenwatt_profile import YES, _select, tab  # noqa: F401  (fixture)

SPEC = MagicMock(python="/usr/bin/python3", pythonpath="/opt/app/src", owner="alice")
PROFILE = """schema = 1

[apu]
stapm_w = 60

[curve_optimizer]
igpu = -5

[curve_optimizer.per_core]
0 = -20
1 = -15
"""


class FakeSmu:
    """The app's SMU driver as Use at boot sees it: a per-core set on a Strix Halo."""

    def __init__(self, co_range=(-50, 10), has_set=True):
        self.commands = SimpleNamespace(set_co_cmd=0x4B if has_set else None, has_co=True, co_range=co_range)
        self.core_map_error = None


def _strix_halo(root: Path) -> None:
    """The fake root reads as a Strix Halo to the helper (driver codename and cpuinfo)."""
    smu = root / h.SMU
    smu.mkdir(parents=True, exist_ok=True)
    (smu / "codename").write_text("26\n")
    (root / "proc").mkdir(exist_ok=True)
    (root / "proc/cpuinfo").write_text("cpu family\t: 26\nmodel\t\t: 112\nmodel name\t: AMD Ryzen Max+ 395\n\n")


def _profile(tmp_path: Path, text: str = PROFILE) -> Path:
    toml = tmp_path / "profiles" / "Daily.toml"
    toml.parent.mkdir()
    toml.write_text(text)
    extras = zenwatt_profile.Extras(cpu_clock_limit_mhz=4000, igpu_set=False)
    zenwatt_profile.sidecar_path(toml).write_text(zenwatt_profile.sidecar_text(extras))
    return toml


def _use_at_boot(tmp_path, smu=None, text: str = PROFILE):
    root = tmp_path / "root"
    root.mkdir()
    _strix_halo(root)
    toml = _profile(tmp_path, text)
    run = Pkexec(root)
    ig, bp = IgpuBoot(root, run), boot_profile.BootProfile(root, run)
    bp.helper_too_old = lambda: False
    persisted: list[str] = []

    def persist(src=None):
        persisted.append(Path(src or toml).read_text())
        return True, "saved"

    res = zenwatt_profile.set_boot(toml, persist, ig, bp, SPEC, smu=smu if smu is not None else FakeSmu())
    return res, root, run, bp, persisted


# --- Use at boot ------------------------------------------------------------------------


def test_use_at_boot_keeps_per_core_co_out_of_zensmu_and_in_one_batch(tmp_path, as_user):  # noqa: F811
    res, root, run, bp, persisted = _use_at_boot(tmp_path)
    assert res.ok, res.message()
    # ZenSMU's boot profile: everything but the per-core CO.
    assert len(persisted) == 1
    data = tomllib.loads(persisted[0])
    assert data["curve_optimizer"] == {"igpu": -5} and data["apu"] == {"stapm_w": 60}
    # One privileged run for the boot files; the conf holds the checked offsets.
    assert run.privileged() == [["pkexec", ADMIN, "batch"]]
    assert "CORE_CO=0:-20,1:-15\n" in (root / h.BOOT_CONF).read_text()
    assert bp.status().core_co == {0: -20, 1: -15}
    assert (root / h.UNIT_DIR / h.CPU_CLOCK_UNIT).exists() and (root / h.UNIT_DIR / h.CPU_CLOCK_RESUME_UNIT).exists()
    assert ["enable", h.CPU_CLOCK_UNIT, h.CPU_CLOCK_RESUME_UNIT] in run.systemctl
    assert "zensmu-apply.service" in (root / h.UNIT_DIR / h.CPU_CLOCK_UNIT).read_text()


def test_without_the_app_route_zensmu_keeps_the_per_core_co(tmp_path, as_user):  # noqa: F811
    res, root, _run, bp, persisted = _use_at_boot(tmp_path, smu=FakeSmu(has_set=False))
    assert res.ok, res.message()
    assert tomllib.loads(persisted[0])["curve_optimizer"]["per_core"] == {"0": -20, "1": -15}
    assert "CORE_CO" not in (root / h.BOOT_CONF).read_text() and bp.status().core_co is None


def test_use_at_boot_refuses_co_past_the_chip_range_before_writing(tmp_path, as_user):  # noqa: F811
    res, root, run, _bp, persisted = _use_at_boot(tmp_path, text=PROFILE.replace("0 = -20", "0 = -60"))
    assert not res.ok and "-60" in res.message() and "-50 to 10" in res.message()
    assert persisted == [] and run.calls == [] and not (root / h.BOOT_CONF).exists()


def test_stop_at_boot_removes_the_co_record_in_one_batch(tmp_path, as_user):  # noqa: F811
    res, root, run, bp, _ = _use_at_boot(tmp_path)
    assert res.ok, res.message()
    run.calls.clear()
    stop = zenwatt_profile.run_steps_batched(
        [("ZenSMU boot service off", lambda: (True, "")), ("CPU clock limit at boot off", bp.disable)],
        unbatched=("ZenSMU boot service off",),
    )
    assert stop.ok, stop.message()
    assert run.privileged() == [["pkexec", ADMIN, "batch"]]
    assert not (root / h.BOOT_CONF).exists()
    assert not (root / h.UNIT_DIR / h.CPU_CLOCK_UNIT).exists()
    assert bp.status() == BootProfileStatus()


def test_an_older_helper_is_asked_to_update_first(tmp_path, as_user):  # noqa: F811
    root = tmp_path / "root"
    toml = _profile(tmp_path)
    run = Pkexec(root)
    bp = boot_profile.BootProfile(root, run)
    bp.helper_too_old = lambda: True
    persist = MagicMock(return_value=(True, ""))
    res = zenwatt_profile.set_boot(toml, persist, IgpuBoot(root, run), bp, SPEC, smu=FakeSmu())
    assert res.failed == ("Hardware access", boot_profile.HELPER_TOO_OLD)
    persist.assert_not_called()
    assert run.calls == []


# --- the helper's own checks ----------------------------------------------------------------


@pytest.mark.parametrize(
    "co",
    ["0:-60", "0:11", "0:-1.5", "0:abc", "0:-5,0:-6", "300:-5", "0=-5", "0:-5,", "-1:-5", "0:-5\nCPU=1"],
)
def test_the_helper_refuses_bad_offsets(tmp_path, co):
    _strix_halo(tmp_path)
    with pytest.raises(h.HelperError):
        h.render("boot-conf", ["Daily", "/x.toml", "", "", "", co], tmp_path)
    data = json.dumps(["system-install", "boot-conf", "Daily", "/x.toml", "", "", "", co]).encode() + b"\n"
    with pytest.raises(h.HelperError):
        h.cmd_batch(data, tmp_path, "alice", run=MagicMock())
    assert not (tmp_path / h.BOOT_CONF).exists()


def test_the_helper_refuses_co_on_an_unknown_cpu(tmp_path):
    with pytest.raises(h.HelperError, match="not supported"):
        h.render("boot-conf", ["Daily", "/x.toml", "", "", "", "0:-5"], tmp_path)


def test_the_helper_writes_checked_offsets(tmp_path):
    _strix_halo(tmp_path)
    [(rel, text, mode)] = h.render("boot-conf", ["Daily", "/x.toml", "", "", "", "1:-15,0:-50"], tmp_path)
    assert rel == h.BOOT_CONF and mode == 0o644 and "CORE_CO=0:-50,1:-15\n" in text
    assert boot_profile.parse_conf(text).core_co == {0: -50, 1: -15}


def test_the_app_refuses_non_integer_offsets(tmp_path):
    bp = boot_profile.BootProfile(tmp_path, MagicMock())
    for bad in ({0: -1.5}, {0: True}, {"0": -5}):
        ok, msg = bp.enable(
            "Daily", "/x.toml", None, None, python="/p", pythonpath="/s", owner="alice", core_co=bad, co_range=(-50, 10)
        )
        assert not ok and "whole numbers" in msg
    assert not (tmp_path / h.BOOT_CONF).exists()


# --- the boot entry point -------------------------------------------------------------------


def _trust_smu(tmp_path):
    from corecycler.smu.commands import CPUGeneration, get_commands
    from corecycler.smu.driver import RyzenSMU

    cmds = get_commands(CPUGeneration.ZEN5_STRIX_HALO)
    shadow = tmp_path / "co_shadow.json"
    smu = RyzenSMU(cmds, sysfs_path=tmp_path, trust_writes=True, shadow_path=shadow)
    return smu, cmds, shadow


def test_boot_apply_sends_the_offsets_through_the_driver_and_seeds_the_shadow(tmp_path):
    from corecycler.smu.driver import SMUResponse

    smu, cmds, shadow = _trust_smu(tmp_path)
    sent = []

    def send(cmd, args=(0,) * 6):
        sent.append((cmd, args[0] & 0xFFFF))
        return SMUResponse(True, (0,) * 6, b"")

    boot = BootProfileStatus("Daily", "/x.toml", None, None, None, False, {0: -20, 1: -15})
    with (
        patch.object(smu, "_send_command", side_effect=send),
        patch.object(smu, "check_writable", return_value=(True, "")),
        patch.object(boot_profile, "_apply_clock", return_value=0),  # no clock limits in this profile
    ):
        assert boot_profile.run(["apply"], MagicMock(), boot, smu_factory=lambda: smu) == 0
        assert sorted(sent) == sorted([(cmds.set_co_cmd, -20 & 0xFFFF), (cmds.set_co_cmd, -15 & 0xFFFF)])
        saved = json.loads(shadow.read_text())
        assert saved["offsets"] == {"0": -20, "1": -15} and saved["boot_id"]
        # The app's 5-minute re-apply (another driver, same shadow) holds the same values.
        app, _, _ = _trust_smu(tmp_path)
        assert app.shadow_offsets() == {0: -20, 1: -15}
        # After sleep the shadow is sent again.
        sent.clear()
        assert boot_profile.run(["resume"], MagicMock(), boot, smu_factory=lambda: smu) == 0
    assert sorted(sent) == sorted([(cmds.set_co_cmd, -20 & 0xFFFF), (cmds.set_co_cmd, -15 & 0xFFFF)])


def test_boot_apply_records_only_what_the_chip_took():
    smu = MagicMock()
    smu.set_co_offsets.return_value = [1]
    smu.shadow_offsets.return_value = {}
    boot = BootProfileStatus("Daily", "/x.toml", None, None, None, False, {0: -20, 1: -15})
    assert boot_profile.apply_co("apply", boot, lambda: smu) == 1
    smu.set_co_offsets.assert_called_once_with({0: -20, 1: -15})
    smu.remember_co.assert_called_once_with({0: -20})


def test_boot_apply_without_the_driver_or_with_a_bad_line_fails_cleanly():
    boot = BootProfileStatus("Daily", "/x.toml", None, None, None, False, {0: -20})
    assert boot_profile.apply_co("apply", boot, lambda: None) == 1
    factory = MagicMock()
    bad = boot_profile.parse_conf("PROFILE=Daily\nSOURCE=/x.toml\nCORE_CO=0:-20,0:-5\n")
    assert bad.co_invalid and bad.core_co is None
    assert boot_profile.apply_co("apply", bad, factory) == 1
    factory.assert_not_called()
    none = boot_profile.parse_conf("PROFILE=Daily\nSOURCE=/x.toml\n")
    assert boot_profile.apply_co("apply", none, factory) == 0
    factory.assert_not_called()


# --- the CLI ---------------------------------------------------------------------------------


def test_cli_profile_apply_uses_the_driver_path(monkeypatch):
    smu = FakeSmu()
    got = {}

    def fake_apply(prof, zen, ig, results, **kw):
        got.update(kw)
        return wl.ApplyReport(False, "stop here")

    monkeypatch.setattr(wl, "get_profile", lambda name: wl.WorkloadProfile(name))
    monkeypatch.setattr(wl, "current_state", lambda zen, ig: (wl.CurrentState(None, None, None), None))
    monkeypatch.setattr(wl, "list_results", lambda: [])
    monkeypatch.setattr(wl, "cli_smu", lambda: smu)
    monkeypatch.setattr(wl, "apply", fake_apply)
    assert wl.cli_apply("Daily") == 1
    assert got["smu"] is smu


# --- ZenSMU's boot profile through the helper -------------------------------------------------


def test_persist_from_a_profile_goes_on_stdin(monkeypatch, tmp_path):
    prof = tmp_path / "p.toml"
    prof.write_text("[apu]\nstapm_w = 60\n")
    monkeypatch.setattr(access, "use_helper", lambda root=None: Path(h.HW_PATH))
    monkeypatch.setattr(zs, "_helper_current", lambda: True)
    argv, stdin = zs.helper_write_argv(["persist", "save", "--from", str(prof), "--enable", "-y", "-q"])
    assert argv == ["pkexec", ADMIN, "zensmu-persist-save", "--enable"] and stdin == prof.read_text()
    # Past the soft limits: the extreme program (password every time), not admin.
    argv, _ = zs.helper_write_argv(["persist", "save", "--from", str(prof), "--enable", "-y", "-q", "--allow-extreme"])
    assert argv == ["pkexec", h.EXTREME_PATH, "zensmu-persist-save", "--enable", "--allow-extreme"]
    monkeypatch.setattr(zs, "_helper_current", lambda: False)  # an older helper: as before
    argv, stdin = zs.helper_write_argv(["persist", "save", "--from", str(prof), "--enable", "-y", "-q"])
    assert argv == ["pkexec", ADMIN, "zensmu-persist", "save"] and stdin is None


def test_the_helper_persist_save_takes_only_its_flags(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(h, "find_tool", lambda name, root: "/usr/bin/zensmu")
    monkeypatch.setattr(h, "_exec_smu", lambda argv, root: ran.append(argv) or 0)
    for flags in (["--stock"], ["--from", "/etc/shadow"], ["--enable", "--enable"]):
        with pytest.raises(h.HelperError):
            h.cmd_zensmu_persist_save(flags, b"[apu]\n", tmp_path, extreme=True)
    with pytest.raises(h.HelperError):
        h.cmd_zensmu_persist_save(["--enable"], b"", tmp_path, extreme=False)
    assert ran == []
    assert h.cmd_zensmu_persist_save(["--enable"], b"[apu]\n", tmp_path, extreme=False) == 0
    [argv] = ran
    assert argv[:4] == ["/usr/bin/zensmu", "persist", "save", "--from"] and argv[5:] == ["--enable", "-y"]
    assert not Path(argv[4]).exists()  # the root-only copy is gone again
    # Only the admin and extreme programs have the command.
    with pytest.raises(h.HelperError):
        h.dispatch("hw", "zensmu-persist-save", [], tmp_path)


def test_admin_refuses_allow_extreme_and_extreme_takes_it(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(h, "find_tool", lambda name, root: "/usr/bin/zensmu")
    monkeypatch.setattr(h, "_exec_smu", lambda argv, root: ran.append(argv) or 0)
    monkeypatch.setattr(h, "read_stdin", lambda *a: b"[apu]\n")
    with pytest.raises(h.HelperError, match="zenwatt-extreme"):
        h.dispatch("admin", "zensmu-persist-save", ["--enable", "--allow-extreme"], tmp_path)
    assert ran == []
    assert h.dispatch("extreme", "zensmu-persist-save", ["--enable", "--allow-extreme"], tmp_path) == 0
    assert ran[0][5:] == ["--enable", "--allow-extreme", "-y"]
    assert h.dispatch("admin", "zensmu-persist-save", ["--enable"], tmp_path) == 0
    assert ran[1][5:] == ["--enable", "-y"]


# --- the Power & Clocks tab ---------------------------------------------------------------------


@pytest.fixture
def no_profile_copy(monkeypatch):
    """The one-time profile copy would leave its marker in the shared test HOME."""
    from corecycler.profiles import store

    monkeypatch.setattr(store, "migrate", lambda *a, **k: None)


def test_tab_use_at_boot_hands_zensmu_a_copy_without_per_core_co(no_profile_copy, tab, tmp_path):  # noqa: F811
    from PySide6.QtWidgets import QMessageBox

    _strix_halo(tmp_path / "root")
    tab._smu = lambda: FakeSmu()
    toml = tmp_path / "profiles" / "daily.toml"
    toml.parent.mkdir(exist_ok=True)
    toml.write_text(PROFILE)
    _select(tab, toml)
    seen = []

    def write(args, **kw):
        seen.append((args, Path(args[3]).read_text()))
        return True, "planned"

    tab._zen.run_write.side_effect = write
    with (
        patch(YES, return_value=QMessageBox.StandardButton.Yes),
        patch("corecycler.service_install.current_spec", return_value=TAB_SPEC),
    ):
        tab._use_at_boot()
    assert len(seen) == 2  # the dry run, then the real save
    for args, text in seen:
        assert args[3] != str(toml) and "per_core" not in text and "stapm_w = 60" in text
    assert tab._boot_profile.status().core_co == {0: -20, 1: -15}
