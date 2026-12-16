"""Per-core CPU clock limits: a profile's ``core_max_mhz``.

A limit for core N goes to both SMT threads of that core as a per-CPU
cpufreq ``scaling_max_freq``, through the one writer of those files
(:class:`corecycler.engine.freq_cap.FreqCapper`). It only ever lowers a core
further: the effective limit is the lower of the all-core limit and this one.
Core numbers follow the topology in sysfs, the core with the lowest CPU number
first, so C0 is the core holding cpu0. Offline CPUs (SMT off, cores switched
off) keep their place: their cores are worked out from the online siblings and
the present CPUs, and the set is recorded by core so a thread that comes back
online gets its core's limit when the set is applied again.

The set travels with Curve Optimizer: a profile that sets a CPU CO, or holds
per-core limits, makes the set match it exactly (none listed lifts them); a
profile that sets neither leaves the set as it is.
"""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.power import cpu_online

if TYPE_CHECKING:
    from collections.abc import Iterable

    from corecycler.engine.freq_cap import FreqCapper
    from corecycler.profiles.results import TuningResult

log = logging.getLogger(__name__)

SYS_CPU = cpu_online.SYS_CPU
MIN_MHZ, MAX_MHZ = 400, 7000
INVALID = (
    f"This profile's per-core clock limits are invalid (core_max_mhz must map core numbers to whole MHz "
    f"between {MIN_MHZ} and {MAX_MHZ}); fix or clear them in the profile. Nothing was changed."
)

EDIT_INVALID = (
    "This profile's stored per-core clock limits are invalid, so changing one core would drop the others. "
    "Press Clear limits first, then set the cores again; nothing was saved."
)


class InvalidLimits(ValueError):
    """A ``core_max_mhz`` that is not core number: whole MHz."""

    def __init__(self) -> None:
        super().__init__(INVALID)


