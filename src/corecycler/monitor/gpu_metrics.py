"""Power split of an AMD APU from the amdgpu ``gpu_metrics`` file.

The file is a binary table with a 4-byte header (``u16 structure_size``, ``u8 format_revision``,
``u8 content_revision``). Only format 3, content 0 (``gpu_metrics_v3_0``, used by Strix Halo and
Strix Point APUs) is understood; other formats give ``None`` so the caller can hide the split.

Offsets (natural alignment, little endian, power in milliwatts), checked against the struct and
against a live Ryzen AI Max+ 395 (the package value equals the amdgpu hwmon ``power1_input``, and
the per-core values add up to the all-core value):

* 112  u32  socket / package power
* 124  u32  GFX (GPU) power
* 132  u32  all-core CPU power
* 136  u16[16]  per-core power, right after the all-core value
"""

from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass
from pathlib import Path

DRM_ROOT = "/sys/class/drm"

FORMAT, CONTENT = 3, 0
OFF_PACKAGE, OFF_GFX, OFF_ALLCORE, OFF_CORES = 112, 124, 132, 136
CORE_SLOTS = 16
MIN_SIZE = OFF_CORES + 2 * CORE_SLOTS
_U32_NONE = 0xFFFFFFFF
_U16_NONE = 0xFFFF


@dataclass(frozen=True)
class PowerSplit:
    """Watts. ``rest`` is what the package draws beyond the CPU and GPU cores
    (memory controller, RAM interface, fabric, caches, display, media, I/O), shown as "Memory & SoC"."""

    package_w: float
    cpu_w: float
    gpu_w: float
    core_w: tuple[float | None, ...]  # per core slot; None = the slot is not reported

    @property
    def rest_w(self) -> float:
        return max(0.0, self.package_w - self.cpu_w - self.gpu_w)


def parse_metrics(blob: bytes) -> PowerSplit | None:
    """The power split of a ``gpu_metrics_v3_0`` blob, or None for any other / damaged table."""
    if len(blob) < MIN_SIZE:
        return None
    size, fmt, content = struct.unpack_from("<HBB", blob, 0)
    if (fmt, content) != (FORMAT, CONTENT) or size > len(blob) or size < MIN_SIZE:
        return None
    package, gpu, cpu = (struct.unpack_from("<I", blob, o)[0] for o in (OFF_PACKAGE, OFF_GFX, OFF_ALLCORE))
    if _U32_NONE in (package, gpu, cpu):
        return None
    cores = struct.unpack_from(f"<{CORE_SLOTS}H", blob, OFF_CORES)
    return PowerSplit(
        package / 1000.0, cpu / 1000.0, gpu / 1000.0, tuple(None if c == _U16_NONE else c / 1000.0 for c in cores)
    )


def find_amdgpu_metrics(drm_root: str = DRM_ROOT) -> Path | None:
    """The ``gpu_metrics`` file of the first card driven by amdgpu that has one (by driver, not by name)."""
    try:
        cards = sorted(c for c in os.listdir(drm_root) if re.fullmatch(r"card\d+", c))
    except OSError:
        return None
    for card in cards:
        dev = os.path.join(drm_root, card, "device")
        try:
            driver = os.path.basename(os.path.realpath(os.path.join(dev, "driver")))
        except OSError:
            continue
        metrics = Path(dev) / "gpu_metrics"
        if driver == "amdgpu" and metrics.is_file():
            return metrics
    return None


def read_split(path: Path) -> PowerSplit | None:
    try:
        return parse_metrics(path.read_bytes())
    except OSError:
        return None
