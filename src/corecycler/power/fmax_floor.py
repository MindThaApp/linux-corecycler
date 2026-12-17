"""Fmax below the firmware floor.

Some chips do not take an Fmax below a firmware floor: the SMU sets the floor
instead (Strix Halo: asking for 4000 MHz gives 4150). The floor is learned
from the read-back after a write and kept with the board's power ceilings
(corecycler.power.board_limits).

A lower request then runs as two halves: the SMU Fmax at the floor, plus a
Linux clock limit (cpufreq ``scaling_max_freq`` on every CPU) at the
requested value through FreqCapper, which records every original first. The
Linux limit is lifted when Fmax is raised to or above the floor, on a reset,
and at start-up when it no longer stands for a live Fmax. A limit equal to
the boot profile's CPU clock limit (corecycler.power.boot_profile) is kept:
it is put back at every boot and after sleep.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.power import board_limits

if TYPE_CHECKING:
    from corecycler.engine.freq_cap import FreqCapper

log = logging.getLogger(__name__)

FLOOR_KEY = "fmax_floor_mhz"
SLACK_MHZ = 25


def floor_mhz(path: Path | None = None) -> int | None:
    """The learned firmware Fmax floor, or None when none is known."""
    return board_limits.load(path).get(FLOOR_KEY)


def learn(requested: float, readback: float | None, path: Path | None = None) -> int | None:
    """Update the floor from one write's read-back; returns the floor now known."""
    known = floor_mhz(path)
    if readback is None:
        return known
    if readback > requested + SLACK_MHZ:
        floor = round(readback)
        if floor != known:
            log.info("Fmax %g MHz read back as %g MHz: firmware floor %d MHz", requested, readback, floor)
            board_limits.remember(FLOOR_KEY, floor, path)
        return floor
    if known is not None and requested < known - SLACK_MHZ and readback <= requested + SLACK_MHZ:
        # The firmware took a value below the floor we knew: it is gone.
        board_limits.remember(FLOOR_KEY, None, path)
        return None
    return known


def split(requested: int, floor: int | None) -> tuple[int, int | None]:
    """(SMU Fmax, Linux clock limit or None) for a requested Fmax."""
    if floor is not None and requested < floor:
        return floor, requested
    return requested, None


_SYS_CPU = Path("/sys/devices/system/cpu")


