"""Extra sensors for the Monitor tab's engine: the APU power split and the zensmu power limits."""

from __future__ import annotations

from typing import TYPE_CHECKING

from corecycler.monitor import gpu_metrics, limits
from corecycler.vendor.corex.core.model import Device, DeviceKind, Group, Kind, Reading

if TYPE_CHECKING:
    from pathlib import Path

DEVICE_ID = "power"
SPLIT_IDS = {
    "package": "power/split/package",
    "cpu": "power/split/cpu",
    "gpu": "power/split/gpu",
    "rest": "power/split/rest",
}


def core_power_id(slot: int) -> str:
    return f"power/core/{slot}"


def limit_ids(key: str) -> tuple[str, str, str]:
    """(value, limit, used) reading ids of one zensmu limit."""
    return f"power/limit/{key}/value", f"power/limit/{key}/limit", f"power/limit/{key}/used"


class PowerSource:
    """Engine source (``sample(now, pool)``) for one device, "Power and limits".

    ``metrics_path`` is detected by driver when not given; ``poller`` is a TelemetryPoller or None
    (zensmu missing). Whatever is not available is left out, and a device with nothing is not shown.
    """

    def __init__(
        self,
        metrics_path: Path | None = None,
        poller: limits.TelemetryPoller | None = None,
        drm_root: str = gpu_metrics.DRM_ROOT,
    ):
        self._path = metrics_path if metrics_path is not None else gpu_metrics.find_amdgpu_metrics(drm_root)
        self.poller = poller

    @property
    def has_split(self) -> bool:
        return self._path is not None

    def sample(self, now: float, pool) -> list[Device]:
        groups = []
        split = gpu_metrics.read_split(self._path) if self._path else None
        if split is not None:
            groups.append(
                Group(
                    "Power split",
                    (
                        Reading(SPLIT_IDS["package"], "Package", Kind.POWER, split.package_w),
                        Reading(SPLIT_IDS["cpu"], "CPU cores", Kind.POWER, split.cpu_w),
                        Reading(SPLIT_IDS["gpu"], "GPU", Kind.POWER, split.gpu_w),
                        Reading(SPLIT_IDS["rest"], "Rest (SoC, memory, I/O)", Kind.POWER, split.rest_w),
                    ),
                )
            )
            cores = tuple(
                Reading(core_power_id(i), f"Core {i}", Kind.POWER, w)
                for i, w in enumerate(split.core_w)
                if w is not None
            )
            groups.append(Group("CPU core power", cores))
        data = self.poller.latest() if self.poller else None
        if data:
            readings = []
            for row in limits.parse_limits(data):
                value_id, limit_id, used_id = limit_ids(row.key)
                readings += [
                    Reading(value_id, row.label, Kind.POWER, row.value_w),
                    Reading(limit_id, f"{row.label} limit", Kind.POWER, row.limit_w),
                    Reading(used_id, f"{row.label} in use", Kind.LOAD, 100.0 * row.used),
                ]
            groups.append(Group("Power limits", tuple(readings)))
        device = Device(DEVICE_ID, "Power and limits", DeviceKind.SYSTEM, "amdgpu gpu_metrics · zensmu")
        return [device.with_groups(groups)] if any(g.readings for g in groups) else []
