"""This PC's firmware default power values, recorded once per boot from a clean reading.

``board-defaults.json`` is the app's own file. A reading is clean only when nothing wrote
power settings first: no boot profile that sets power values, no write by this app this
boot. A clean reading replaces the stored one (newer firmware or BIOS settings win); any
other boot leaves the file as it is.
"""

from __future__ import annotations

import json
import logging
import tomllib
from datetime import datetime
from pathlib import Path

from corecycler.config.paths import mkdir_for_user
from corecycler.power import power_writes
from corecycler.profiles import store

log = logging.getLogger(__name__)

FILE_NAME = "board-defaults.json"
# Keys of the recorded values (the box keys of stock_values / zensmu apu and pbo).
KEYS = ("stapm", "slow", "fast", "apu_slow", "ppt", "tdc", "edc", "tctl", "scalar")
_APU_POWER = (
    "stapm_w",
    "slow_w",
    "fast_w",
    "power_mode",
    "stapm_time_s",
    "slow_time_s",
    "apu_slow_w",
    "tdc_soc_a",
    "edc_soc_a",
    "apu_skin_temp_c",
    "dgpu_skin_temp_c",
)
_PBO_POWER = ("ppt_w", "tdc_a", "edc_a", "tctl_c", "scalar")


def path(base: Path | None = None) -> Path:
    return (base or power_writes.data_dir()) / FILE_NAME


def load(base: Path | None = None) -> dict | None:
    """{"values": {...}, "boot_id": ..., "recorded_at": ...}, or None when missing or unusable."""
    try:
        data = json.loads(path(base).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    vals = data.get("values") if isinstance(data, dict) else None
    if not isinstance(vals, dict):
        return None
    clean = {k: v for k, v in vals.items() if k in KEYS and isinstance(v, int | float) and not isinstance(v, bool)}
    return {**data, "values": clean} if clean else None


def recorded_on(defaults: dict | None) -> str:
    """The date the values were recorded, for the editor note."""
    at = (defaults or {}).get("recorded_at")
    return str(at)[:10] if isinstance(at, str) else "an unknown date"


def profile_sets_power(toml: Path | str) -> bool:
    """True when a profile file sets power or PBO values (or cannot be read: not safe to assume)."""
    try:
        data = tomllib.loads(store._read_text(Path(toml)))
    except (OSError, ValueError):
        return True
    apu = data.get("apu") if isinstance(data.get("apu"), dict) else {}
    pbo = data.get("pbo") if isinstance(data.get("pbo"), dict) else {}
    return any(k in apu for k in _APU_POWER) or any(k in pbo for k in _PBO_POWER)


def unclean_reason(
    persist: dict | None,
    boot_source: str | None,
    remembered: bool = False,
    marker_base: Path | None = None,
) -> str | None:
    """Why the current reading is not the firmware default, or None when it is clean."""
    if power_writes.written_this_boot(marker_base):
        return "a power write was made this boot"
    problem = power_writes.tracking_problem(marker_base)
    if problem:
        return problem
    if remembered:
        return "values set from ZenWatt are recorded for this boot"
    if not isinstance(persist, dict):
        return "the ZenSMU boot service state is unknown"
    if persist.get("service_enabled") is True:
        active = persist.get("active_profile_path")
        if not isinstance(active, str) or profile_sets_power(active):
            return "the ZenSMU boot profile sets power values"
    if boot_source and profile_sets_power(boot_source):
        return "the boot profile sets power values"
    return None


def read_values(reading, pbo) -> dict:
    """The live values zensmu reports: power limits from telemetry, PBO limits from ``pbo get``."""
    raw = {
        "stapm": getattr(reading, "stapm_limit_w", None),
        "slow": getattr(reading, "slow_limit_w", None),
        "fast": getattr(reading, "fast_limit_w", None),
        "apu_slow": getattr(reading, "apu_slow_limit_w", None),
        "ppt": getattr(pbo, "ppt_w", None),
        "tdc": getattr(pbo, "tdc_a", None),
        "edc": getattr(pbo, "edc_a", None),
        "tctl": getattr(pbo, "tctl_c", None),
        "scalar": getattr(pbo, "scalar", None),
    }
    return {k: v for k, v in raw.items() if isinstance(v, int | float) and not isinstance(v, bool) and v > 0}


def record_if_clean(
    reading,
    pbo,
    persist: dict | None,
    boot_source: str | None,
    remembered: bool = False,
    base: Path | None = None,
) -> str | None:
    """Store the live values when this reading is clean. Returns None when recorded, else why not.
    The file is replaced atomically, only from a clean reading, and never written otherwise."""
    power_writes.start_tracking(base)
    boot = power_writes.boot_id()
    old = load(base)
    if old is not None and boot and old.get("boot_id") == boot:
        return "already recorded this boot"
    why = unclean_reason(persist, boot_source, remembered, base)
    if why:
        return why
    values = read_values(reading, pbo)
    if not all(k in values for k in ("stapm", "slow", "fast")):
        return "the power limits could not be read"
    text = json.dumps(
        {
            "schema": 1,
            "boot_id": boot,
            "recorded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "values": values,
        },
        indent=2,
    )
    try:
        target = path(base)
        mkdir_for_user(target.parent)
        store._replace(target, text + "\n")
    except OSError as e:
        log.info("board defaults not recorded: %s", e)
        return f"could not write the file: {e}"
    return None
