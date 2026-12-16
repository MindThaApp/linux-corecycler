"""Switch CPU cores off and on (the workload profile "Cores" option).

Topology comes from sysfs, never hard-coded: a core is a set of SMT siblings
(``topology/thread_siblings_list``) and a CCD is an L3 domain
(``cache/index3/shared_cpu_list``). The only writes are the per-CPU ``online``
files and ``smt/control``. Every path hangs off a ``base`` so tests use a fake
tree.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

SYS_CPU = Path("/sys/devices/system/cpu")

MODES = ("all", "one_ccd", "smt_off", "one_ccd_smt_off")
MODE_LABELS = {
    "all": "All cores",
    "one_ccd": "First CCD only",
    "smt_off": "SMT off",
    "one_ccd_smt_off": "First CCD, SMT off",
}
BLOCKED_MESSAGE = (
    "Some CPU cores are switched off (profile Cores option). Switch to a profile with all cores, then start tuning."
)


class CoresError(Exception):
    """The requested core layout cannot be computed or applied."""


def parse_cpulist(text: str) -> set[int]:
    """'0-3,8,10-11' -> {0,1,2,3,8,10,11}."""
    out: set[int] = set()
    for part in text.strip().split(","):
        part = part.strip()
        if not part:
            continue
        lo, _, hi = part.partition("-")
        out.update(range(int(lo), int(hi or lo) + 1))
    return out


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except (OSError, ValueError):
        return None


def present_cpus(base: Path = SYS_CPU) -> set[int]:
    out = set()
    try:
        entries = list(base.iterdir())
    except OSError:
        return out
    for p in entries:
        if p.name.startswith("cpu") and p.name[3:].isdigit():
            out.add(int(p.name[3:]))
    return out


@dataclass(frozen=True)
class CpuState:
    present: frozenset[int]
    online: frozenset[int]
    smt_control: str | None = None

    @property
    def smt_off(self) -> bool:
        return self.smt_control in ("off", "forceoff")

    @property
    def all_online(self) -> bool:
        return not self.smt_off and self.online == self.present


def current_state(base: Path = SYS_CPU) -> CpuState:
    present = present_cpus(base)
    online = set()
    for n in present:
        flag = _read(base / f"cpu{n}" / "online")
        if flag is None or flag == "1":  # cpu0 has no online file
            online.add(n)
    return CpuState(frozenset(present), frozenset(online), _read(base / "smt" / "control"))


def cores_blocked(base: Path = SYS_CPU) -> str | None:
    """A message when some core or SMT thread is switched off, else None."""
    st = current_state(base)
    return None if st.all_online else BLOCKED_MESSAGE


@dataclass(frozen=True)
class Topology:
    cores: tuple[frozenset[int], ...]  # SMT sibling groups, ordered by lowest CPU
    ccds: tuple[frozenset[int], ...]  # L3 domains, ordered by lowest CPU

    @property
    def cpus(self) -> frozenset[int]:
        return frozenset().union(*self.cores) if self.cores else frozenset()


def read_topology(base: Path = SYS_CPU) -> Topology:
    """Needs every CPU online (offline CPUs have no topology files)."""
    cpus = present_cpus(base)
    if not cpus:
        raise CoresError("No CPUs found in sysfs")
    cores: set[frozenset[int]] = set()
    ccds: set[frozenset[int]] = set()
    for n in sorted(cpus):
        raw = _read(base / f"cpu{n}" / "topology" / "thread_siblings_list")
        if raw is None:
            raise CoresError(f"cpu{n} has no topology (is it offline?)")
        cores.add(frozenset(parse_cpulist(raw)))
        l3 = _read(base / f"cpu{n}" / "cache" / "index3" / "shared_cpu_list")
        if l3 is not None:
            ccds.add(frozenset(parse_cpulist(l3)))
    if not ccds:
        ccds.add(frozenset(cpus))
    return Topology(tuple(sorted(cores, key=min)), tuple(sorted(ccds, key=min)))


def target_online(mode: str, topo: Topology) -> frozenset[int]:
    """The CPUs that should be online for ``mode``."""
    if mode not in MODES:
        raise CoresError(f"Unknown cores mode {mode!r}")
    cores = list(topo.cores)
    if mode.startswith("one_ccd"):
        first = next(c for c in topo.ccds if 0 in c) if any(0 in c for c in topo.ccds) else topo.ccds[0]
        cores = [c for c in cores if c <= first]
    keep: set[int] = set()
    for c in cores:
        keep.update({min(c)} if mode.endswith("smt_off") else c)
    keep.add(0)  # cpu0 can never be switched off
    if not keep:
        raise CoresError("Refusing an empty core set")
    return frozenset(keep & topo.cpus)


def describe(mode: str, base: Path = SYS_CPU) -> str:
    """Plan label, with counts when the topology can be read."""
    name = {
        "all": "all cores, SMT on",
        "one_ccd": "first CCD only",
        "smt_off": "SMT off",
        "one_ccd_smt_off": "first CCD only, SMT off",
    }.get(mode, mode)
    try:
        topo = read_topology(base)
        target = target_online(mode, topo)
    except (CoresError, StopIteration):
        return f"Cores: {name}"
    n_cores = len({c for c in topo.cores if c & target})
    return f"Cores: {name} ({n_cores} cores, {len(target)} threads)"


@dataclass
class CoresReport:
    ok: bool
    message: str = ""
    errors: list[str] = field(default_factory=list)


def _write(path: Path, value: str, errors: list[str]) -> bool:
    try:
        path.write_text(value)
    except OSError as e:
        errors.append(f"{path.parent.name}/{path.name}: {e}")
        return False
    return True


def apply_mode(mode: str, base: Path = SYS_CPU) -> CoresReport:
    """Bring CPUs online first, then switch the rest off, then verify."""
    if mode not in MODES:
        return CoresReport(False, f"Unknown cores mode {mode!r}")
    errors: list[str] = []
    ctl = base / "smt" / "control"
    st = current_state(base)

    # 1. Restore: SMT back on, then every CPU online. Topology needs this.
    if st.smt_control == "off":
        _write(ctl, "on", errors)
    for n in sorted(st.present - current_state(base).online):
        _write(base / f"cpu{n}" / "online", "1", errors)
    if mode == "all":
        after = current_state(base)
        if not after.all_online:
            return CoresReport(False, "Not every CPU came back online: " + _missing(after, errors), errors)
        return CoresReport(True, "All cores online")

    try:
        topo = read_topology(base)
        target = target_online(mode, topo)
    except CoresError as e:
        return CoresReport(False, f"{e}; nothing was switched off", errors)

    # 2. Switch off. A pure SMT-off uses the kernel switch when there is one.
    delegated: set[int] = set()
    # Without root, smt/control stays root-only (hardware access setup): switch
    # the sibling threads off one by one instead.
    if mode == "smt_off" and ctl.exists() and os.access(ctl, os.W_OK) and _write(ctl, "off", errors):
        delegated = set(topo.cpus - target)
    else:
        for n in sorted(topo.cpus - target, reverse=True):
            if n != 0:
                _write(base / f"cpu{n}" / "online", "0", errors)

    # 3. Verify.
    after = current_state(base)
    bad = sorted(n for n in after.present - delegated if (n in target) != (n in after.online))
    if delegated and not after.smt_off:
        errors.append("smt/control did not read back off")
    if bad or errors:
        return CoresReport(False, "Cores did not switch as planned: " + _missing(after, errors, bad), errors)
    return CoresReport(True, f"{len(target)} threads online")


def _missing(st: CpuState, errors: list[str], bad: list[int] | None = None) -> str:
    bits = []
    if bad:
        bits.append("wrong state for cpu " + ", ".join(str(n) for n in bad))
    elif st.present - st.online:
        bits.append("still offline: " + ", ".join(str(n) for n in sorted(st.present - st.online)))
    if errors:
        bits.append("; ".join(errors[:3]))
    return " / ".join(bits) or "mismatch"