def parse(raw: object) -> dict[int, int]:
    """The one reader of ``core_max_mhz``: {core: MHz}; None gives {}.
    Raises :class:`InvalidLimits` for anything else (fail closed)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise InvalidLimits
    out: dict[int, int] = {}
    for k, v in raw.items():
        key = str(k)
        if not (key.isascii() and key.isdigit()) or isinstance(v, bool) or not isinstance(v, int):
            raise InvalidLimits
        if not MIN_MHZ <= v <= MAX_MHZ or int(key) in out:
            raise InvalidLimits
        out[int(key)] = v
    return out


# --- topology ----------------------------------------------------------------------


def _groups(base: Path) -> tuple[list[frozenset[int]], frozenset[int]] | None:
    """(every core's threads, online CPUs); None when it cannot be worked out.

    Online CPUs give their sibling sets. The rest of the present CPUs are
    placed by the sibling stride (cpuN and cpuN+half on AMD, adjacent on some
    others), taken from a core whose threads are all online, else the first
    stride that fits every offline CPU exactly."""
    st = cpu_online.current_state(base)
    if not st.present or not st.online:
        return None
    owner: dict[int, frozenset[int]] = {}
    for n in sorted(st.online):
        raw = cpu_online._read(base / f"cpu{n}" / "topology" / "thread_siblings_list")
        if raw is None:
            return None
        try:
            sib = frozenset(cpu_online.parse_cpulist(raw) | {n})
        except ValueError:
            return None
        for c in sib:
            if owner.setdefault(c, sib) != sib:
                return None
    known = set(owner.values())
    offline = sorted(st.present - set(owner))
    smt = st.smt_control in ("on", "off", "forceoff")
    width = max([len(g) for g in known] + [2 if smt else 1])
    if not offline:
        return sorted(known, key=min), st.online
    if width == 1:
        return sorted(known | {frozenset({n}) for n in offline}, key=min), st.online
    if width != 2:
        return None
    full = {max(g) - min(g) for g in known if len(g) == 2}
    strides = sorted(full) if len(full) == 1 else [] if full else [len(st.present) // 2, 1]
    for d in strides:
        placed = _place(known, offline, d)
        if placed is not None:
            return sorted(placed, key=min), st.online
    return None


def _place(known: set[frozenset[int]], offline: list[int], d: int) -> set[frozenset[int]] | None:
    """Every core with the offline CPUs placed at stride ``d``; None when they do not fit."""
    if d <= 0:
        return None
    lone = {min(g): g for g in known if len(g) == 1}
    out = {g for g in known if len(g) == 2}
    left = set(offline)
    for n in offline:
        if n not in left:
            continue
        if n - d in lone:
            out.add(lone.pop(n - d) | {n})
        elif n + d in left:
            out.add(frozenset({n, n + d}))
            left.discard(n + d)
        else:
            return None
        left.discard(n)
    if lone:  # an online thread whose sibling was not found
        return None
    return out


def core_threads(base: Path = SYS_CPU) -> dict[int, tuple[int, ...]]:
    """{core number: its online logical CPUs}; a core with every thread offline
    maps to (). Empty when the topology cannot be worked out."""
    got = _groups(Path(base))
    if got is None:
        return {}
    cores, online = got
    return {i: tuple(sorted(g & online)) for i, g in enumerate(cores)}


def _per_core(base: Path, name: str, pick) -> dict[int, int | None]:
    base = Path(base)
    out: dict[int, int | None] = {}
    for core, cpus in core_threads(base).items():
        vals = []
        for cpu in cpus:
            with contextlib.suppress(OSError, ValueError):
                vals.append(int((base / f"cpu{cpu}" / "cpufreq" / name).read_text().strip()))
        out[core] = pick(vals) if vals else None
    return out


def now_mhz(base: Path = SYS_CPU) -> dict[int, int | None]:
    """The limit each core runs now (its lowest thread limit, MHz); None when unreadable or offline."""
    return {c: None if v is None else v // 1000 for c, v in _per_core(base, "scaling_max_freq", min).items()}


def max_mhz(base: Path = SYS_CPU) -> dict[int, int | None]:
    """Each core's hardware maximum (cpuinfo_max_freq, MHz); None when unreadable."""
    return {c: None if v is None else v // 1000 for c, v in _per_core(base, "cpuinfo_max_freq", min).items()}


def floor_mhz(base: Path = SYS_CPU) -> dict[int, int]:
    """The lowest limit each core takes as written: the higher of cpuinfo_min_freq
    and scaling_min_freq over its threads, in MHz rounded up (at least MIN_MHZ)."""
    lo = _per_core(base, "cpuinfo_min_freq", max)
    smin = _per_core(base, "scaling_min_freq", max)
    out = {}
    for core in lo:
        khz = max(v for v in (lo[core], smin.get(core), MIN_MHZ * 1000) if v is not None)
        out[core] = -(-khz // 1000)
    return out


def cpu_khz(core_mhz: dict[int, int], base: Path = SYS_CPU) -> dict[int, int]:
    """Per-CPU limits in kHz for the online threads of each core.
    ValueError for a core this CPU does not have, or an unreadable topology."""
    threads = core_threads(base)
    if not threads:
        raise ValueError("the CPU topology cannot be read")
    out: dict[int, int] = {}
    for core, mhz in sorted(core_mhz.items()):
        if core not in threads:
            raise ValueError(f"core {core} does not exist on this CPU (C0-C{max(threads)})")
        for cpu in threads[core]:
            out[cpu] = mhz * 1000
    return out


# --- the set in force --------------------------------------------------------------


def _default(capper: FreqCapper | None) -> FreqCapper:
    if capper is None:
        from corecycler.power.fmax_floor import _capper

        return _capper()
    return capper


def label(core_mhz: dict[int, int]) -> str:
    return "Limit core clocks: " + ", ".join(f"C{c} {m} MHz" for c, m in sorted(core_mhz.items()))


def current(capper: FreqCapper | None = None) -> dict[int, int]:
    """The per-core set in force ({core: MHz}), as recorded (read-only)."""
    return _default(capper).core_set()


def lingering(capper: FreqCapper | None = None) -> bool:
    """True while per-core limits are recorded as in force (read-only)."""
    capper = _default(capper)
    return bool(capper.core_set() or capper.core_limits())


def steps(now: dict[int, int], want: dict[int, int]) -> tuple[dict[int, int] | None, dict[int, int] | None]:
    """(set before the other writes, set after them) to go from ``now`` to
    ``want``: every lowered or new limit goes first, every raised or lifted one
    last, so a core never runs faster than either set allows in between. None:
    no write at that point."""
    first = {c: min(v for v in (now.get(c), want.get(c)) if v is not None) for c in {*now, *want}}
    before = first if first != now or (want and want == now) else None
    after = want if want != first else None
    return before, after


def apply(core_mhz: dict[int, int] | None, capper: FreqCapper | None = None) -> tuple[bool, str]:
    """Make exactly ``core_mhz`` the per-core limits; an empty set lifts them.
    Threads that are offline get their core's limit when the set is applied
    again after they come back. On any failure the earlier set stays in force."""
    capper = _default(capper)
    try:
        wanted = parse({str(c): v for c, v in (core_mhz or {}).items()})
        khz = cpu_khz(wanted, capper.base) if wanted else {}
    except ValueError as e:
        return False, f"Per-core clock limits not set: {e}; the earlier limits stay"
    reason = capper.set_core_limits(khz, wanted)
    if reason:
        return False, f"Per-core clock limits not set: {reason}; the earlier limits stay"
    if not wanted:
        return True, "Per-core clock limits lifted"
    waiting = sorted(c for c in wanted if not any(cpu in khz for cpu in core_threads(capper.base).get(c, ())))
    note = f" (C{', C'.join(map(str, waiting))} offline: set when it is back and applied again)" if waiting else ""
    return True, f"{len(wanted)} per-core clock limit(s) set{note}"


def reapply(capper: FreqCapper | None = None) -> tuple[bool, str]:
    """Write the recorded set again (after sleep, or after CPUs came back online)."""
    capper = _default(capper)
    return apply(capper.core_set(), capper)


def after_cores_change(capper: FreqCapper | None = None) -> tuple[bool, str]:
    """After CPUs came back online: each recorded CPU back to its recorded
    limit or its original, then the per-core set onto the threads now online."""
    capper = _default(capper)
    failed = capper.sync_online()
    ok, msg = reapply(capper)
    if failed:
        return False, f"cpu{failed[0]} clock limit could not be put back after the cores change"
    return ok, msg


# --- a tuning run never runs under per-core limits ---------------------------------


def tuner_elsewhere(proc_root: Path = Path("/proc")) -> bool:
    """True while a live ZenWatt process other than this one holds the tuner
    lock (its command line is checked: a stale lock whose pid was reused by
    another program does not count)."""
    import os

    from corecycler.service import tuner_lock_holder

    pid = tuner_lock_holder(proc_root)
    return pid is not None and pid != os.getpid()


def suspend_for_run(capper: FreqCapper | None = None) -> tuple[bool, str]:
    """Lift the per-core set for a tuning or stress run, recording it first so
    :func:`put_back` restores it when the run ends (a crash: the next start
    does). (False, why) when it stays in force: the run must not start."""
    capper = _default(capper)
    try:
        cores = capper.core_set()
        if not cores and not capper.core_limits():
            return True, ""
        if cores:
            capper.set_held(cores)  # before the lift: a crash in between still knows the set
    except (OSError, ValueError) as e:
        return False, f"Per-core clock limits could not be recorded for the run ({e}); not starting"
    ok, msg = apply({}, capper)
    if not ok:
        with contextlib.suppress(OSError, ValueError):
            capper.set_held({})  # still in force: nothing to put back
        return False, f"{msg}; not starting"
    names = ", ".join(f"C{c}" for c in sorted(cores)) or "some cores"
    return True, f"Per-core clock limits on {names} lifted for this run; they come back when it ends"


def put_back(capper: FreqCapper | None = None) -> tuple[bool, str]:
    """Restore the set lifted for a run (after the run removed its own test
    caps and reset its CO). (True, "") with nothing held, or while a tuner in
    another process still runs; (False, why) when it cannot be restored (it
    stays recorded and is tried again at exit and at the next start)."""
    capper = _default(capper)
    try:
        held = capper.held_set()
    except (OSError, ValueError) as e:
        return False, f"Per-core clock limits lifted for the run could not be read back ({e})"
    if not held:
        return True, ""
    if tuner_elsewhere():
        return True, ""
    if capper.core_set():  # a newer set was applied meanwhile: it wins
        with contextlib.suppress(OSError):
            capper.set_held({})
        return True, "A newer per-core set is in force; the lifted one was dropped"
    ok, msg = apply(held, capper)
    if not ok:
        log.error("per-core clock limits not put back after the run: %s", msg)
        return False, f"Per-core clock limits could not be put back after the run: {msg}"
    try:
        capper.set_held({})
    except OSError as e:
        log.error("cannot update the clock-cap record: %s", e)
    return True, f"Per-core clock limits back after the run: {label(held)[len('Limit core clocks: ') :]}"


def fill_from_results(
    results: Iterable[TuningResult], chosen: str | None, baseline: dict[int, int | None]
) -> tuple[dict[int, int], str]:
    """Limits for the cores a tuning result did not prove: the result's proven
    clock, for each such core whose ``baseline`` (what the profile itself gives
    that core: its own limit, else its Fmax, else the hardware maximum) is above
    it. Never raises a limit. ``chosen`` is the profile's CPU result; else the
    newest result with a proven clock. ({core: MHz}, message); nothing found
    gives ({}, why)."""
    cpu = [r for r in results if r.kind == "cpu" and not r.stock and r.proven_fmax_mhz and r.offsets]
    pick = next((r for r in cpu if r.id == chosen), None) or max(cpu, key=lambda r: (r.created, r.id), default=None)
    if pick is None:
        return {}, "No tuning result with a proven clock was found; nothing filled"
    proven = round(pick.proven_fmax_mhz)
    weak = sorted(c for c in baseline if str(c) not in pick.offsets)
    if not weak:
        return {}, f"Every core passed in {pick.name}; nothing filled"
    out = {
        c: proven
        for c in weak
        if (baseline[c] is None or baseline[c] > proven) and MIN_MHZ <= proven <= MAX_MHZ  # type: ignore[operator]
    }
    if not out:
        return {}, f"The weak cores already run at or below {proven} MHz in this profile; nothing filled"
    return out, f"Filled {len(out)} core(s) with {proven} MHz, the clock {pick.name} was proven at"
