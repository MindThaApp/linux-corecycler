"""Hardware access without sudo: helper content, validation, detection, setup flow, gating."""

from __future__ import annotations

import ast
import hashlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import corecycler.access as access
from corecycler.access import setup
from corecycler.access import zenwatt_helper as h
from corecycler.power import zensmu as zs

REAL_USE_HELPER = access.use_helper
HELPER = h.HELPER_PATH


class Runner:
    """subprocess.run stand-in that records argv and answers per first args."""

    def __init__(self, answers=None, default=(0, "", "")):
        self.calls: list[list[str]] = []
        self.answers = answers or {}
        self.default = default

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        for key, ans in self.answers.items():
            if tuple(argv[: len(key)]) == key:
                code, out, err = ans(argv) if callable(ans) else ans
                return subprocess.CompletedProcess(argv, code, out, err)
        code, out, err = self.default
        return subprocess.CompletedProcess(argv, code, out, err)


@pytest.fixture
def fake_group(monkeypatch):
    """Group zenwatt exists with our own gid (so chgrp works without root)."""
    entry = SimpleNamespace(gr_name="zenwatt", gr_gid=os.getgid(), gr_mem=["alice"])
    monkeypatch.setattr(h.grp, "getgrnam", lambda name: entry)
    return entry


def _sysfs(root: Path) -> None:
    smu = root / h.SMU
    smu.mkdir(parents=True)
    for f in ("smu_args", "rsmu_cmd", "mp1_smu_cmd", "hsmp_smu_cmd", "smn", "pm_table"):
        (smu / f).write_text("0")
        (smu / f).chmod(0o644)
    rapl = root / "sys/class/powercap/intel-rapl:0"
    rapl.mkdir(parents=True)
    (rapl / "energy_uj").write_text("1")
    (rapl / "energy_uj").chmod(0o400)
    for c in (0, 1):
        cf = root / f"sys/devices/system/cpu/cpu{c}/cpufreq"
        cf.mkdir(parents=True)
        (cf / "scaling_max_freq").write_text("5000000")
        (cf / "scaling_max_freq").chmod(0o644)
    for card, drv in (("card0", "i915"), ("card1", "amdgpu")):
        drvdir = root / "sys/bus/pci/drivers" / drv
        drvdir.mkdir(parents=True, exist_ok=True)
        dev = root / "sys/class/drm" / card / "device"
        dev.mkdir(parents=True)
        (dev / "driver").symlink_to(drvdir)
        for f in ("pp_od_clk_voltage", "power_dpm_force_performance_level"):
            (dev / f).write_text("x")
            (dev / f).chmod(0o644)


# --- generated content --------------------------------------------------------


