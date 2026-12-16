#!/usr/bin/python3 -IS
"""zenwatt-helper: the one program ZenWatt runs as root, through pkexec.

This file is copied byte for byte to /usr/local/lib/zenwatt/zenwatt-helper
(root-owned, 0755) by the one-time setup, and only that copy is ever run as
root. It uses the system Python in isolated mode (-I -S: no user site, no
environment, no current directory on the path) and the standard library only,
so nothing the desktop user can write is loaded into the root process.

Fixed command set, every argument validated:

  version                 print the helper version
  install                 group + udev rule + boot unit + polkit files, then perms
  uninstall               undo everything install did
  perms                   give group zenwatt the hardware files now (idempotent)
  zensmu ARGS...          one zensmu hardware write from an allowlist
  zensmu-profile-apply F  apply a zensmu TOML profile owned by the caller
  zensmu-capture          print the live state as a zensmu TOML profile
  zensmu-persist ACTION   zensmu boot service: save/enable/disable/enforce-*
  system-write REL MODE F install one CoreCycler boot-service file (marker checked)
  system-remove REL       remove one CoreCycler boot-service file (marker checked)
  systemctl VERB ARGS     daemon-reload, or enable/disable/start/stop a corecycler-* unit
  power-mode MODE         powerprofilesctl set MODE

The caller is taken from PKEXEC_UID (set by pkexec), never from an argument.
"""

from __future__ import annotations

import contextlib
import grp
import hashlib
import os
import pwd
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HELPER_VERSION = 1
MARKER = "Managed by zenwatt-helper"
GROUP = "zenwatt"

LIB_DIR = "usr/local/lib/zenwatt"
HELPER_PATH = "/usr/local/lib/zenwatt/zenwatt-helper"
GROUP_CREATED = LIB_DIR + "/group-created"
UDEV_RULE = "etc/udev/rules.d/70-zenwatt.rules"
PERMS_UNIT = "etc/systemd/system/zenwatt-perms.service"
POLKIT_POLICY = "usr/share/polkit-1/actions/io.github.mindthaapp.zenwatt.policy"
POLKIT_RULES = "etc/polkit-1/rules.d/70-zenwatt.rules"
POLKIT_ACTION = "io.github.mindthaapp.zenwatt.helper"
UNIT_NAME = "zenwatt-perms.service"

SAFE_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
RUN_TIMEOUT_S = 120

# (path glob under root, group mode, stock mode). Only these files are touched.
SMU = "sys/kernel/ryzen_smu_drv"
PERM_FILES: tuple[tuple[str, int, int], ...] = (
    (SMU + "/smu_args", 0o660, 0o644),
    (SMU + "/rsmu_cmd", 0o660, 0o644),
    (SMU + "/mp1_smu_cmd", 0o660, 0o644),
    (SMU + "/hsmp_smu_cmd", 0o660, 0o644),
    (SMU + "/smn", 0o660, 0o644),
    ("sys/class/powercap/intel-rapl:*/energy_uj", 0o440, 0o400),
    ("sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_max_freq", 0o664, 0o644),
    ("sys/devices/system/cpu/cpu[0-9]*/online", 0o664, 0o644),
    ("sys/devices/system/cpu/smt/control", 0o664, 0o644),
)
# amdgpu only: checked through the device's driver link.
GPU_FILES: tuple[tuple[str, int, int], ...] = (
    ("pp_od_clk_voltage", 0o664, 0o644),
    ("power_dpm_force_performance_level", 0o664, 0o644),
)

UDEV_RULE_TEXT = f"""\
# ZenWatt hardware access for group {GROUP}. {MARKER}; do not edit.
# Re-applies the file permissions when the hardware files (re)appear.
ACTION=="add", SUBSYSTEM=="module", KERNEL=="ryzen_smu", RUN+="{HELPER_PATH} perms"
ACTION=="add", SUBSYSTEM=="drm", KERNEL=="card[0-9]*", RUN+="{HELPER_PATH} perms"
ACTION=="add", SUBSYSTEM=="powercap", KERNEL=="intel-rapl:0", RUN+="{HELPER_PATH} perms"
"""

PERMS_UNIT_TEXT = f"""\
# {MARKER}; do not edit.
[Unit]
Description=ZenWatt hardware access for group {GROUP}
After=systemd-modules-load.service systemd-udevd.service

[Service]
Type=oneshot
ExecStart={HELPER_PATH} perms

[Install]
WantedBy=multi-user.target
"""

