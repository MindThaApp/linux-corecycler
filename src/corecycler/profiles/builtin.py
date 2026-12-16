"""The built-in, read-only Stock profile.

Stock is made in memory from the chip's factory values and is never kept in
the profiles folder. Only Use at boot and Export need real files; those are
written beside the folder (see ``materialize``), never into it.
"""

from __future__ import annotations

import copy
import json
import tomllib
from typing import TYPE_CHECKING

from corecycler.config.paths import mkdir_for_user
from corecycler.power import fmax_floor, stock_values
from corecycler.profiles import board_defaults, store
from corecycler.profiles import workload as wl
from corecycler.profiles.results import STOCK_CPU, STOCK_GPU

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from corecycler.profiles.results import TuningResult

STOCK_ID = store.BUILTIN_STOCK_RULE  # what auto-switch rules store for the built-in
STOCK_KEY = "/builtin/stock"  # the list key: holds a '/', so it can never be a file stem
STOCK_NAME = "Stock"
BUILTIN_DIR_NAME = "zensmu-builtin"
READ_ONLY_TIP = "Stock is built in and read-only. Use Duplicate to make a copy you can edit."
NOT_READ = (
    "This PC's default power limits aren't recorded yet. They're recorded the first time ZenWatt "
    "starts after a boot with no profile applied at boot. Open ZenWatt within 10 minutes of a restart to record them."
)

# Profile field -> stock_values key, with the name shown to the user.
_STOCK_FIELDS = (
    ("stapm_w", "stapm", "STAPM"),
    ("slow_w", "slow", "Slow"),
    ("fast_w", "fast", "Fast"),
    ("ppt_w", "ppt", "PPT"),
    ("tdc_a", "tdc", "TDC"),
    ("edc_a", "edc", "EDC"),
    ("tctl_c", "tctl", "Tctl"),
    ("apu_slow_w", "apu_slow", "APU slow"),
    ("tdc_soc_a", "tdc_soc", "SoC TDC"),
    ("scalar", "scalar", "scalar"),
)
# Settings with no known stock value anywhere: Stock leaves them Not set (the chip keeps what it has).
_NO_STOCK = (
    ("stapm_time_s", "STAPM time"),
    ("slow_time_s", "Slow time"),
    ("edc_soc_a", "SoC EDC"),
    ("apu_skin_c", "APU skin temperature"),
    ("dgpu_skin_c", "dGPU skin temperature"),
    ("mode", "APU mode"),
)


def label(user_names: Iterable[str]) -> str:
    """The list label: plain "Stock", or "Stock (built-in)" beside a user profile of that name."""
    taken = any(n.casefold() == STOCK_NAME.casefold() for n in user_names)
    return f"{STOCK_NAME} (built-in)" if taken else STOCK_NAME


def stock_profile(defaults: dict | None = None) -> wl.WorkloadProfile:
    """Stock: this PC's recorded firmware defaults for every power value they cover, no Curve
    Optimizer offsets, iGPU at its stock cap, Fmax at the hardware maximum, Balanced.
    ``defaults`` is the board-defaults record; without one the power fields are Not set."""
    recorded = (defaults or {}).get("values") or {}
    fmax = fmax_floor.hardware_max_mhz()
    igpu = stock_values.DOCUMENTED.get("igpu_clk")
    prof = wl.WorkloadProfile(
        factory=True,
        name=STOCK_NAME,
        cpu_result=STOCK_CPU,
        gpu_result=STOCK_GPU,
        fmax_mhz=fmax,
        igpu_max_mhz=round(igpu) if igpu is not None else None,
        igpu_set=igpu is not None,
        os_power_mode="balanced",
    )
    for attr, key, _label in _STOCK_FIELDS:
        v = recorded.get(key)
        if v is None and key == "scalar":
            v = stock_values.DOCUMENTED.get("scalar")  # 1x is stock by definition
        setattr(prof, attr, round(v) if isinstance(v, int | float) else None)
    if prof.fmax_mhz is not None:
        prof.clock_limit_mhz = fmax_floor.stored_split(prof.fmax_mhz)[1]
    return prof


