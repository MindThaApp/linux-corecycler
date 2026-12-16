"""A per-boot marker: this app wrote to the firmware (power limits, PBO, profiles) this boot.

Set before every non-CO zensmu write. The firmware's own defaults can only be recorded
from a reading taken before any such write, so the marker keeps a later reading out.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from corecycler.config.paths import atomic_write, user_home

log = logging.getLogger(__name__)

MARKER_NAME = "power-written.json"
# zensmu commands that do not change power limits.
NOT_POWER = frozenset({"co", "shaper"})


def data_dir() -> Path:
    return user_home() / ".local" / "share" / "corecycler"


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def mark(base: Path | None = None) -> None:
    """Record, before the write, that firmware settings change this boot."""
    d = base or data_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
        atomic_write(d / MARKER_NAME, json.dumps({"boot_id": boot_id()}))
    except OSError as e:
        log.info("power write marker not written: %s", e)


def written_this_boot(base: Path | None = None) -> bool:
    """True when a write was marked this boot. An unreadable marker counts as written."""
    path = (base or data_dir()) / MARKER_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return not isinstance(data, dict) or not boot_id() or data.get("boot_id") == boot_id()
