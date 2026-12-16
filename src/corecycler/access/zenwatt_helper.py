#!/usr/bin/python3 -IS
"""zenwatt-helper: the only code ZenWatt runs as root, through pkexec.

The one-time setup copies this file to /usr/local/lib/zenwatt as three
root-owned 0755 programs, one per polkit action. Each copy differs only in the
ROLE line, baked in at install; a copy runs only from its own fixed path and
only its role's commands (the name it is started as decides nothing):

  zenwatt-hw       hardware writes; group zenwatt runs it without a password
                     perms | smu MAILBOX CMD A0..A5 | smn-read ADDR
                     zensmu ARGS... | zensmu-profile-apply [FLAGS] (TOML on stdin)
                     zensmu-capture | power-mode MODE
  zenwatt-extreme  the same zensmu writes with --allow-extreme (admin password)
  zenwatt-admin    system changes (admin password every time)
                     install [--remote] | uninstall | perms
                     system-write REL MODE (content on stdin) | system-remove REL
                     systemctl VERB ARGS | zensmu-persist ACTION

It runs on the system Python in isolated mode (-I -S) with the standard library
only, so nothing the desktop user can write is loaded into the root process.
Root never opens a path the caller names: file content arrives on stdin. The
caller is taken from PKEXEC_UID, never from an argument.
"""

from __future__ import annotations

import contextlib
import fcntl
import grp
import hashlib
import os
import pwd
import re
import stat
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

HELPER_VERSION = 2
MARKER = "Managed by zenwatt-helper"
GROUP = "zenwatt"

LIB_DIR = "usr/local/lib/zenwatt"
HW_PATH = "/usr/local/lib/zenwatt/zenwatt-hw"
EXTREME_PATH = "/usr/local/lib/zenwatt/zenwatt-extreme"
ADMIN_PATH = "/usr/local/lib/zenwatt/zenwatt-admin"
PROGRAMS = {"zenwatt-hw": "hw", "zenwatt-extreme": "extreme", "zenwatt-admin": "admin"}
ROLE_PATHS = {"hw": HW_PATH, "extreme": EXTREME_PATH, "admin": ADMIN_PATH}
# The setup bakes each installed copy's role into this one line; the name a
# copy is started as (argv[0], a symlink) never decides what it may do.
ROLE: str | None = None  # zenwatt-role
_ROLE_MARK = "  # zenwatt-role\n"


def role_line(role: str | None) -> bytes:
    """The exact source line holding ``role`` (None: an uninstalled copy)."""
    value = "None" if role is None else f'"{role}"'
    return f"ROLE: str | None = {value}{_ROLE_MARK}".encode()


def bake_role(data: bytes, role: str) -> bytes:
    """The helper's bytes with ``role`` baked in (what the setup installs)."""
    if role not in ROLE_PATHS or data.count(role_line(None)) != 1:
        raise HelperError("cannot bake the role into this helper")
    return data.replace(role_line(None), role_line(role), 1)


def unbake_role(data: bytes) -> bytes:
    """Undo bake_role, to compare an installed copy with the app's."""
    for role in ROLE_PATHS:
        if data.count(role_line(role)) == 1:
            return data.replace(role_line(role), role_line(None), 1)
    return data


LEGACY_HELPER = LIB_DIR + "/zenwatt-helper"  # version 1, one program for everything
GROUP_CREATED = LIB_DIR + "/group-created"
UDEV_RULE = "etc/udev/rules.d/70-zenwatt.rules"
PERMS_UNIT = "etc/systemd/system/zenwatt-perms.service"
POLKIT_POLICY = "usr/share/polkit-1/actions/io.github.mindthaapp.zenwatt.policy"
POLKIT_RULES = "etc/polkit-1/rules.d/70-zenwatt.rules"
ACTION_HW = "io.github.mindthaapp.zenwatt.hw"
ACTION_EXTREME = "io.github.mindthaapp.zenwatt.extreme"
ACTION_ADMIN = "io.github.mindthaapp.zenwatt.admin"
UNIT_NAME = "zenwatt-perms.service"
SMU_LOCK = "run/zenwatt-smu.lock"

SAFE_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
RUN_TIMEOUT_S = 120
STDIN_MAX_BYTES = 256 * 1024

# (path glob under root, group mode, stock mode). Only these files are touched.
# The SMU mailbox and smn files stay root-only: the app reaches them through
# the allowlisted "smu" and "smn-read" commands below.
SMU = "sys/kernel/ryzen_smu_drv"
PERM_FILES: tuple[tuple[str, int, int], ...] = (
    ("sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_max_freq", 0o664, 0o644),
    ("sys/devices/system/cpu/cpu[0-9]*/online", 0o664, 0o644),
)
# amdgpu only: checked through the device's driver link.
GPU_FILES: tuple[tuple[str, int, int], ...] = (
    ("pp_od_clk_voltage", 0o664, 0o644),
    ("power_dpm_force_performance_level", 0o664, 0o644),
)

