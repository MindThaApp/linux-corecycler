"""Stock (factory/default) and maximum values shown beside the ZenSMU boxes.

Stock comes from, in order: a value read once before anything here changed
the chip and kept in board-limits.json under ``stock_<key>``; or a short table
of documented values. Maximum comes from what the board reported (learned
ceilings) or the CPU/iGPU itself. Nothing is invented: unknown shows "?".
A value this app wrote is never kept as stock.
"""

from __future__ import annotations

import logging
from pathlib import Path

from corecycler.power import board_limits

log = logging.getLogger(__name__)

PREFIX = "stock_"
# Documented stock values for this chip (Ryzen AI Max+ 395); scalar 1x is stock.
DOCUMENTED = {"scalar": 1, "igpu_clk": 2900}
_CPUFREQ = Path("/sys/devices/system/cpu/cpu0/cpufreq")

_changed = False  # this app wrote to the chip: later reads are no longer stock


def mark_changed() -> None:
    """A write is about to reach the chip; stop learning stock values."""
    global _changed
    _changed = True


def changed() -> bool:
    return _changed


def stock(key: str, path: Path | None = None) -> int | None:
    learned = board_limits.load(path).get(PREFIX + key)
    return learned if learned is not None else DOCUMENTED.get(key)


def record_first_seen(key: str, value: float | None, path: Path | None = None, clean: bool = True) -> bool:
    """Keep ``value`` as stock for ``key`` if none is known and nothing here
    (or a persistent profile, ``clean`` False) changed the chip first."""
    if value is None or _changed or not clean or value <= 0:
        return False
    if stock(key, path) is not None:
        return False
    board_limits.remember(PREFIX + key, round(value), path)
    return True


def maximum(key: str, path: Path | None = None) -> int | None:
    """Known ceiling: learned board limit, or the CPU's own max clock for Fmax."""
    if key == "fmax":
        try:
            return round(int((_CPUFREQ / "cpuinfo_max_freq").read_text()) / 1000)
        except (OSError, ValueError):
            return None
    return board_limits.load(path).get(key) if key in ("stapm", "slow", "fast") else None


def hint(stock_v: float | None, max_v: float | None, unit: str) -> str:
    """ "Stock 132 W · Max 154 W"; Max only when known, "Stock ?" when not."""
    s = f"Stock {stock_v:g}{unit}" if stock_v is not None else "Stock ?"
    return s if max_v is None else f"{s} · Max {max_v:g}{unit}"