POLKIT_POLICY_TEXT = f"""\
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE policyconfig PUBLIC "-//freedesktop//DTD PolicyKit Policy Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/PolicyKit/1/policyconfig.dtd">
<!-- {MARKER}; do not edit. -->
<policyconfig>
  <vendor>ZenWatt</vendor>
  <action id="{POLKIT_ACTION}">
    <description>Change CPU and GPU power settings with ZenWatt</description>
    <message>ZenWatt needs your password to change system settings for CPU power control</message>
    <defaults>
      <allow_any>auth_admin_keep</allow_any>
      <allow_inactive>auth_admin_keep</allow_inactive>
      <allow_active>auth_admin_keep</allow_active>
    </defaults>
    <annotate key="org.freedesktop.policykit.exec.path">{HELPER_PATH}</annotate>
  </action>
</policyconfig>
"""

# Members of the group may run the hardware-write commands without a password,
# in any session (remote desktops have no seat, so "active" is never true there).
# install, uninstall, zensmu-persist and the boot-service commands (write /etc)
# always ask for the admin password.
POLKIT_RULES_TEXT = f"""\
// ZenWatt hardware access for group {GROUP}. {MARKER}; do not edit.
polkit.addRule(function(action, subject) {{
    if (!subject.isInGroup("{GROUP}")) {{
        return polkit.Result.NOT_HANDLED;
    }}
    if (action.id == "{POLKIT_ACTION}") {{
        var cmd = action.lookup("command_line") || "";
        var free = ["zensmu ", "zensmu-profile-apply ", "power-mode "];
        for (var i = 0; i < free.length; i++) {{
            if (cmd.indexOf("{HELPER_PATH} " + free[i]) == 0) {{
                return polkit.Result.YES;
            }}
        }}
        if (cmd == "{HELPER_PATH} perms" || cmd == "{HELPER_PATH} zensmu-capture") {{
            return polkit.Result.YES;
        }}
        return polkit.Result.NOT_HANDLED;
    }}
    if (action.id == "org.freedesktop.UPower.PowerProfiles.switch-profile" ||
        action.id == "net.hadess.PowerProfiles.switch-profile") {{
        return polkit.Result.YES;
    }}
    return polkit.Result.NOT_HANDLED;
}});
"""

# --- zensmu argument allowlist ------------------------------------------

ZENSMU_COMMANDS = {
    ("co", "set"),
    ("co", "reset"),
    ("pbo", "set"),
    ("pbo", "reset"),
    ("apu", "set"),
    ("shaper", "set"),
    ("shaper", "reset"),
    ("reset",),
    ("rollback",),
}
BARE_FLAGS = {"-y", "-q", "--dry-run", "--allow-extreme", "--stock"}
_NUM = re.compile(r"^-?[0-9]{1,6}(\.[0-9]{1,3})?$")
_INT = re.compile(r"^-?[0-9]{1,4}$")
_CORES = re.compile(r"^[0-9]{1,3}=-?[0-9]{1,3}(,[0-9]{1,3}=-?[0-9]{1,3}){0,255}$")
_BANDS = re.compile(r"^(low|med|high)=-?[0-9]{1,3}(,(low|med|high)=-?[0-9]{1,3}){0,2}$")
VALUE_FLAGS: dict[str, object] = {
    "--all": _INT,
    "--core": _CORES,
    "--igpu": _INT,
    "--freq": ("min", "low", "med", "high", "max"),
    "--temp": _BANDS,
    "--mode": ("max-performance", "power-saving"),
}
for _f in [
    "--ppt",
    "--tdc",
    "--edc",
    "--tctl",
    "--scalar",
    "--fmax",
    "--stapm",
    "--stapm-time",
    "--slow",
    "--slow-time",
    "--fast",
    "--apu-slow",
    "--tdc-soc",
    "--edc-soc",
    "--apu-skin",
    "--dgpu-skin",
]:
    VALUE_FLAGS[_f] = _NUM
PERSIST_ACTIONS = ("save", "enable", "disable", "enforce-enable", "enforce-disable")
POWER_MODES = ("power-saver", "balanced", "performance")
TOOL_DIRS = ("/usr/bin", "/usr/local/bin", "/usr/sbin", "/bin")
PROFILE_MAX_BYTES = 256 * 1024