class TestContent:
    def test_rules_reference_only_the_installed_helper(self):
        for text in (h.UDEV_RULE_TEXT, h.PERMS_UNIT_TEXT, h.POLKIT_POLICY_TEXT, h.POLKIT_RULES_TEXT):
            assert h.MARKER in text
            assert "/usr/local/lib/zenwatt/zenwatt-helper" in text
            assert ".venv" not in text and "corecycler/main.py" not in text and "/home" not in text

    def test_udev_rule_covers_module_gpu_and_rapl(self):
        rule = h.UDEV_RULE_TEXT
        assert 'SUBSYSTEM=="module", KERNEL=="ryzen_smu"' in rule
        assert 'SUBSYSTEM=="drm"' in rule and 'SUBSYSTEM=="powercap"' in rule
        assert rule.count(f'RUN+="{HELPER} perms"') == 3

    def test_boot_unit_runs_perms_after_module_load(self):
        assert f"ExecStart={HELPER} perms" in h.PERMS_UNIT_TEXT
        assert "After=systemd-modules-load.service" in h.PERMS_UNIT_TEXT

    def test_polkit_policy_binds_the_helper_path(self):
        assert f'key="org.freedesktop.policykit.exec.path">{HELPER}<' in h.POLKIT_POLICY_TEXT
        assert "<allow_inactive>auth_admin_keep</allow_inactive>" in h.POLKIT_POLICY_TEXT

    def test_polkit_rules_free_only_hardware_writes(self):
        rules = h.POLKIT_RULES_TEXT
        assert 'subject.isInGroup("zenwatt")' in rules
        assert "subject.active" not in rules  # remote sessions have no seat
        for free in ('"zensmu "', '"zensmu-profile-apply "', '"power-mode "', 'perms"', 'zensmu-capture"'):
            assert free in rules
        for admin in ("install", "uninstall", "zensmu-persist", "system-write", "systemctl"):
            assert f'"{admin}' not in rules and f" {admin}" not in rules
        assert "org.freedesktop.UPower.PowerProfiles.switch-profile" in rules
        assert "net.hadess.PowerProfiles.switch-profile" in rules

    def test_helper_is_stdlib_only_and_isolated(self):
        src = Path(h.__file__).read_text()
        assert src.startswith("#!/usr/bin/python3 -IS\n")
        mods = set()
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Import):
                mods |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                mods.add((node.module or "").split(".")[0])
        assert mods <= set(sys.stdlib_module_names) | {"__future__"}

    def test_helper_refuses_without_root(self):
        r = subprocess.run(
            [sys.executable, "-I", "-S", h.__file__, "perms"], capture_output=True, text=True, timeout=30
        )
        assert r.returncode == 1 and "must run as root" in r.stderr

    def test_launcher_has_no_sudo_and_uses_sg_once(self):
        text = setup.launcher_script("$HOME/app", "$HOME/app/.venv/bin/python", {"CORECYCLER_TRUST_CO_WRITES": "1"})
        code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
        assert not any("sudo" in ln or "pkexec" in ln for ln in code)
        assert "exec sg zenwatt -c" in text and "ZENWATT_SG" in text
        assert 'APP="$HOME/app"' in text and 'CORECYCLER_TRUST_CO_WRITES="1" ' in text
        assert subprocess.run(["bash", "-n"], input=text, text=True, timeout=10).returncode == 0


# --- argument validation --------------------------------------------------------


class TestValidation:
    @pytest.mark.parametrize(
        "args",
        [
            zs.co_set_args(all_core=-10),
            zs.co_set_args(per_core={0: -5, 7: -20}, igpu=-3),
            zs.pbo_set_args({"ppt": 120, "fmax": 5100, "scalar": 2.5}),
            zs.apu_set_args({"stapm": 85, "fast": 120.5, "mode": "power-saving"}),
            zs.shaper_set_args(freq="max", temps={"low": -3, "high": -1}),
            zs.shaper_set_args(all_margin=-2),
            zs.CO_RESET,
            zs.PBO_RESET,
            zs.ROLLBACK,
            zs.RESET_STOCK,
        ],
    )
    def test_app_writes_pass(self, args):
        argv = [*args, "-y", "-q", "--allow-extreme"]
        assert h.validate_zensmu_args(argv) == argv

    @pytest.mark.parametrize(
        "args",
        [
            [],
            ["persist", "enable"],
            ["profile", "save", "/etc/shadow"],
            ["debug", "smu"],
            ["co", "set", "--sysfs-path", "/tmp/x"],
            ["co", "set", "--state-dir", "/tmp"],
            ["co", "set", "--all", "1; rm -rf /"],
            ["co", "set", "--core", "0=-5,../x"],
            ["apu", "set", "--mode", "turbo"],
            ["co", "set", "--all"],
            ["pbo", "set", "--ppt", "1e9"],
        ],
    )
    def test_everything_else_is_refused(self, args):
        with pytest.raises(h.HelperError):
            h.validate_zensmu_args(args)

    def test_systemctl_only_app_units(self):
        assert h.validate_systemctl_args(["daemon-reload"]) == ["daemon-reload"]
        assert h.validate_systemctl_args(["enable", "--now", "corecycler-igpu-clock-check.timer"])
        for bad in (["enable", "sshd.service"], ["mask", "corecycler-x.service"], ["disable", "--now"], []):
            with pytest.raises(h.HelperError):
                h.validate_systemctl_args(bad)

    def test_system_paths_cover_the_installers_only(self):
        from corecycler.power import boot_profile, igpu_boot

        ok = [
            igpu_boot._SCRIPT,
            igpu_boot._CONF,
            boot_profile._CONF,
            f"etc/systemd/system/{igpu_boot._TIMER}",
            "etc/systemd/system/corecycler-tuner.service",
        ]
        assert all(h.SYSTEM_FILE.match(p) for p in ok)
        for bad in (
            "etc/passwd",
            "etc/sudoers.d/corecycler",
            "etc/systemd/system/../../passwd",
            "etc/corecycler/a/b.conf",
        ):
            assert not h.SYSTEM_FILE.match(bad)


