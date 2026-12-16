"""Per-core CPU clock limits: a profile's ``core_max_mhz``.

A limit for core N goes to both SMT threads of that core as a per-CPU
cpufreq ``scaling_max_freq``, through the one writer of those files
(:class:`corecycler.engine.freq_cap.FreqCapper`). It only ever lowers a core
further: the effective limit is the lower of the all-core limit and this one.
Core numbers follow the topology in sysfs (``thread_siblings_list``), the
core with the lowest CPU number first, so C0 is the core holding cpu0.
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


def core_threads(base: Path = SYS_CPU) -> dict[int, tuple[int, ...]]:
    """{core number: its logical CPUs}; empty when the topology cannot be read."""
    try:
        topo = cpu_online.read_topology(Path(base))
    except (cpu_online.CoresError, ValueError, OSError):
        return {}
    return {i: tuple(sorted(c)) for i, c in enumerate(topo.cores)}


def now_mhz(base: Path = SYS_CPU) -> dict[int, int | None]:
    """The limit each core runs now (its lowest thread limit, MHz); None when unreadable."""
    base = Path(base)
    out: dict[int, int | None] = {}
    for core, cpus in core_threads(base).items():
        vals = []
        for cpu in cpus:
            with contextlib.suppress(OSError, ValueError):
                vals.append(int((base / f"cpu{cpu}" / "cpufreq" / "scaling_max_freq").read_text().strip()))
        out[core] = min(vals) // 1000 if vals else None
    return out


def clean(raw: object) -> dict[int, int]:
    """Whole-number MHz limits keyed by core number; anything else is dropped."""
    out: dict[int, int] = {}
    for k, v in raw.items() if isinstance(raw, dict) else ():
        if str(k).isdigit() and isinstance(v, int) and not isinstance(v, bool) and MIN_MHZ <= v <= MAX_MHZ:
            out[int(k)] = v
    return out


def validate(raw: object) -> dict[int, int]:
    """Like :func:`clean` but raises ValueError for a bad entry (sidecar check)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("core_max_mhz must be an object of core number to MHz")
    out = clean(raw)
    if len(out) != len(raw):
        raise ValueError(f"core_max_mhz entries must be core number: whole MHz between {MIN_MHZ} and {MAX_MHZ}")
    return out


def cpu_khz(core_mhz: dict[int, int], base: Path = SYS_CPU) -> dict[int, int]:
    """Per-CPU limits in kHz for both threads of each core; ValueError for an unknown core."""
    threads = core_threads(base)
    out: dict[int, int] = {}
    for core, mhz in sorted(core_mhz.items()):
        if core not in threads:
            raise ValueError(f"core {core} does not exist on this CPU")
        for cpu in threads[core]:
            out[cpu] = mhz * 1000
    return out


def label(core_mhz: dict[int, int]) -> str:
    return "Limit core clocks: " + ", ".join(f"C{c} {m} MHz" for c, m in sorted(core_mhz.items()))


def lingering(capper: FreqCapper | None = None) -> bool:
    """True while per-core limits are recorded as in force (read-only)."""
    if capper is None:
        from corecycler.power.fmax_floor import _capper

        capper = _capper()
    return bool(capper.core_limits())


def apply(core_mhz: dict[int, int] | None, capper: FreqCapper | None = None) -> tuple[bool, str]:
    """Make exactly ``core_mhz`` the per-core limits; an empty set lifts them."""
    if capper is None:
        from corecycler.power.fmax_floor import _capper

        capper = _capper()
    if not core_mhz:
        ok = capper.clear_core_limits()
        return ok, "Per-core clock limits lifted" if ok else "Per-core clock limits could not be lifted"
    try:
        wanted = cpu_khz(core_mhz, capper.base)
    except ValueError as e:
        return False, str(e)
    reason = capper.set_core_limits(wanted)
    if reason:
        return False, f"Per-core clock limits failed: {reason}"
    return True, f"{len(core_mhz)} per-core clock limit(s) set"


def fill_from_results(
    results: Iterable[TuningResult], chosen: str | None, now: dict[int, int | None]
) -> tuple[dict[int, int], str]:
    """Limits for the cores a tuning result did not prove: the result's proven
    clock, for each such core whose limit is above it. ``chosen`` is the
    profile's CPU result; else the newest result with a proven clock.
    ({core: MHz}, message); nothing found gives ({}, why)."""
    cpu = [r for r in results if r.kind == "cpu" and not r.stock and r.proven_fmax_mhz and r.offsets]
    pick = next((r for r in cpu if r.id == chosen), None) or max(cpu, key=lambda r: (r.created, r.id), default=None)
    if pick is None:
        return {}, "No tuning result with a proven clock was found; nothing filled"
    proven = round(pick.proven_fmax_mhz)
    weak = sorted(c for c in now if str(c) not in pick.offsets)
    if not weak:
        return {}, f"Every core passed in {pick.name}; nothing filled"
    out = {c: proven for c in weak if (now[c] is None or now[c] > proven) and MIN_MHZ <= proven <= MAX_MHZ}
    if not out:
        return {}, f"The weak cores already run at or below {proven} MHz; nothing filled"
    return out, f"Filled {len(out)} core(s) with {proven} MHz, the clock {pick.name} was proven at"