# Boot services (asked with the admin password every time, see the polkit rule).
APP_MARKER = "# Managed by CoreCycler"
SYSTEM_FILE = re.compile(
    r"^(etc/systemd/system/corecycler-[a-z0-9-]{1,60}\.(service|timer)"
    r"|etc/corecycler/[a-z0-9-]{1,60}\.conf"
    r"|usr/local/lib/corecycler/[a-z0-9-]{1,60}\.sh)$"
)
SYSTEM_MODES = {"644": 0o644, "755": 0o755}
SYSTEMCTL_VERBS = {"daemon-reload", "enable", "disable", "start", "stop", "restart", "reset-failed"}
SYSTEMCTL_FLAGS = {"--now", "--no-block"}
APP_UNIT = re.compile(r"^corecycler-[a-z0-9-]{1,60}\.(service|timer)$")


class HelperError(Exception):
    """A refused or failed command; the message goes to stderr."""


def validate_zensmu_args(args: list[str]) -> list[str]:
    """The argv after ``zensmu`` if every token is allowed, else HelperError."""
    for n in (2, 1):
        if tuple(args[:n]) in ZENSMU_COMMANDS:
            head, rest = args[:n], args[n:]
            break
    else:
        raise HelperError(f"zensmu command not allowed: {' '.join(args[:2]) or '(none)'}")
    out = list(head)
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in BARE_FLAGS:
            out.append(tok)
            i += 1
            continue
        rule = VALUE_FLAGS.get(tok)
        if rule is None or i + 1 >= len(rest):
            raise HelperError(f"zensmu argument not allowed: {tok!r}")
        val = rest[i + 1]
        ok = val in rule if isinstance(rule, tuple) else bool(rule.match(val))  # type: ignore[attr-defined]
        if not ok:
            raise HelperError(f"bad value for {tok}: {val!r}")
        out += [tok, val]
        i += 2
    return out


def validate_systemctl_args(args: list[str]) -> list[str]:
    if not args or args[0] not in SYSTEMCTL_VERBS:
        raise HelperError(f"systemctl verb not allowed: {args[:1]}")
    rest = args[1:]
    if args[0] == "daemon-reload" and rest:
        raise HelperError("daemon-reload takes no arguments")
    for tok in rest:
        if tok not in SYSTEMCTL_FLAGS and not APP_UNIT.match(tok):
            raise HelperError(f"systemctl argument not allowed: {tok!r}")
    if args[0] != "daemon-reload" and not any(APP_UNIT.match(t) for t in rest):
        raise HelperError("systemctl needs a CoreCycler unit")
    return list(args)


def _has_app_marker(text: str) -> bool:
    return any(line.strip() == APP_MARKER for line in text.splitlines())