# --- install / uninstall / perms under a fake root -------------------------------------


class TestInstall:
    def test_install_writes_everything_and_grants_perms(self, tmp_path, fake_group):
        _sysfs(tmp_path)
        run = Runner()
        with patch.object(h.grp, "getgrnam", side_effect=[KeyError("zenwatt"), fake_group, fake_group]):
            done = h.install("alice", tmp_path, run)
        assert ["groupadd", "--system", "zenwatt"] in run.calls
        assert ["usermod", "-a", "-G", "zenwatt", "alice"] in run.calls
        assert ["systemctl", "enable", "zenwatt-perms.service"] in run.calls
        for rel in (h.UDEV_RULE, h.PERMS_UNIT, h.POLKIT_POLICY, h.POLKIT_RULES, h.GROUP_CREATED):
            p = tmp_path / rel
            assert h.MARKER in p.read_text() and (p.stat().st_mode & 0o777) == 0o644
        smu_args = tmp_path / h.SMU / "smu_args"
        assert smu_args.stat().st_mode & 0o777 == 0o660 and smu_args.stat().st_gid == os.getgid()
        assert (tmp_path / h.SMU / "pm_table").stat().st_mode & 0o777 == 0o644  # not in the list
        assert (tmp_path / "sys/class/powercap/intel-rapl:0/energy_uj").stat().st_mode & 0o777 == 0o440
        gpu = tmp_path / "sys/class/drm"
        assert (gpu / "card1/device/pp_od_clk_voltage").stat().st_mode & 0o777 == 0o664
        assert (gpu / "card0/device/pp_od_clk_voltage").stat().st_mode & 0o777 == 0o644  # not amdgpu
        assert any("granted" in d or "hardware files" in d for d in done)

    def test_install_never_replaces_a_foreign_file(self, tmp_path, fake_group):
        rule = tmp_path / h.UDEV_RULE
        rule.parent.mkdir(parents=True)
        rule.write_text("# someone else's rule\n")
        with pytest.raises(h.HelperError, match="not written by ZenWatt"):
            h.install("alice", tmp_path, Runner())
        assert rule.read_text() == "# someone else's rule\n"

    def test_uninstall_restores_and_removes_only_ours(self, tmp_path, fake_group):
        _sysfs(tmp_path)
        h.install("alice", tmp_path, Runner())
        h.write_owned(tmp_path / h.GROUP_CREATED, f"# {h.MARKER}\n")
        helper_copy = tmp_path / h.LIB_DIR / "zenwatt-helper"
        helper_copy.write_bytes(Path(h.__file__).read_bytes())
        foreign = tmp_path / h.LIB_DIR / "notes.txt"
        foreign.write_text("keep me")
        run = Runner()
        with patch.object(h.os, "chown"):  # restoring to root:root needs root
            h.uninstall("alice", tmp_path, run)
        for rel in (h.UDEV_RULE, h.PERMS_UNIT, h.POLKIT_POLICY, h.POLKIT_RULES, h.GROUP_CREATED):
            assert not (tmp_path / rel).exists()
        assert not helper_copy.exists() and foreign.read_text() == "keep me"
        assert (tmp_path / h.SMU / "smu_args").stat().st_mode & 0o777 == 0o644
        assert (tmp_path / "sys/class/powercap/intel-rapl:0/energy_uj").stat().st_mode & 0o777 == 0o400
        assert ["gpasswd", "-d", "alice", "zenwatt"] in run.calls
        assert ["groupdel", "zenwatt"] in run.calls  # we created it and alice was the only member

    def test_uninstall_keeps_a_group_it_did_not_create(self, tmp_path, fake_group):
        run = Runner()
        with patch.object(h.os, "chown"):
            h.uninstall("alice", tmp_path, run)
        assert ["groupdel", "zenwatt"] not in run.calls

    def test_caller_comes_from_pkexec_uid_never_root(self, monkeypatch):
        monkeypatch.delenv("PKEXEC_UID", raising=False)
        with pytest.raises(h.HelperError):
            h.caller()
        monkeypatch.setenv("PKEXEC_UID", "0")
        with pytest.raises(h.HelperError):
            h.caller()
        monkeypatch.setenv("PKEXEC_UID", str(os.getuid()))
        assert h.caller().pw_uid == os.getuid()