def refusal(prof: wl.WorkloadProfile, defaults: dict | None) -> str | None:
    """Why Stock must not be applied now, or None. Stock is never claimed on guesses."""
    if defaults is None:
        return NOT_READ
    # Only the three core limits are required (PPT when the chip reports it); the rest stays as it is.
    missing = [name for attr, _k, name in _STOCK_FIELDS[:3] if getattr(prof, attr) is None]
    if prof.fmax_mhz is None:
        missing.append("hardware maximum clock")
    if missing:
        return f"No factory value for {', '.join(missing)}; can't apply Stock"
    return None


def default_fields(prof: wl.WorkloadProfile) -> list[str]:
    """Names of the settings Stock leaves Not set (the firmware default stays in force)."""
    names = [name for attr, _k, name in _STOCK_FIELDS if getattr(prof, attr) is None]
    return [*names, *(name for attr, name in _NO_STOCK if getattr(prof, attr) is None)]


def left_note(prof: wl.WorkloadProfile) -> str:
    """ "left as they were: ..." for the settings Stock does not set, or ""."""
    left = default_fields(prof)
    return "left as they were: " + ", ".join(left) if left else ""


def unknown_note(prof: wl.WorkloadProfile, defaults: dict | None) -> str | None:
    """The editor's note: where the values come from, and why Stock cannot be applied or what it leaves alone."""
    why = refusal(prof, defaults)
    if why:
        return why
    note = f"This PC's defaults, recorded {board_defaults.recorded_on(defaults)}."
    left = default_fields(prof)
    return note + (" Not recorded, so left as they are: " + ", ".join(left) + "." if left else "")


def entry(prof: wl.WorkloadProfile, directory: Path | None = None) -> store.Entry:
    """The list entry; its path is where Use at boot and Export write the files (not yet created)."""
    return store.Entry(STOCK_KEY, builtin_path(directory), prof)


def builtin_path(directory: Path | None = None) -> Path:
    return (directory or store.default_dir()).parent / BUILTIN_DIR_NAME / f"{STOCK_NAME}.toml"


def materialize(
    prof: wl.WorkloadProfile,
    directory: Path | None,
    results: Iterable[TuningResult] = (),
    target: dict | None = None,
    into: Path | None = None,
) -> Path:
    """Write Stock's TOML and settings file (our own generated files, replaced atomically)
    beside the profiles folder, or into ``into`` (a scratch folder for a preview).
    Raises ValueError or OSError."""
    from corecycler.power import zenwatt_profile

    path = into / f"{STOCK_NAME}.toml" if into is not None else builtin_path(directory)
    toml_text, side_text = store.to_files(prof, None, None, results, target)
    mkdir_for_user(path.parent)
    store._replace(zenwatt_profile.sidecar_path(path), side_text)
    store._replace(path, toml_text)  # the TOML last
    return path


def is_current(prof: wl.WorkloadProfile, directory: Path | None, results: Iterable[TuningResult] = ()) -> bool:
    """True when the files at the built-in path hold what Stock is now (the target CPU aside)."""
    from corecycler.power import zenwatt_profile

    path = builtin_path(directory)
    try:
        toml_text, side_text = store.to_files(prof, None, None, results, None)
        have = tomllib.loads(store._read_text(path))
        have_side = json.loads(store._read_text(zenwatt_profile.sidecar_path(path)))
        want = tomllib.loads(toml_text)
    except (OSError, ValueError):
        return False
    have.pop("target", None)
    want.pop("target", None)
    return have == want and have_side == json.loads(side_text)


POWER_ATTRS = tuple(a for a, _k, _n in _STOCK_FIELDS) + tuple(a for a, _n in _NO_STOCK)


def for_boot(prof: wl.WorkloadProfile) -> wl.WorkloadProfile:
    """Stock as the boot profile: no power writes at boot (the firmware default is stock), only
    the clock limit, Curve Optimizer, iGPU and OS-mode resets."""
    boot = copy.deepcopy(prof)
    for attr in POWER_ATTRS:
        setattr(boot, attr, None)
    boot.flat_power = False
    return boot