def hardware_max_mhz(base: Path | None = None) -> int | None:
    """The lowest ``cpuinfo_max_freq`` of the CPUs in MHz, or None when unreadable."""
    tops = []
    try:
        dirs = sorted((base or _SYS_CPU).glob("cpu[0-9]*/cpufreq"))
    except OSError:
        return None
    for d in dirs:
        try:
            tops.append(int((d / "cpuinfo_max_freq").read_text().strip()) // 1000)
        except (OSError, ValueError):
            continue
    return min(tops) if tops else None


def stored_split(fmax: float | None, base: Path | None = None) -> tuple[float | None, int | None]:
    """(TOML Fmax, Linux clock limit) a profile stores for a requested Fmax.

    Below a known firmware floor the SMU gets the floor; with the floor
    unknown the limit holds the request too, so boot never runs faster than
    the profile says. The limit is whole MHz rounded down (never above the
    request) and at most the CPUs' hardware maximum when that is readable."""
    if fmax is None:
        return None, None
    want = math.floor(fmax)
    floor = floor_mhz()
    if floor is None:
        toml, limit = fmax, want
    elif want < floor:
        toml, limit = floor, want
    else:
        return fmax, None
    top = hardware_max_mhz(base)
    return toml, (min(limit, top) if top is not None else limit)


def hint(requested: float, floor: int | None = None) -> str | None:
    """The line shown beside an Fmax box below the floor, else None."""
    floor = floor if floor is not None else floor_mhz()
    if floor is None or requested >= floor:
        return None
    return f"Firmware floor {floor} MHz; Linux clock limit used for {requested:g}"


def _capper() -> FreqCapper:
    from corecycler.engine.freq_cap import FreqCapper

    return FreqCapper()


def read_fmax(zen) -> float | None:
    """The live SMU Fmax, or None when it cannot be read."""
    try:
        pbo = zen.pbo_get()
    except Exception as e:
        log.info("Fmax read-back failed: %s", e)
        return None
    v = getattr(pbo, "fmax_mhz", None)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


_REFUSED = re.compile(
    r"verification failed.*?requested\s+(\d+(?:\.\d+)?).*?hardware reports\s+(\d+(?:\.\d+)?)", re.I | re.S
)


def floor_from_refusal(requested: float, msg: str) -> int | None:
    """The floor named by zensmu's read-after-write refusal of an Fmax
    ("requested 3650 MHz, hardware reports 4150 MHz"), or None when the
    message is anything else or the hardware did not sit above the request."""
    m = _REFUSED.search(msg or "")
    if m is None or abs(float(m.group(1)) - requested) > SLACK_MHZ:
        return None
    got = float(m.group(2))
    return round(got) if got > requested + SLACK_MHZ else None


def write_fmax(
    zen, mhz: int, allow_extreme: bool = False, written: tuple[bool, str] | None = None
) -> tuple[bool, str, float | None]:
    """The SMU half only: write, read back, learn the floor. (ok, msg, read-back).
    ``written``: the (ok, message) of this write already sent elsewhere (a
    profile's one privileged batch); it is not sent again.

    zensmu checks every write by reading it back: below the floor the SMU
    takes the floor, zensmu reports the mismatch, puts the old value back
    and fails. That report names the floor: it is learned, and the SMU is
    set to the floor instead (the caller's Linux limit holds the request)."""
    from corecycler.power.zensmu import pbo_set_args

    if written is None:
        ok, msg = zen.run_write(pbo_set_args({"fmax": int(mhz)}), allow_extreme=allow_extreme)
    else:
        ok, msg = written
    floor = None if ok else floor_from_refusal(mhz, msg)
    if not ok and floor is None:
        return False, msg, None
    if floor is not None:
        log.info("Fmax %d MHz refused: firmware floor %d MHz (%s)", mhz, floor, msg)
        learn(mhz, floor)
        ok, msg = zen.run_write(pbo_set_args({"fmax": floor}), allow_extreme=allow_extreme)
        if not ok:
            return False, msg, None
    back = read_fmax(zen)
    if back is None and floor is not None:
        back = float(floor)  # zensmu verified this write itself
    learn(mhz, back)
    return True, msg, back


@dataclass(frozen=True)
class FmaxResult:
    ok: bool
    message: str
    smu_mhz: float | None = None  # the SMU Fmax read back
    limit_mhz: int | None = None  # the Linux clock limit in force, or None


def apply_fmax(
    zen,
    requested: float,
    capper: FreqCapper | None = None,
    allow_extreme: bool = False,
    stored_limit: int | None = None,
    written: tuple[bool, str] | None = None,
) -> FmaxResult:
    """Set Fmax to ``requested``: below the floor, SMU at the floor plus the
    Linux clock limit; at or above it, the SMU alone and no Linux limit.
    ``stored_limit`` is the limit a profile stores (what Use at boot sets);
    it decides when neither the floor nor the read-back is known. ``written``:
    the SMU write was already sent (see write_fmax)."""
    requested = round(requested)
    floor = floor_mhz()
    smu, _limit = split(requested, floor)
    ok, msg, back = write_fmax(zen, smu, allow_extreme, written)
    if not ok:
        return FmaxResult(False, msg)
    return finish(zen, requested, smu, back, capper, stored_limit if floor is None else None)


def finish(
    zen,
    requested: int,
    smu: int,
    back: float | None,
    capper: FreqCapper | None = None,
    fallback_limit: int | None = None,
) -> FmaxResult:
    """The Linux half, after the SMU took ``smu`` and read back ``back``:
    hold ``requested`` with a clock limit when the SMU sits above it, else
    lift any limit. Without a read-back and with the SMU at the request
    (floor unknown), ``fallback_limit`` decides."""
    if getattr(zen, "dry_run", False) is True:
        return FmaxResult(True, "dry run: nothing changed", back)
    if back is not None:
        # The read-back decides: a floor learned just now, or none after all.
        limit = requested if back > requested + SLACK_MHZ else None
    else:
        limit = requested if smu > requested else fallback_limit
    capper = capper or _capper()
    if limit is None:
        if not capper.clear_ceiling():
            return FmaxResult(False, f"Fmax {requested} MHz set; the Linux clock limit could not be lifted", back)
        return FmaxResult(True, f"Fmax {requested} MHz", back)
    floor = round(back) if back is not None else smu
    reason = capper.set_ceiling(limit * 1000)
    if reason:
        return FmaxResult(
            False, f"Fmax is at the firmware floor {floor} MHz; Linux clock limit {limit} MHz failed: {reason}", back
        )
    return FmaxResult(
        True, f"Fmax {limit} MHz: firmware floor {floor} MHz plus Linux clock limit {limit} MHz", back, limit
    )


def limit_mhz(capper: FreqCapper | None = None) -> int | None:
    """The Linux clock limit in force for a low Fmax, or None."""
    khz = (capper or _capper()).ceiling_khz()
    return khz // 1000 if khz else None


def at_hardware_max(base: Path = Path("/sys/devices/system/cpu")) -> bool | None:
    """True when every CPU's ``scaling_max_freq`` is at its hardware maximum
    (no Linux clock limit of any kind), False when one is lower, None when unreadable."""
    seen = False
    try:
        dirs = sorted(base.glob("cpu[0-9]*/cpufreq"))
    except OSError:
        return None
    for d in dirs:
        try:
            cur = int((d / "scaling_max_freq").read_text().strip())
            top = int((d / "cpuinfo_max_freq").read_text().strip())
        except (OSError, ValueError):
            continue
        seen = True
        if cur < top:
            return False
    return True if seen else None


def lift(capper: FreqCapper | None = None) -> bool:
    """Reset path: drop the Linux clock limit. True when none stays."""
    return (capper or _capper()).clear_ceiling()


def ceiling_still_valid(ceiling_khz: int, zen=None) -> bool:
    """True while the live SMU Fmax sits at the known floor and the limit is
    below it: the request the limit stands for is still in force. The boot
    profile's CPU clock limit stands for that profile and is always valid."""
    from corecycler.power import boot_profile

    if boot_profile.holds(ceiling_khz):
        return True
    floor = floor_mhz()
    if floor is None or ceiling_khz // 1000 >= floor:
        return False
    if zen is None:
        from corecycler.power.zensmu import ZenSmu

        zen = ZenSmu()
    back = read_fmax(zen)
    return back is not None and abs(back - floor) <= SLACK_MHZ


def sync(zen, capper: FreqCapper | None = None) -> bool:
    """After a reset or rollback: lift the Linux limit when the live Fmax no
    longer stands for it. True when nothing stale stays."""
    capper = capper or _capper()
    khz = capper.ceiling_khz()
    if not khz or ceiling_still_valid(khz, zen):
        return True
    return capper.clear_ceiling()
