"""The built-in, read-only Stock profile.

Stock is made in memory from the chip's factory values and is never kept in
the profiles folder. Only Use at boot and Export need real files; those are
written beside the folder (see ``materialize``), never into it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from corecycler.config.paths import mkdir_for_user
from corecycler.power import fmax_floor, stock_values
from corecycler.profiles import store
from corecycler.profiles import workload as wl
from corecycler.profiles.results import STOCK_CPU, STOCK_GPU

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from corecycler.profiles.results import TuningResult

STOCK_ID = "@stock"  # what auto-switch rules store; a user profile named "Stock" stays "Stock"
STOCK_NAME = "Stock"
BUILTIN_DIR_NAME = "zensmu-builtin"
READ_ONLY_TIP = "Stock is built in and read-only. Use Duplicate to make a copy you can edit."


def label(user_names: Iterable[str]) -> str:
    """The list label: plain "Stock", or "Stock (built-in)" beside a user profile of that name."""
    taken = any(n.casefold() == STOCK_NAME.casefold() for n in user_names)
    return f"{STOCK_NAME} (built-in)" if taken else STOCK_NAME


def stock_profile(fused: dict | None = None) -> wl.WorkloadProfile:
    """Factory settings: fused power limits (Not set when unknown), no Curve Optimizer
    offsets, iGPU at its stock cap, Fmax at the hardware maximum, Balanced."""
    stapm, slow, fast = (stock_values.stock(k, fused) for k in ("stapm", "slow", "fast"))
    fmax = stock_values.maximum("fmax")
    igpu = stock_values.stock("igpu_clk", fused)
    prof = wl.WorkloadProfile(
        name=STOCK_NAME,
        cpu_result=STOCK_CPU,
        gpu_result=STOCK_GPU,
        fmax_mhz=round(fmax) if fmax is not None else None,
        igpu_max_mhz=round(igpu) if igpu is not None else None,
        igpu_set=igpu is not None,
        stapm_w=_watts(stapm),
        slow_w=_watts(slow),
        fast_w=_watts(fast),
        os_power_mode="balanced",
    )
    if prof.fmax_mhz is not None:
        prof.clock_limit_mhz = fmax_floor.stored_split(prof.fmax_mhz)[1]
    return prof


def _watts(v: float | None) -> int | None:
    return round(v) if v is not None else None


def unknown_note(prof: wl.WorkloadProfile) -> str | None:
    """Why some Stock fields are Not set, or None when all are known."""
    missing = []
    if prof.stapm_w is None or prof.slow_w is None or prof.fast_w is None:
        missing.append("the factory power limits (STAPM, Slow, Fast)")
    if prof.fmax_mhz is None:
        missing.append("the hardware maximum clock")
    if not missing:
        return None
    return "Stock leaves " + " and ".join(missing) + " Not set: the chip has not reported them (shown as Stock ?)."


def entry(prof: wl.WorkloadProfile, directory: Path | None = None) -> store.Entry:
    """The list entry; its path is where Use at boot and Export write the files (not yet created)."""
    return store.Entry(STOCK_ID, builtin_path(directory), prof)


def builtin_path(directory: Path | None = None) -> Path:
    return (directory or store.default_dir()).parent / BUILTIN_DIR_NAME / f"{STOCK_NAME}.toml"


def materialize(
    prof: wl.WorkloadProfile,
    directory: Path | None,
    results: Iterable[TuningResult] = (),
    target: dict | None = None,
) -> Path:
    """Write Stock's TOML and settings file beside the profiles folder (our own generated
    files, replaced atomically) so the file-based boot and export paths can use them.
    Raises ValueError or OSError."""
    from corecycler.power import zenwatt_profile

    path = builtin_path(directory)
    toml_text, side_text = store.to_files(prof, None, None, results, target)
    mkdir_for_user(path.parent)
    store._replace(zenwatt_profile.sidecar_path(path), side_text)
    store._replace(path, toml_text)  # the TOML last
    return path
