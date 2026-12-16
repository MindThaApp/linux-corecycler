"""Hardware access without running the whole app as root.

A one-time setup (through pkexec) installs a root-owned helper under
/usr/local/lib/zenwatt, a group ``zenwatt`` with the desktop user in it, a udev
rule and a boot unit that give the group the exact hardware files the app
writes, and a polkit rule that lets the group run the helper's hardware-write
commands without a password. Without the setup the app runs read-only.
Running as root keeps working as before.
"""

from __future__ import annotations

import grp
import hashlib
import os
import pwd
import stat
from dataclasses import dataclass
from pathlib import Path

from corecycler.access import zenwatt_helper as helper

GROUP = helper.GROUP
HELPER_PATH = helper.HELPER_PATH
HELPER_SOURCE = Path(helper.__file__)


def helper_bytes() -> bytes:
    """The exact bytes the setup installs as the root helper."""
    return HELPER_SOURCE.read_bytes()


def helper_sha256() -> str:
    return hashlib.sha256(helper_bytes()).hexdigest()


def _trusted(path: Path, owner: int, want_dir: bool) -> bool:
    """Owned by ``owner`` (root), the right type, not writable by group/others."""
    try:
        st = path.lstat()
    except OSError:
        return False
    kind_ok = stat.S_ISDIR(st.st_mode) if want_dir else stat.S_ISREG(st.st_mode)
    return kind_ok and st.st_uid == owner and not st.st_mode & 0o022


def installed_helper(root: Path = Path("/"), owner: int = 0) -> Path | None:
    """The installed helper when it is safe to run (root-owned all the way)."""
    lib = root / helper.LIB_DIR
    path = lib / "zenwatt-helper"
    if _trusted(lib, owner, want_dir=True) and _trusted(path, owner, want_dir=False):
        return path
    return None


def _writable(paths: list[Path]) -> bool:
    return bool(paths) and all(os.access(p, os.W_OK) for p in paths)


@dataclass(frozen=True, slots=True)
class AccessState:
    """What the app may do right now, and what the setup would change."""

    is_root: bool
    helper_installed: bool  # root-owned helper present
    helper_current: bool  # and byte-identical to this app's helper
    group_exists: bool
    user_listed: bool  # user is a member in the group database
    process_in_group: bool  # this process already carries the group
    smu_present: bool
    smu_writable: bool
    cpufreq_writable: bool
    rapl_readable: bool
    msr_readable: bool

    @property
    def ready(self) -> bool:
        """Privileged actions can run: root, or setup done and in effect."""
        return self.is_root or (self.helper_current and self.process_in_group)

    @property
    def setup_done(self) -> bool:
        return self.helper_current and self.user_listed

    @property
    def needs_update(self) -> bool:
        return self.helper_installed and not self.helper_current

    @property
    def needs_restart(self) -> bool:
        """Setup is done, but this login session predates the group."""
        return not self.is_root and self.setup_done and not self.process_in_group

    @property
    def summary(self) -> str:
        if self.is_root:
            return "Running as root: full hardware access"
        if self.ready:
            return "Hardware access set up (group zenwatt)"
        if self.needs_update:
            return "Read-only: the hardware access helper needs an update"
        if self.needs_restart:
            return "Read-only until ZenWatt restarts (new group zenwatt)"
        return "Read-only mode: hardware access is not set up"

    def capability_lines(self) -> list[str]:
        def mark(ok: bool) -> str:
            return "yes" if ok else "no"

        return [
            f"Curve Optimizer and SMU writes: {mark(self.is_root or self.smu_writable)}",
            f"CPU clock limit (cpufreq): {mark(self.is_root or self.cpufreq_writable)}",
            f"Package energy counter (RAPL): {mark(self.is_root or self.rapl_readable)}",
            f"MSR (clock stretch, per-core power): {mark(self.msr_readable)}",
        ]


def current_user() -> str:
    from corecycler.config.paths import invoking_uid

    try:
        return pwd.getpwuid(invoking_uid()).pw_name
    except KeyError:
        return ""


def detect(
    root: Path = Path("/"),
    *,
    euid: int | None = None,
    groups: list[int] | None = None,
    user: str | None = None,
    owner: int = 0,
    expected_sha: str | None = None,
) -> AccessState:
    """Probe what works now. Cheap: stat/access calls only, no subprocesses."""
    euid = os.geteuid() if euid is None else euid
    groups = os.getgroups() + [os.getegid()] if groups is None else groups
    user = current_user() if user is None else user
    inst = installed_helper(root, owner)
    current = False
    if inst is not None:
        try:
            current = hashlib.sha256(inst.read_bytes()).hexdigest() == (expected_sha or helper_sha256())
        except OSError:
            current = False
    try:
        g = grp.getgrnam(GROUP)
        group_exists, listed, in_group = True, user in g.gr_mem, g.gr_gid in groups
    except KeyError:
        group_exists, listed, in_group = False, False, False
    smu = root / helper.SMU
    smu_files = [smu / "smu_args", smu / "rsmu_cmd"]
    cpufreq = sorted(root.glob("sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_max_freq"))
    rapl = root / "sys/class/powercap/intel-rapl:0/energy_uj"
    msr_ok = False
    try:
        os.close(os.open(root / "dev/cpu/0/msr", os.O_RDONLY))
        msr_ok = True
    except OSError:
        pass
    return AccessState(
        is_root=euid == 0,
        helper_installed=inst is not None,
        helper_current=current,
        group_exists=group_exists,
        user_listed=listed,
        process_in_group=in_group,
        smu_present=(smu / "smu_args").exists(),
        smu_writable=_writable([p for p in smu_files if p.exists()]),
        cpufreq_writable=_writable(cpufreq),
        rapl_readable=os.access(rapl, os.R_OK),
        msr_readable=msr_ok,
    )


def use_helper(root: Path = Path("/")) -> Path | None:
    """The helper to route root-only commands through, or None (root, or no setup)."""
    if os.geteuid() == 0:
        return None
    return installed_helper(root)