UDEV_RULE_TEXT = f"""\
# ZenWatt hardware access for group {GROUP}. {MARKER}; do not edit.
# Re-applies the file permissions when the GPU (re)appears.
ACTION=="add", SUBSYSTEM=="drm", KERNEL=="card[0-9]*", RUN+="{HW_PATH} perms"
"""

PERMS_UNIT_TEXT = f"""\
# {MARKER}; do not edit.
[Unit]
Description=ZenWatt hardware access for group {GROUP}
After=systemd-modules-load.service systemd-udevd.service

[Service]
Type=oneshot
ExecStart={HW_PATH} perms

[Install]
WantedBy=multi-user.target
"""


def _action(action_id: str, path: str, description: str, message: str) -> str:
    return f"""\
  <action id="{action_id}">
    <description>{description}</description>
    <message>{message}</message>
    <defaults>
      <allow_any>auth_admin</allow_any>
      <allow_inactive>auth_admin</allow_inactive>
      <allow_active>auth_admin</allow_active>
    </defaults>
    <annotate key="org.freedesktop.policykit.exec.path">{path}</annotate>
  </action>
"""


POLKIT_POLICY_TEXT = (
    f"""\
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE policyconfig PUBLIC "-//freedesktop//DTD PolicyKit Policy Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/PolicyKit/1/policyconfig.dtd">
<!-- {MARKER}; do not edit. -->
<policyconfig>
  <vendor>ZenWatt</vendor>
"""
    + _action(
        ACTION_HW,
        HW_PATH,
        "Change CPU and GPU power settings with ZenWatt",
        "ZenWatt needs your password to change CPU power settings",
    )
    + _action(
        ACTION_EXTREME,
        EXTREME_PATH,
        "Apply CPU settings beyond the safe limits with ZenWatt",
        "ZenWatt needs the administrator password to apply settings beyond the safe limits",
    )
    + _action(
        ACTION_ADMIN,
        ADMIN_PATH,
        "Change ZenWatt system services and hardware access",
        "ZenWatt needs the administrator password to change system services",
    )
    + "</policyconfig>\n"
)