def _app_file_ours(path: Path) -> bool:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        return _has_app_marker(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return False


def system_write(rel: str, mode: str, src: str, uid: int, root: Path) -> None:
    """Install one boot-service file the app generated (marker required on both sides)."""
    if not SYSTEM_FILE.match(rel) or mode not in SYSTEM_MODES:
        raise HelperError(f"path or mode not allowed: {rel} {mode}")
    text = read_caller_profile(src, uid).decode("utf-8")
    if not _has_app_marker(text):
        raise HelperError("file content lacks the CoreCycler marker line")
    dest = root / rel
    if dest.is_symlink() or (dest.exists() and not _app_file_ours(dest)):
        raise HelperError(f"/{rel} exists and was not written by ZenWatt; left alone")
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".zenwatt-", dir=dest.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, SYSTEM_MODES[mode])
        os.replace(tmp, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def system_remove(rel: str, root: Path) -> bool:
    if not SYSTEM_FILE.match(rel):
        raise HelperError(f"path not allowed: {rel}")
    dest = root / rel
    if not _app_file_ours(dest):
        return False
    dest.unlink()
    return True


def find_tool(name: str, root: Path) -> str:
    """A root-owned, not group/world-writable binary in a system directory."""
    for d in TOOL_DIRS:
        p = root / d.lstrip("/") / name
        try:
            st = p.stat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022:
            return str(p)
    raise HelperError(f"{name} not found as a root-owned program in {', '.join(TOOL_DIRS)}")


# --- file helpers --------------------------------------------------------


def _ours(path: Path) -> bool:
    """True when the path is a regular file that carries our marker."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        return MARKER in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def write_owned(path: Path, text: str, mode: int = 0o644) -> None:
    """Create or refresh one of our files; never replace a file we did not write."""
    if path.is_symlink() or (path.exists() and not _ours(path)):
        raise HelperError(f"{path} exists and was not written by ZenWatt; left alone")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".zenwatt-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def remove_owned(path: Path) -> bool:
    """Delete one of our files (marker checked); anything else is left alone."""
    if not _ours(path):
        return False
    path.unlink()
    return True


# --- permissions ---------------------------------------------------------


def _set(path: Path, gid: int, mode: int) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        os.chown(path, -1, gid, follow_symlinks=False)
        os.chmod(path, mode)
    except OSError:
        return False
    return True


def perm_targets(root: Path) -> list[tuple[Path, int, int]]:
    """Every existing file the group gets, with (group mode, stock mode)."""
    out: list[tuple[Path, int, int]] = []
    for pattern, grant, stock in PERM_FILES:
        out += [(p, grant, stock) for p in sorted(root.glob(pattern))]
    for dev in sorted(root.glob("sys/class/drm/card[0-9]*/device")):
        try:
            if os.path.basename(os.path.realpath(dev / "driver")) != "amdgpu":
                continue
        except OSError:
            continue
        out += [(dev / name, grant, stock) for name, grant, stock in GPU_FILES if (dev / name).exists()]
    return out


def apply_perms(root: Path, gid: int | None = None, restore: bool = False) -> int:
    """chgrp + chmod the fixed hardware files. Returns how many were set."""
    if gid is None:
        gid = 0 if restore else grp.getgrnam(GROUP).gr_gid
    n = 0
    for path, grant, stock in perm_targets(root):
        n += _set(path, gid, stock if restore else grant)
    return n


# --- install / uninstall -------------------------------------------------


def caller() -> pwd.struct_passwd:
    """The desktop user who ran pkexec. Root itself is refused."""
    raw = os.environ.get("PKEXEC_UID", "")
    if not raw.isdigit() or int(raw) == 0:
        raise HelperError("run through pkexec as the desktop user")
    return pwd.getpwuid(int(raw))


def install(user: str, root: Path, run=subprocess.run) -> list[str]:
    done: list[str] = []
    try:
        grp.getgrnam(GROUP)
    except KeyError:
        _run(run, ["groupadd", "--system", GROUP])
        write_owned(root / GROUP_CREATED, f"# {MARKER}\n{GROUP}\n")
        done.append(f"created group {GROUP}")
    _run(run, ["usermod", "-a", "-G", GROUP, user])
    done.append(f"added {user} to {GROUP}")
    write_owned(root / UDEV_RULE, UDEV_RULE_TEXT)
    write_owned(root / PERMS_UNIT, PERMS_UNIT_TEXT)
    write_owned(root / POLKIT_POLICY, POLKIT_POLICY_TEXT)
    write_owned(root / POLKIT_RULES, POLKIT_RULES_TEXT)
    done.append("installed udev rule, boot unit and polkit rule")
    _run(run, ["udevadm", "control", "--reload"], check=False)
    _run(run, ["systemctl", "daemon-reload"], check=False)
    _run(run, ["systemctl", "enable", UNIT_NAME], check=False)
    done.append(f"set {apply_perms(root)} hardware files to group {GROUP}")
    return done


def uninstall(user: str, root: Path, run=subprocess.run) -> list[str]:
    done: list[str] = []
    _run(run, ["systemctl", "disable", UNIT_NAME], check=False)
    for rel in (UDEV_RULE, PERMS_UNIT, POLKIT_POLICY, POLKIT_RULES):
        if remove_owned(root / rel):
            done.append(f"removed /{rel}")
    _run(run, ["udevadm", "control", "--reload"], check=False)
    _run(run, ["systemctl", "daemon-reload"], check=False)
    done.append(f"restored {apply_perms(root, restore=True)} hardware files to root")
    try:
        members = grp.getgrnam(GROUP).gr_mem
    except KeyError:
        members = []
    if user in members:
        _run(run, ["gpasswd", "-d", user, GROUP])
        done.append(f"removed {user} from {GROUP}")
    created = _ours(root / GROUP_CREATED)
    if created and not [m for m in members if m != user]:
        _run(run, ["groupdel", GROUP], check=False)
        done.append(f"deleted group {GROUP}")
    remove_owned(root / GROUP_CREATED)
    remove_owned(root / LIB_DIR / "zenwatt-helper")
    with contextlib.suppress(OSError):
        (root / LIB_DIR).rmdir()  # only when empty
    return done


def _run(run, argv: list[str], check: bool = True) -> None:
    try:
        r = run(argv, capture_output=True, text=True, timeout=RUN_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        if check:
            raise HelperError(f"{argv[0]} failed: {e}") from e
        return
    if check and r.returncode != 0:
        raise HelperError(f"{' '.join(argv)} failed: {(r.stderr or '').strip() or r.returncode}")


# --- zensmu / power mode -------------------------------------------------


def _exec(argv: list[str]) -> int:
    r = subprocess.run(argv, check=False, timeout=RUN_TIMEOUT_S)
    return r.returncode


def read_caller_profile(path: str, uid: int, max_bytes: int = PROFILE_MAX_BYTES) -> bytes:
    """Bytes of a regular file owned by ``uid``, opened without following links."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_size > max_bytes:
            raise HelperError("profile must be a regular file you own, under 256 KiB")
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read(max_bytes + 1)
    finally:
        os.close(fd)


def cmd_zensmu_profile_apply(rest: list[str], root: Path) -> int:
    if not rest:
        raise HelperError("zensmu-profile-apply needs a profile path")
    flags = rest[1:]
    if any(f not in BARE_FLAGS for f in flags):
        raise HelperError("only -y, -q, --dry-run and --allow-extreme may follow the profile")
    data = read_caller_profile(rest[0], caller().pw_uid)
    exe = find_tool("zensmu", root)
    with tempfile.TemporaryDirectory(prefix="zenwatt-") as tmp:  # root-only 0700
        prof = Path(tmp) / "profile.toml"
        prof.write_bytes(data)
        return _exec([exe, "profile", "apply", str(prof), *flags])


def cmd_zensmu_capture(root: Path) -> int:
    exe = find_tool("zensmu", root)
    with tempfile.TemporaryDirectory(prefix="zenwatt-") as tmp:
        out = Path(tmp) / "capture.toml"
        r = subprocess.run(
            [exe, "profile", "save", str(out), "-y", "-q"], capture_output=True, text=True, timeout=RUN_TIMEOUT_S
        )
        if r.returncode != 0:
            sys.stderr.write(r.stderr or r.stdout or "")
            return r.returncode
        sys.stdout.write(out.read_text(encoding="utf-8"))
    return 0


def main(argv: list[str]) -> int:
    os.environ["PATH"] = SAFE_PATH
    os.umask(0o022)
    root = Path("/")
    if not argv:
        sys.stderr.write(__doc__ or "")
        return 2
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "version" and not rest:
            print(HELPER_VERSION)
            return 0
        if os.geteuid() != 0:
            raise HelperError("must run as root (through pkexec)")
        if cmd == "perms" and not rest:
            print(f"set {apply_perms(root)} files")
            return 0
        if cmd in ("install", "uninstall") and not rest:
            user = caller().pw_name
            lines = install(user, root) if cmd == "install" else uninstall(user, root)
            print("\n".join(lines))
            return 0
        if cmd == "zensmu":
            return _exec([find_tool("zensmu", root), *validate_zensmu_args(rest)])
        if cmd == "zensmu-profile-apply":
            return cmd_zensmu_profile_apply(rest, root)
        if cmd == "zensmu-capture" and not rest:
            return cmd_zensmu_capture(root)
        if cmd == "zensmu-persist" and len(rest) == 1 and rest[0] in PERSIST_ACTIONS:
            return _exec([find_tool("zensmu", root), "persist", rest[0], "-y"])
        if cmd == "system-write" and len(rest) == 3:
            system_write(rest[0], rest[1], rest[2], caller().pw_uid, root)
            return 0
        if cmd == "system-remove" and len(rest) == 1:
            system_remove(rest[0], root)
            return 0
        if cmd == "systemctl":
            return _exec([find_tool("systemctl", root), *validate_systemctl_args(rest)])
        if cmd == "power-mode" and len(rest) == 1 and rest[0] in POWER_MODES:
            return _exec([find_tool("powerprofilesctl", root), "set", rest[0]])
        raise HelperError(f"command not allowed: {' '.join(argv)[:200]}")
    except HelperError as e:
        sys.stderr.write(f"zenwatt-helper: {e}\n")
        return 1
    except (OSError, KeyError, subprocess.SubprocessError) as e:
        sys.stderr.write(f"zenwatt-helper: {e}\n")
        return 1


def content_sha256() -> str:
    """Checksum of this file, the exact bytes the setup installs."""
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