class TestSystemFiles:
    def _src(self, tmp_path, text, name="src.txt"):
        src = tmp_path / name
        src.write_text(text)
        return src

    def test_write_and_remove_marked_file(self, tmp_path):
        root = tmp_path / "root"
        src = self._src(tmp_path, "# Managed by CoreCycler\n[Unit]\n")
        h.system_write("etc/corecycler/boot-profile.conf", "644", str(src), os.getuid(), root)
        dest = root / "etc/corecycler/boot-profile.conf"
        assert dest.read_text().startswith("# Managed by CoreCycler") and dest.stat().st_mode & 0o777 == 0o644
        assert h.system_remove("etc/corecycler/boot-profile.conf", root) and not dest.exists()

    def test_refusals(self, tmp_path):
        root = tmp_path / "root"
        good = self._src(tmp_path, "# Managed by CoreCycler\n")
        with pytest.raises(h.HelperError):
            h.system_write("etc/passwd", "644", str(good), os.getuid(), root)
        with pytest.raises(h.HelperError, match="marker"):
            h.system_write(
                "etc/corecycler/x.conf", "644", str(self._src(tmp_path, "plain\n", "plain.txt")), os.getuid(), root
            )
        with pytest.raises(h.HelperError, match="own"):
            h.system_write("etc/corecycler/x.conf", "644", str(good), os.getuid() + 1, root)
        link = tmp_path / "link"
        link.symlink_to(good)
        with pytest.raises(OSError):
            h.system_write("etc/corecycler/x.conf", "644", str(link), os.getuid(), root)
        foreign = root / "etc/corecycler/y.conf"
        foreign.parent.mkdir(parents=True, exist_ok=True)
        foreign.write_text("not ours")
        with pytest.raises(h.HelperError, match="not written"):
            h.system_write("etc/corecycler/y.conf", "644", str(good), os.getuid(), root)
        assert not h.system_remove("etc/corecycler/y.conf", root) and foreign.exists()


# --- detection ---------------------------------------------------------------------


def _install_fake_helper(root: Path, data: bytes) -> None:
    lib = root / h.LIB_DIR
    lib.mkdir(parents=True)
    lib.chmod(0o755)
    (lib / "zenwatt-helper").write_bytes(data)
    (lib / "zenwatt-helper").chmod(0o755)