def polkit_rules_text(allow_remote: bool) -> str:
    """Group members run zenwatt-hw (and switch power-profiles-daemon modes)
    without a password from a local session, or from a process outside any
    login session (the tuner and boot services). A remote session counts only
    when the setup was run from one (``allow_remote``). Everything else keeps
    the policy's auth_admin."""
    return f"""\
// ZenWatt hardware access for group {GROUP}. {MARKER}; do not edit.
polkit.addRule(function(action, subject) {{
    var allowRemote = {"true" if allow_remote else "false"};
    if (!subject.isInGroup("{GROUP}")) {{
        return polkit.Result.NOT_HANDLED;
    }}
    if (!(subject.local || !subject.session || allowRemote)) {{
        return polkit.Result.NOT_HANDLED;
    }}
    if (action.id == "{ACTION_HW}" ||
        action.id == "org.freedesktop.UPower.PowerProfiles.switch-profile" ||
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
BARE_FLAGS = {"-y", "-q", "--dry-run", "--stock"}
EXTREME_FLAG = "--allow-extreme"
_NUM = re.compile(r"-?[0-9]{1,6}(\.[0-9]{1,3})?")
_INT = re.compile(r"-?[0-9]{1,4}")
_CORES = re.compile(r"[0-9]{1,3}=-?[0-9]{1,3}(,[0-9]{1,3}=-?[0-9]{1,3}){0,255}")
_BANDS = re.compile(r"(low|med|high)=-?[0-9]{1,3}(,(low|med|high)=-?[0-9]{1,3}){0,2}")
VALUE_FLAGS: dict[str, object] = {
    "--all": _INT,
    "--core": _CORES,
    "--igpu": _INT,
    "--freq": ("min", "low", "med", "high", "max"),
    "--temp": _BANDS,
    "--mode": ("max-performance", "power-saving"),
}
for _f in (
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
):
    VALUE_FLAGS[_f] = _NUM
PERSIST_ACTIONS = ("save", "enable", "disable", "enforce-enable", "enforce-disable")
POWER_MODES = ("power-saver", "balanced", "performance")
TOOL_DIRS = ("/usr/bin", "/usr/local/bin")

# Boot services (admin password every time).
APP_MARKER = "# Managed by CoreCycler"
SYSTEM_FILE = re.compile(
    r"(etc/systemd/system/corecycler-[a-z0-9-]{1,60}\.(service|timer)"
    r"|etc/corecycler/[a-z0-9-]{1,60}\.conf"
    r"|usr/local/lib/corecycler/[a-z0-9-]{1,60}\.sh)"
)
SYSTEM_MODES = {"644": 0o644, "755": 0o755}
SYSTEMCTL_VERBS = {"daemon-reload", "enable", "disable", "start", "stop", "restart", "reset-failed"}
SYSTEMCTL_FLAGS = {"--now", "--no-block"}
APP_UNIT = re.compile(r"corecycler-[a-z0-9-]{1,60}\.(service|timer)")
_NUMBER = re.compile(r"(0x[0-9a-fA-F]{1,8}|[0-9]{1,10})")

# Generated from corecycler/smu/commands.py; tests/test_access.py keeps them equal.
# (family, model_lo, model_hi, generation), first match wins.
SMU_MODELS: tuple[tuple[int, int, int, str], ...] = (
    (23, 49, 49, "ZEN2_CASTLE_PEAK"),
    (23, 0, 255, "ZEN2_MATISSE"),
    (25, 0, 15, "ZEN3_CHAGALL"),
    (25, 16, 31, "ZEN4_STORM_PEAK"),
    (25, 32, 47, "ZEN3_VERMEER"),
    (25, 64, 79, "ZEN3_REMBRANDT"),
    (25, 80, 95, "ZEN3_CEZANNE"),
    (25, 96, 111, "ZEN4_RAPHAEL"),
    (25, 116, 117, "ZEN4_PHOENIX"),
    (25, 112, 127, "ZEN4_PHOENIX2"),
    (26, 0, 15, "ZEN5_SHIMADA_PEAK"),
    (26, 32, 47, "ZEN5_STRIX_POINT"),
    (26, 64, 79, "ZEN5_GRANITE_RIDGE"),
    (26, 96, 111, "ZEN5_STRIX_POINT"),
    (26, 112, 127, "ZEN5_STRIX_HALO"),
)
# generation: ((co_min, co_max), ((mailbox, cmd, kind), ...), (fuse_addr, die_wide) or None)
SMU_TABLE: dict[str, tuple] = {
    "ZEN2_CASTLE_PEAK": (
        (0, 0),
        (
            ("rsmu", 0x53, "limit"),
            ("rsmu", 0x54, "limit"),
            ("rsmu", 0x55, "limit"),
            ("rsmu", 0x58, "scalar"),
            ("rsmu", 0x59, "get"),
            ("rsmu", 0x6C, "get"),
            ("rsmu", 0x6E, "get"),
        ),
        None,
    ),
    "ZEN2_MATISSE": (
        (0, 0),
        (
            ("rsmu", 0x53, "limit"),
            ("rsmu", 0x54, "limit"),
            ("rsmu", 0x55, "limit"),
            ("rsmu", 0x58, "scalar"),
            ("rsmu", 0x59, "get"),
            ("rsmu", 0x6C, "get"),
            ("rsmu", 0x6E, "get"),
        ),
        None,
    ),
    "ZEN3D_WARHOL": (
        (-30, 30),
        (
            ("mp1", 0x35, "co_set"),
            ("mp1", 0x36, "co_all"),
            ("mp1", 0x48, "co_get"),
            ("rsmu", 0x53, "limit"),
            ("rsmu", 0x54, "limit"),
            ("rsmu", 0x55, "limit"),
            ("rsmu", 0x58, "scalar"),
            ("rsmu", 0x6C, "get"),
            ("rsmu", 0x6E, "get"),
        ),
        (0x30081D98, False),
    ),
    "ZEN3_CEZANNE": (
        (-30, 30),
        (
            ("mp1", 0x54, "co_set"),
            ("mp1", 0x55, "co_all"),
            ("rsmu", 0xF, "get"),
            ("rsmu", 0x33, "limit"),
            ("rsmu", 0x38, "limit"),
            ("rsmu", 0x3A, "limit"),
            ("rsmu", 0x3F, "scalar"),
            ("rsmu", 0x42, "get"),
            ("rsmu", 0xC3, "co_get_slot"),
        ),
        (0x5D448, True),
    ),
    "ZEN3_CHAGALL": (
        (-30, 30),
        (
            ("mp1", 0x35, "co_set"),
            ("mp1", 0x36, "co_all"),
            ("mp1", 0x48, "co_get"),
            ("rsmu", 0x53, "limit"),
            ("rsmu", 0x54, "limit"),
            ("rsmu", 0x55, "limit"),
            ("rsmu", 0x58, "scalar"),
            ("rsmu", 0x59, "get"),
            ("rsmu", 0x6C, "get"),
            ("rsmu", 0x6E, "get"),
        ),
        (0x30081D98, False),
    ),
    "ZEN3_REMBRANDT": (
        (-30, 30),
        (
            ("mp1", 0x4B, "co_set"),
            ("mp1", 0x4C, "co_all"),
            ("rsmu", 0xF, "get"),
            ("rsmu", 0x2F, "co_get"),
            ("rsmu", 0x33, "limit"),
            ("rsmu", 0x38, "limit"),
            ("rsmu", 0x3A, "limit"),
            ("rsmu", 0x3E, "scalar"),
            ("rsmu", 0x42, "get"),
            ("rsmu", 0x47, "boost"),
        ),
        None,
    ),
    "ZEN3_VERMEER": (
        (-30, 30),
        (
            ("mp1", 0x35, "co_set"),
            ("mp1", 0x36, "co_all"),
            ("mp1", 0x48, "co_get"),
            ("rsmu", 0x53, "limit"),
            ("rsmu", 0x54, "limit"),
            ("rsmu", 0x55, "limit"),
            ("rsmu", 0x58, "scalar"),
            ("rsmu", 0x59, "get"),
            ("rsmu", 0x6C, "get"),
            ("rsmu", 0x6E, "get"),
        ),
        (0x30081D98, False),
    ),
    "ZEN4_DRAGON_RANGE": (
        (-50, 30),
        (
            ("rsmu", 0x6, "co_set"),
            ("rsmu", 0x7, "co_all"),
            ("rsmu", 0x56, "limit"),
            ("rsmu", 0x57, "limit"),
            ("rsmu", 0x58, "limit"),
            ("rsmu", 0x5B, "scalar"),
            ("rsmu", 0x6D, "get"),
            ("rsmu", 0x6E, "get"),
            ("rsmu", 0x70, "boost"),
            ("rsmu", 0xD5, "co_get"),
        ),
        (0x30081CD0, False),
    ),
    "ZEN4_PHOENIX": (
        (-50, 30),
        (
            ("mp1", 0x4B, "co_set"),
            ("mp1", 0x4C, "co_all"),
            ("rsmu", 0xF, "get"),
            ("rsmu", 0x33, "limit"),
            ("rsmu", 0x38, "limit"),
            ("rsmu", 0x3A, "limit"),
            ("rsmu", 0x3E, "scalar"),
            ("rsmu", 0x42, "get"),
            ("rsmu", 0x47, "boost"),
            ("rsmu", 0xE1, "co_get"),
        ),
        None,
    ),
    "ZEN4_PHOENIX2": (
        (-50, 30),
        (
            ("mp1", 0x4B, "co_set"),
            ("mp1", 0x4C, "co_all"),
            ("rsmu", 0xF, "get"),
            ("rsmu", 0x33, "limit"),
            ("rsmu", 0x38, "limit"),
            ("rsmu", 0x3A, "limit"),
            ("rsmu", 0x3E, "scalar"),
            ("rsmu", 0x42, "get"),
            ("rsmu", 0x47, "boost"),
            ("rsmu", 0xE1, "co_get"),
        ),
        None,
    ),
    "ZEN4_RAPHAEL": (
        (-50, 30),
        (
            ("rsmu", 0x6, "co_set"),
            ("rsmu", 0x7, "co_all"),
            ("rsmu", 0x56, "limit"),
            ("rsmu", 0x57, "limit"),
            ("rsmu", 0x58, "limit"),
            ("rsmu", 0x5B, "scalar"),
            ("rsmu", 0x6D, "get"),
            ("rsmu", 0x6E, "get"),
            ("rsmu", 0x70, "boost"),
            ("rsmu", 0xD5, "co_get"),
        ),
        (0x30081CD0, False),
    ),
    "ZEN4_STORM_PEAK": (
        (-50, 30),
        (
            ("rsmu", 0x6, "co_set"),
            ("rsmu", 0x7, "co_all"),
            ("rsmu", 0x56, "limit"),
            ("rsmu", 0x57, "limit"),
            ("rsmu", 0x58, "limit"),
            ("rsmu", 0x5B, "scalar"),
            ("rsmu", 0x6D, "get"),
            ("rsmu", 0x6E, "get"),
            ("rsmu", 0x70, "boost"),
            ("rsmu", 0xD5, "co_get"),
        ),
        (0x30081D98, False),
    ),
    "ZEN5_GRANITE_RIDGE": (
        (-50, 10),
        (
            ("rsmu", 0x6, "co_set"),
            ("rsmu", 0x7, "co_all"),
            ("rsmu", 0x56, "limit"),
            ("rsmu", 0x57, "limit"),
            ("rsmu", 0x58, "limit"),
            ("rsmu", 0x5B, "scalar"),
            ("rsmu", 0x6D, "get"),
            ("rsmu", 0x6E, "get"),
            ("rsmu", 0x70, "boost"),
            ("rsmu", 0xD5, "co_get"),
        ),
        (0x304A03DC, False),
    ),
    "ZEN5_SHIMADA_PEAK": (
        (-50, 10),
        (
            ("rsmu", 0x6, "co_set"),
            ("rsmu", 0x7, "co_all"),
            ("rsmu", 0x56, "limit"),
            ("rsmu", 0x57, "limit"),
            ("rsmu", 0x58, "limit"),
            ("rsmu", 0x5B, "scalar"),
            ("rsmu", 0x6D, "get"),
            ("rsmu", 0x6E, "get"),
            ("rsmu", 0x70, "boost"),
            ("rsmu", 0xA3, "co_get"),
        ),
        None,
    ),
    "ZEN5_STRIX_HALO": (
        (-50, 10),
        (
            ("mp1", 0x4B, "co_set"),
            ("mp1", 0x4C, "co_all"),
            ("rsmu", 0xF, "get"),
            ("rsmu", 0x33, "limit"),
            ("rsmu", 0x38, "limit"),
            ("rsmu", 0x3A, "limit"),
            ("rsmu", 0x3E, "scalar"),
            ("rsmu", 0x42, "get"),
            ("rsmu", 0x47, "boost"),
            ("rsmu", 0xAF, "co_get"),
        ),
        None,
    ),
    "ZEN5_STRIX_POINT": (
        (-50, 10),
        (
            ("mp1", 0x4B, "co_set"),
            ("mp1", 0x4C, "co_all"),
            ("rsmu", 0xF, "get"),
            ("rsmu", 0x33, "limit"),
            ("rsmu", 0x38, "limit"),
            ("rsmu", 0x3A, "limit"),
            ("rsmu", 0x3E, "scalar"),
            ("rsmu", 0x42, "get"),
            ("rsmu", 0x47, "boost"),
            ("rsmu", 0xAF, "co_get"),
        ),
        None,
    ),
}

SMU_MAILBOX_FILES = {"rsmu": "rsmu_cmd", "mp1": "mp1_smu_cmd"}
PBO_LIMIT_MIN, PBO_LIMIT_MAX = 1, 2000  # W or A, as the app's own driver checks
BOOST_MHZ_MIN, BOOST_MHZ_MAX = 400, 8000
SCALAR_MAX = 1000  # 10.0x, encoded as scalar * 100
FUSE_CCD_SHIFT = 25
FUSE_CCDS = 16


class HelperError(Exception):
    """A refused or failed command; the message goes to stderr."""


def validate_zensmu_args(args: list[str], extreme: bool = False) -> list[str]:
    """The argv after ``zensmu`` if every token is allowed, else HelperError.
    ``--allow-extreme`` only for the extreme program."""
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
        if tok in BARE_FLAGS or (extreme and tok == EXTREME_FLAG):
            out.append(tok)
            i += 1
            continue
        rule = VALUE_FLAGS.get(tok)
        if rule is None or i + 1 >= len(rest):
            raise HelperError(f"zensmu argument not allowed: {tok!r}")
        val = rest[i + 1]
        ok = val in rule if isinstance(rule, tuple) else bool(rule.fullmatch(val))  # type: ignore[attr-defined]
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
        if tok not in SYSTEMCTL_FLAGS and not APP_UNIT.fullmatch(tok):
            raise HelperError(f"systemctl argument not allowed: {tok!r}")
    if args[0] != "daemon-reload" and not any(APP_UNIT.fullmatch(t) for t in rest):
        raise HelperError("systemctl needs a CoreCycler unit")
    return list(args)


# --- trusted paths -------------------------------------------------------


def path_trusted(path: str | Path, root: Path = Path("/"), owner: int = 0) -> bool:
    """Every component from / down is a real (not symlinked) directory or
    file owned by root and not writable by group or others."""
    p = Path(path)
    if not p.is_absolute():
        return False
    cur = root
    for part in p.parts[1:]:
        cur = cur / part
        try:
            st = cur.lstat()
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or st.st_uid != owner or st.st_mode & 0o022:
            return False
    try:
        st = root.lstat()
    except OSError:
        return False
    return not stat.S_ISLNK(st.st_mode) and st.st_uid == owner and not st.st_mode & 0o022


def find_tool(name: str, root: Path, owner: int = 0) -> str:
    """The first of /usr/bin/NAME, /usr/local/bin/NAME that is a trusted file."""
    for d in TOOL_DIRS:
        p = Path(d) / name
        full = root / p.relative_to("/")
        if path_trusted(p, root, owner) and full.is_file():
            return str(full)
    raise HelperError(f"{name} not found as a root-owned program in {', '.join(TOOL_DIRS)}")


_UNIT_PATH_RE = re.compile(r'(?:^|[\s"=:])(/[^\s"\':]+)')


def unit_root_paths(text: str) -> list[str] | None:
    """The programs and paths a unit runs as root, or None when it runs as a
    normal user (``User=`` other than root)."""
    user = None
    paths: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        key, _, value = line.partition("=")
        key = key.strip()
        if key == "User":
            user = value.strip()
        elif key.startswith("Exec"):
            paths += _UNIT_PATH_RE.findall(value)
        elif key == "Environment":
            for item in re.findall(r'"([^"]*)"|(\S+)', value):
                k, _, v = (item[0] or item[1]).partition("=")
                if k == "PYTHONPATH" or re.fullmatch(r"CORECYCLER_[A-Z0-9_]+_BIN", k):
                    paths += [x for x in v.split(":") if x]
    if user not in (None, "", "root", "0"):
        return None
    return paths


def unit_problem(text: str, root: Path = Path("/"), owner: int = 0) -> str | None:
    """Why a unit must not be installed: it would run user-writable code as root."""
    paths = unit_root_paths(text)
    if paths is None:
        return None
    for p in paths:
        if not path_trusted(p, root, owner):
            return f"runs {p} as root, but that path is not root-owned all the way"
    return None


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


def _atomic_write(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".zenwatt-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_owned(path: Path, text: str, mode: int = 0o644) -> None:
    """Create or refresh one of our files; never replace a file we did not write."""
    if path.is_symlink() or (path.exists() and not _ours(path)):
        raise HelperError(f"{path} exists and was not written by ZenWatt; left alone")
    _atomic_write(path, text.encode("utf-8"), mode)


def remove_owned(path: Path) -> bool:
    """Delete one of our files (marker checked); anything else is left alone."""
    if not _ours(path):
        return False
    path.unlink()
    return True


def read_stdin(limit: int = STDIN_MAX_BYTES) -> bytes:
    data = sys.stdin.buffer.read(limit + 1)
    if len(data) > limit:
        raise HelperError("input larger than 256 KiB")
    return data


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


def system_write(rel: str, mode: str, data: bytes, root: Path, owner: int = 0) -> None:
    """Install one boot-service file the app generated (marker required on both
    sides; a unit that would run user-writable code as root is refused)."""
    if not SYSTEM_FILE.fullmatch(rel) or mode not in SYSTEM_MODES:
        raise HelperError(f"path or mode not allowed: {rel} {mode}")
    text = data.decode("utf-8")
    if not _has_app_marker(text):
        raise HelperError("file content lacks the CoreCycler marker line")
    if rel.endswith((".service", ".timer")):
        problem = unit_problem(text, root, owner)
        if problem:
            raise HelperError(f"/{rel} refused: {problem}")
    dest = root / rel
    if dest.is_symlink() or (dest.exists() and not _app_file_ours(dest)):
        raise HelperError(f"/{rel} exists and was not written by ZenWatt; left alone")
    _atomic_write(dest, data, SYSTEM_MODES[mode])


def system_remove(rel: str, root: Path) -> bool:
    if not SYSTEM_FILE.fullmatch(rel):
        raise HelperError(f"path not allowed: {rel}")
    dest = root / rel
    if not _app_file_ours(dest):
        return False
    dest.unlink()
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


# Files version 1 gave the group; uninstall and install put them back to stock.
LEGACY_FILES: tuple[tuple[str, int], ...] = (
    (SMU + "/smu_args", 0o644),
    (SMU + "/rsmu_cmd", 0o644),
    (SMU + "/mp1_smu_cmd", 0o644),
    (SMU + "/hsmp_smu_cmd", 0o644),
    (SMU + "/smn", 0o644),
    ("sys/class/powercap/intel-rapl:*/energy_uj", 0o400),
    ("sys/devices/system/cpu/smt/control", 0o644),
)


def restore_legacy(root: Path, group_gid: int | None) -> int:
    """Put back files version 1 granted, only while they still carry our group."""
    if group_gid is None:
        return 0
    n = 0
    for pattern, stock in LEGACY_FILES:
        for p in sorted(root.glob(pattern)):
            try:
                if p.lstat().st_gid == group_gid:
                    n += _set(p, 0, stock)
            except OSError:
                continue
    return n


def apply_perms(root: Path, gid: int | None = None, restore: bool = False) -> int:
    """chgrp + chmod the fixed hardware files. Returns how many were set."""
    if gid is None:
        gid = 0 if restore else grp.getgrnam(GROUP).gr_gid
    n = 0
    for path, grant, stock in perm_targets(root):
        n += _set(path, gid, stock if restore else grant)
    return n


# --- SMU mailbox ---------------------------------------------------------


def cpu_generation(root: Path) -> str | None:
    """The CPU generation from /proc/cpuinfo, the same routing as the app."""
    fields: dict[str, str] = {}
    try:
        text = (root / "proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if not line.strip():
            break
        k, _, v = line.partition(":")
        fields.setdefault(k.strip(), v.strip())
    try:
        family, model = int(fields["cpu family"]), int(fields["model"])
    except (KeyError, ValueError):
        return None
    name = fields.get("model name", "").lower()
    if family == 26 and ("threadripper" in name or "shimada" in name):
        return "ZEN5_SHIMADA_PEAK"
    gen = next((g for fam, lo, hi, g in SMU_MODELS if family == fam and lo <= model <= hi), None)
    if gen == "ZEN3_VERMEER" and "x3d" in name:
        return "ZEN3D_WARHOL"
    return gen


def _int16(v: int) -> int:
    return v - 0x10000 if v & 0x8000 else v


def validate_smu(gen: str | None, mailbox: str, cmd: int, args: list[int]) -> str:
    """The kind of an allowed SMU command with valid arguments, else HelperError."""
    entry = SMU_TABLE.get(gen or "")
    if entry is None:
        raise HelperError("no SMU commands are allowed on this CPU")
    (co_min, co_max), ops, _fuse = entry
    kind = next((k for mb, c, k in ops if mb == mailbox and c == cmd), None)
    if kind is None:
        raise HelperError(f"SMU command {mailbox} {cmd:#x} not allowed on {gen}")
    if len(args) != 6 or any(not 0 <= a <= 0xFFFFFFFF for a in args):
        raise HelperError("six 32-bit arguments expected")
    a0, rest = args[0], args[1:]
    if any(rest):
        raise HelperError("only the first argument may be set")
    ok = {
        "co_set": not (a0 >> 16) & 0xF and co_min <= _int16(a0 & 0xFFFF) <= co_max,
        "co_all": not a0 >> 16 and co_min <= _int16(a0) <= co_max,
        "co_get": not a0 & 0xFFFF,
        "co_get_slot": a0 < 256,
        "limit": not a0 % 1000 and PBO_LIMIT_MIN <= a0 // 1000 <= PBO_LIMIT_MAX,
        "scalar": a0 <= SCALAR_MAX,
        "boost": BOOST_MHZ_MIN <= a0 <= BOOST_MHZ_MAX,
        "get": a0 == 0,
    }[kind]
    if not ok:
        raise HelperError(f"argument {a0:#x} out of range for {kind}")
    return kind


def smn_allowed(gen: str | None) -> set[int]:
    entry = SMU_TABLE.get(gen or "")
    if entry is None or entry[2] is None:
        return set()
    addr, die_wide = entry[2]
    return {addr} if die_wide else {addr + (ccd << FUSE_CCD_SHIFT) for ccd in range(FUSE_CCDS)}


def parse_number(text: str) -> int:
    if not _NUMBER.fullmatch(text):
        raise HelperError(f"not a number: {text!r}")
    return int(text, 0)


@contextlib.contextmanager
def _smu_locked(root: Path):
    with open(root / SMU_LOCK, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def smu_send(root: Path, mailbox: str, cmd: int, args: list[int]) -> tuple[int, tuple[int, ...]]:
    sysfs = root / SMU
    with _smu_locked(root):
        (sysfs / "smu_args").write_bytes(struct.pack("<6I", *args))
        cmd_path = sysfs / SMU_MAILBOX_FILES[mailbox]
        cmd_path.write_bytes(struct.pack("<I", cmd))
        status = struct.unpack("<I", cmd_path.read_bytes()[:4])[0]
        out = struct.unpack("<6I", (sysfs / "smu_args").read_bytes()[:24])
    return status, out


def smn_read(root: Path, address: int) -> int:
    path = root / SMU / "smn"
    with _smu_locked(root):
        path.write_bytes(struct.pack("<I", address))
        return struct.unpack("<I", path.read_bytes()[:4])[0]


def cmd_smu(rest: list[str], root: Path) -> int:
    if len(rest) != 8 or rest[0] not in SMU_MAILBOX_FILES:
        raise HelperError("usage: smu rsmu|mp1 CMD A0 A1 A2 A3 A4 A5")
    cmd = parse_number(rest[1])
    args = [parse_number(a) for a in rest[2:]]
    validate_smu(cpu_generation(root), rest[0], cmd, args)
    status, out = smu_send(root, rest[0], cmd, args)
    print(status, *out)
    return 0


def cmd_smn_read(rest: list[str], root: Path) -> int:
    if len(rest) != 1:
        raise HelperError("usage: smn-read ADDR")
    addr = parse_number(rest[0])
    if addr not in smn_allowed(cpu_generation(root)):
        raise HelperError(f"SMN address {addr:#x} not allowed")
    print(smn_read(root, addr))
    return 0


# --- install / uninstall -------------------------------------------------


def caller() -> pwd.struct_passwd:
    """The desktop user who ran pkexec. Root itself is refused."""
    raw = os.environ.get("PKEXEC_UID", "")
    if not raw.isdigit() or int(raw) == 0:
        raise HelperError("run through pkexec as the desktop user")
    return pwd.getpwuid(int(raw))


def _gid() -> int | None:
    try:
        return grp.getgrnam(GROUP).gr_gid
    except KeyError:
        return None


def install(user: str, root: Path, run=subprocess.run, allow_remote: bool = False) -> list[str]:
    done: list[str] = []
    if _gid() is None:
        _run(run, ["groupadd", "--system", GROUP])
        write_owned(root / GROUP_CREATED, f"# {MARKER}\n{GROUP}\n")
        done.append(f"created group {GROUP}")
    _run(run, ["usermod", "-a", "-G", GROUP, user])
    done.append(f"added {user} to {GROUP}")
    write_owned(root / UDEV_RULE, UDEV_RULE_TEXT)
    write_owned(root / PERMS_UNIT, PERMS_UNIT_TEXT)
    write_owned(root / POLKIT_POLICY, POLKIT_POLICY_TEXT)
    write_owned(root / POLKIT_RULES, polkit_rules_text(allow_remote))
    remove_owned(root / LEGACY_HELPER)
    done.append("installed udev rule, boot unit and polkit rules")
    _run(run, ["udevadm", "control", "--reload"], check=False)
    _run(run, ["systemctl", "daemon-reload"], check=False)
    _run(run, ["systemctl", "enable", UNIT_NAME], check=False)
    restore_legacy(root, _gid())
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
    restore_legacy(root, _gid())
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
    remove_owned(root / LEGACY_HELPER)
    for name in PROGRAMS:
        remove_owned(root / LIB_DIR / name)
    with contextlib.suppress(OSError):
        (root / SMU_LOCK).unlink()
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


def cmd_zensmu_profile_apply(flags: list[str], data: bytes, root: Path, extreme: bool) -> int:
    allowed = BARE_FLAGS | ({EXTREME_FLAG} if extreme else set())
    if any(f not in allowed for f in flags):
        raise HelperError("only -y, -q and --dry-run may be given (--allow-extreme needs zenwatt-extreme)")
    if not data:
        raise HelperError("the profile comes on stdin")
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


def dispatch(role: str, cmd: str, rest: list[str], root: Path) -> int:
    hw = role in ("hw", "extreme")
    if cmd == "perms" and not rest and role in ("hw", "admin"):
        print(f"set {apply_perms(root)} files")
        return 0
    if cmd == "zensmu" and hw:
        return _exec([find_tool("zensmu", root), *validate_zensmu_args(rest, extreme=role == "extreme")])
    if cmd == "zensmu-profile-apply" and hw:
        return cmd_zensmu_profile_apply(rest, read_stdin(), root, role == "extreme")
    if role == "hw":
        if cmd == "smu":
            return cmd_smu(rest, root)
        if cmd == "smn-read":
            return cmd_smn_read(rest, root)
        if cmd == "zensmu-capture" and not rest:
            return cmd_zensmu_capture(root)
        if cmd == "power-mode" and len(rest) == 1 and rest[0] in POWER_MODES:
            return _exec([find_tool("powerprofilesctl", root), "set", rest[0]])
    if role == "admin":
        if cmd == "install" and rest in ([], ["--remote"]):
            print("\n".join(install(caller().pw_name, root, allow_remote=rest == ["--remote"])))
            return 0
        if cmd == "uninstall" and not rest:
            print("\n".join(uninstall(caller().pw_name, root)))
            return 0
        if cmd == "zensmu-persist" and len(rest) == 1 and rest[0] in PERSIST_ACTIONS:
            return _exec([find_tool("zensmu", root), "persist", rest[0], "-y"])
        if cmd == "system-write" and len(rest) == 2:
            system_write(rest[0], rest[1], read_stdin(), root)
            return 0
        if cmd == "system-remove" and len(rest) == 1:
            system_remove(rest[0], root)
            return 0
        if cmd == "systemctl":
            return _exec([find_tool("systemctl", root), *validate_systemctl_args(rest)])
    raise HelperError(f"command not allowed for {role}: {' '.join([cmd, *rest])[:200]}")


def check_role(role: str | None, argv0: str, file: str, paths: dict[str, str] = ROLE_PATHS) -> str:
    """The baked-in role, only when this copy runs from that role's own fixed
    path (a symlink or copy elsewhere gets nothing)."""
    if role not in paths:
        raise HelperError("this copy has no role; only the copies the setup installs run commands")
    want = paths[role]
    if os.path.realpath(argv0) != want or os.path.realpath(file) != want:
        raise HelperError(f"the {role} helper runs only as {want}")
    return role


def main(
    argv: list[str],
    argv0: str = "",
    role: str | None = ROLE,
    paths: dict[str, str] = ROLE_PATHS,
    file: str = "",
) -> int:
    os.environ["PATH"] = SAFE_PATH
    os.umask(0o022)
    os.chdir("/")
    root = Path("/")
    if not argv:
        sys.stderr.write(__doc__ or "")
        return 2
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "version" and not rest:
            print(HELPER_VERSION)
            return 0
        role = check_role(role, argv0, file or __file__, paths)
        if os.geteuid() != 0:
            raise HelperError("must run as root (through pkexec)")
        return dispatch(role, cmd, rest, root)
    except HelperError as e:
        sys.stderr.write(f"zenwatt-helper: {e}\n")
        return 1
    except (OSError, KeyError, ValueError, subprocess.SubprocessError) as e:
        sys.stderr.write(f"zenwatt-helper: {e}\n")
        return 1


def content_sha256() -> str:
    """Checksum of this file, the exact bytes the setup installs."""
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.argv[0]))