class TestDetect:
    def _detect(self, root, monkeypatch, *, euid=1000, in_process=False, listed=True, sha=None):
        g = SimpleNamespace(gr_gid=4242, gr_mem=["alice"] if listed else [])
        monkeypatch.setattr(access.grp, "getgrnam", lambda n: g)
        groups = [1000, 4242] if in_process else [1000]
        return access.detect(root, euid=euid, groups=groups, user="alice", owner=os.getuid(), expected_sha=sha or "x")

    def test_nothing_set_up_is_read_only(self, tmp_path, monkeypatch):
        monkeypatch.setattr(access.grp, "getgrnam", MagicMock(side_effect=KeyError))
        st = access.detect(tmp_path, euid=1000, groups=[1000], user="alice", owner=os.getuid())
        assert not st.ready and not st.setup_done and not st.helper_installed
        assert st.summary.startswith("Read-only")

    def test_root_is_always_ready(self, tmp_path, monkeypatch):
        st = self._detect(tmp_path, monkeypatch, euid=0)
        assert st.ready and st.is_root and "root" in st.summary

    def test_setup_done_needs_restart_until_the_group_is_active(self, tmp_path, monkeypatch):
        data = b"helper v1"
        _install_fake_helper(tmp_path, data)
        sha = hashlib.sha256(data).hexdigest()
        st = self._detect(tmp_path, monkeypatch, sha=sha)
        assert st.setup_done and st.needs_restart and not st.ready
        st = self._detect(tmp_path, monkeypatch, sha=sha, in_process=True)
        assert st.ready and not st.needs_restart

    def test_outdated_helper_needs_update(self, tmp_path, monkeypatch):
        _install_fake_helper(tmp_path, b"old helper")
        st = self._detect(tmp_path, monkeypatch, sha=hashlib.sha256(b"new").hexdigest(), in_process=True)
        assert st.needs_update and not st.ready and "update" in st.summary

    def test_writable_helper_is_not_trusted(self, tmp_path, monkeypatch):
        _install_fake_helper(tmp_path, b"h")
        (tmp_path / h.LIB_DIR / "zenwatt-helper").chmod(0o777)
        assert access.installed_helper(tmp_path, owner=os.getuid()) is None
        (tmp_path / h.LIB_DIR / "zenwatt-helper").chmod(0o755)
        assert access.installed_helper(tmp_path, owner=os.getuid()) is not None
        assert access.installed_helper(tmp_path, owner=0) is None  # not root-owned

    def test_file_capabilities(self, tmp_path, monkeypatch):
        _sysfs(tmp_path)
        st = self._detect(tmp_path, monkeypatch)
        assert st.smu_present and st.smu_writable and st.cpufreq_writable  # we own the fake files
        (tmp_path / h.SMU / "smu_args").chmod(0o444)
        assert not self._detect(tmp_path, monkeypatch).smu_writable

    def test_use_helper_is_none_for_root(self, monkeypatch):
        monkeypatch.setattr(access.os, "geteuid", lambda: 0)
        assert REAL_USE_HELPER() is None


# --- setup flow (pkexec mocked) -------------------------------------------------------------


class TestSetupFlow:
    def test_setup_runs_bootstrap_with_checksum_of_staged_file(self):
        seen = {}

        def answer(argv):
            src = Path(argv[-1])
            seen["sha_ok"] = hashlib.sha256(src.read_bytes()).hexdigest() == argv[-2]
            seen["mode"] = src.parent.stat().st_mode & 0o777
            seen["src"] = src
            return 0, "added alice to zenwatt\n", ""

        run = Runner({("pkexec",): answer})
        ok, msg = setup.run_setup(run, which=lambda n: "/usr/bin/" + n)
        assert ok and "alice" in msg
        argv = run.calls[0]
        assert argv[:6] == ["pkexec", "/usr/bin/python3", "-I", "-S", "-c", setup.BOOTSTRAP]
        assert seen["sha_ok"] and seen["mode"] == 0o700
        assert argv[-2] == access.helper_sha256()
        assert not seen["src"].exists() and not seen["src"].parent.exists()  # cleaned up

    def test_cancelled_password_prompt(self):
        ok, msg = setup.run_setup(Runner(default=(126, "", "")), which=lambda n: "/usr/bin/" + n)
        assert not ok and "Not authorized" in msg

    def test_missing_pkexec_runs_nothing(self):
        run = Runner()
        ok, msg = setup.run_setup(run, which=lambda n: None)
        assert not ok and "pkexec" in msg and not run.calls

    def test_bootstrap_refuses_a_wrong_checksum_before_touching_anything(self, tmp_path):
        src = tmp_path / "helper"
        src.write_bytes(b"evil")
        r = subprocess.run(
            [sys.executable, "-I", "-S", "-c", setup.BOOTSTRAP, "0" * 64, str(src)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode != 0 and "checksum mismatch" in r.stderr

    def test_uninstall_uses_installed_helper(self, monkeypatch):
        monkeypatch.setattr(access, "installed_helper", lambda *a, **k: Path(HELPER))
        run = Runner(default=(0, "removed\n", ""))
        assert setup.run_uninstall(run) == (True, "removed")
        assert run.calls == [["pkexec", HELPER, "uninstall"]]

    def test_restart_uses_sg(self, monkeypatch):
        monkeypatch.delenv("APPIMAGE", raising=False)
        argv = setup.restart_argv()
        assert argv[:3] == ["sg", "zenwatt", "-c"]
        monkeypatch.setenv("APPIMAGE", "/home/x/ZenWatt.AppImage")
        assert setup.restart_argv()[3].startswith("/home/x/ZenWatt.AppImage")


# --- routing of privileged commands ------------------------------------------------------------


@pytest.fixture
def with_helper(monkeypatch):
    monkeypatch.setattr(access, "use_helper", lambda root=None: Path(HELPER))


class TestRouting:
    def _zen(self):
        z = zs.ZenSmu(binary="/usr/bin/zensmu")
        z.binary = lambda: "/usr/bin/zensmu"  # type: ignore[method-assign]
        return z

    def test_write_goes_through_helper(self, with_helper):
        with patch("corecycler.power.zensmu.subprocess.run", side_effect=Runner()) as run:
            assert self._zen().run_write(zs.co_set_args(igpu=-5))[0]
        argv = run.call_args[0][0]
        assert argv[:4] == ["pkexec", HELPER, "zensmu", "co"] and argv[-2:] == ["-y", "-q"]

    def test_preview_stays_unprivileged(self, with_helper):
        with patch("corecycler.power.zensmu.subprocess.run", side_effect=Runner()) as run:
            self._zen().run_write(zs.co_set_args(igpu=-5), preview=True)
        assert run.call_args[0][0][0] == "/usr/bin/zensmu"

    def test_profile_apply_and_persist_map_to_their_commands(self, with_helper):
        assert zs.helper_write_argv(["profile", "apply", "/home/a/p.toml", "-y", "-q"]) == [
            "pkexec",
            HELPER,
            "zensmu-profile-apply",
            "/home/a/p.toml",
            "-y",
            "-q",
        ]
        assert zs.helper_write_argv(["persist", "enable", "-y", "-q"]) == ["pkexec", HELPER, "zensmu-persist", "enable"]

    def test_root_path_runs_zensmu_directly(self):
        # conftest: use_helper() is None, as for root or without the setup
        with patch("corecycler.power.zensmu.subprocess.run", side_effect=Runner()) as run:
            self._zen().run_write(zs.CO_RESET)
        assert run.call_args[0][0] == ["/usr/bin/zensmu", "co", "reset", "-y", "-q"]

    def test_boot_service_install_goes_through_helper(self, with_helper, monkeypatch):
        from corecycler.power.igpu_boot import IgpuBoot

        monkeypatch.setattr(os, "geteuid", lambda: 1000)
        staged: list[str] = []

        def answer(argv):
            if argv[2] == "system-write":
                staged.append(Path(argv[5]).read_text())
            return 0, "", ""

        run = Runner({("pkexec",): answer}, default=(1, "", ""))
        ok, msg = IgpuBoot(run=run).enable(2400, 5)
        assert ok, msg
        cmds = [c[2] for c in run.calls if c[0] == "pkexec"]
        assert "system-write" in cmds and "systemctl" in cmds
        assert all(c[1] == HELPER for c in run.calls if c[0] == "pkexec")
        assert all("# Managed by CoreCycler" in t for t in staged)
        # read-only queries stay unprivileged
        assert not any(c[:3] == ["pkexec", HELPER, "systemctl"] and c[3] == "is-enabled" for c in run.calls)

    def test_os_power_mode_falls_back_on_access_denied(self, with_helper):
        from corecycler.power import os_power_mode

        run = Runner(
            {("pkexec",): (0, "", "")},
            default=(1, "", "GDBus.Error:org.freedesktop.DBus.Error.AccessDenied: denied"),
        )
        with patch.object(os_power_mode, "_exe", return_value="/usr/bin/powerprofilesctl"):
            ok, _ = os_power_mode.set_mode("performance", run)
        assert ok and run.calls[-1] == ["pkexec", HELPER, "power-mode", "performance"]

    def test_os_power_mode_without_setup_says_so(self):
        from corecycler.power import os_power_mode

        run = Runner(default=(1, "", "AccessDenied"))
        with patch.object(os_power_mode, "_exe", return_value="/usr/bin/powerprofilesctl"):
            ok, msg = os_power_mode.set_mode("performance", run)
        assert not ok and "set up hardware access" in msg and len(run.calls) == 1


class TestKernelLog:
    def test_journal_fallback_when_dmesg_is_restricted(self):
        from corecycler.engine import detector

        journal = (
            "[  100.000000] kernel: boot line\n"
            "[  200.500000] kernel: [Hardware Error]: CPU:9 (1a:44:0) "
            "MC0_STATUS[Over|CE|MiscV|AddrV|-|-|SyndV|CECC|-|-|-]: 0xdc204000000d0175\n"
        )
        run = Runner({("journalctl",): (0, journal, "")}, default=(1, "", "Operation not permitted"))
        with (
            patch("corecycler.engine.detector.subprocess.run", side_effect=run),
            patch.object(detector.tools, "command_name", side_effect=lambda n: n),
        ):
            assert detector._get_dmesg_raw_timestamp() == 200.5
            lines = detector.read_kernel_log()
        assert lines[1].startswith("[  200.500000] [Hardware Error]: CPU:9")
        assert detector.classify_mce_line(lines[1].split("] ", 1)[1]) is not None


# --- GUI: dialog and read-only gating -------------------------------------------------------------

qt = pytest.importorskip("PySide6.QtWidgets")
import corecycler.gui.access_dialog as ad  # noqa: E402

REAL_ENSURE = ad.ensure_access


@pytest.fixture(scope="module")
def app():
    return qt.QApplication.instance() or qt.QApplication([])


def _state(**kw):
    base = dict(
        is_root=False,
        helper_installed=False,
        helper_current=False,
        group_exists=False,
        user_listed=False,
        process_in_group=False,
        smu_present=True,
        smu_writable=False,
        cpufreq_writable=False,
        rapl_readable=False,
        msr_readable=False,
    )
    base.update(kw)
    return access.AccessState(**base)


class TestDialog:
    def test_explains_and_offers_three_choices(self, app):
        dlg = ad.AccessSetupDialog(_state(), "apply a profile", background=False)
        text = dlg._intro.text()
        assert "zenwatt" in text and "ryzen_smu" in text and "password" in text
        assert dlg._note.text() == ad.SECURITY_NOTE and "power/voltage" in dlg._note.text()
        assert dlg.setup_btn.text() == "Set up" and dlg.later_btn.text() == "Not now"
        dlg.details_btn.click()
        assert dlg._details.isVisibleTo(dlg) and "/usr/local/lib/zenwatt/zenwatt-helper" in dlg._details.toPlainText()
        assert "CAP_SYS_RAWIO" in dlg._details.toPlainText()

    def test_set_up_runs_pkexec_flow_then_offers_restart(self, app, monkeypatch):
        calls = []
        dlg = ad.AccessSetupDialog(_state(), background=False, run_setup=lambda: calls.append(1) or (True, "ok"))
        monkeypatch.setattr(
            access, "detect", lambda: _state(helper_installed=True, helper_current=True, user_listed=True)
        )
        dlg.setup_btn.click()
        assert calls == [1] and dlg.result_ok
        assert dlg.setup_btn.text() == "Restart ZenWatt" and "next login" in dlg._intro.text()

    def test_failed_setup_stays_read_only(self, app):
        dlg = ad.AccessSetupDialog(_state(), background=False, run_setup=lambda: (False, "Not authorized"))
        dlg.setup_btn.click()
        assert not dlg.result_ok and "Not authorized" in dlg._status.text()

    def test_update_and_restart_variants(self, app):
        upd = ad.AccessSetupDialog(_state(helper_installed=True, user_listed=True), background=False)
        assert upd.setup_btn.text() == "Update"
        restarted = []
        rs = ad.AccessSetupDialog(
            _state(helper_installed=True, helper_current=True, user_listed=True),
            background=False,
            restart=lambda: restarted.append(1),
        )
        rs.setup_btn.click()
        assert restarted == [1]

    def test_remove_setup(self, app, monkeypatch):
        st = _state(helper_installed=True, helper_current=True, user_listed=True, process_in_group=True)
        dlg = ad.AccessSetupDialog(st, background=False, run_uninstall=lambda: (True, "removed"))
        assert dlg.remove_btn.isVisibleTo(dlg) and not dlg.setup_btn.isVisibleTo(dlg)
        monkeypatch.setattr(access, "detect", lambda: _state())
        dlg.remove_btn.click()
        assert "removed" in dlg._status.text()


class TestGate:
    def test_ready_passes_without_a_dialog(self, app, monkeypatch):
        monkeypatch.setattr(access, "detect", lambda: _state(is_root=True))
        with patch.object(ad.AccessSetupDialog, "exec") as ex:
            assert REAL_ENSURE(None, "x")
        ex.assert_not_called()

    def test_not_ready_shows_dialog_and_refuses(self, app, monkeypatch):
        monkeypatch.setattr(access, "detect", lambda: _state())
        with patch.object(ad.AccessSetupDialog, "exec", return_value=0) as ex:
            assert not REAL_ENSURE(None, "x")
        ex.assert_called_once()

    def test_lost_permissions_are_repaired(self, app, monkeypatch):
        st = _state(helper_installed=True, helper_current=True, user_listed=True, process_in_group=True)
        monkeypatch.setattr(access, "detect", lambda: st)
        with patch.object(ad.access_setup, "repair_perms") as rep:
            assert REAL_ENSURE(None, "x")
        rep.assert_called_once()

    def test_read_only_blocks_a_zensmu_write(self, app, monkeypatch):
        from corecycler.power.zensmu import ZenSmu

        monkeypatch.setattr(ad, "ensure_access", lambda parent, reason: False)
        from corecycler.gui.zensmu_tab import ZenSmuTab

        zen = MagicMock(spec=ZenSmu)
        zen.available.return_value = True
        zen.telemetry.return_value = None
        zen.pbo_get.return_value = None
        zen.persist_status.return_value = None
        zen.profile_list.return_value = []
        with patch("corecycler.gui.zensmu_tab.threading.Thread"):
            tab = ZenSmuTab(zen, capabilities=frozenset())
        assert tab._run_confirmed("APU limits", zs.CO_RESET) is False
        zen.run_write.assert_not_called()

    def test_group_lookup_failure_is_not_ready(self, monkeypatch):
        monkeypatch.setattr(access.grp, "getgrnam", MagicMock(side_effect=KeyError))
        assert not access.detect(Path("/nonexistent"), euid=1000, groups=[], user="a").ready
