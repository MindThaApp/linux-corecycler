"""
Graphics cards.

* AMD (amdgpu), Intel and NVIDIA (nouveau / nvidia hwmon) through
  /sys/class/drm, with temperatures, fan and power from the card's hwmon
  chip. (Upstream also reads NVIDIA cards through NVML; that needs a
  third-party package and is not vendored.)
"""

from __future__ import annotations

import os
import re

from corecycler.vendor.corex.core.hwmon import HwmonPool
from corecycler.vendor.corex.core.model import Device, DeviceKind, Group, Kind, Reading
from corecycler.vendor.corex.core.sysfs import Roots, list_dir, read_int, read_text, real

_VENDORS = {"0x1002": "AMD", "0x8086": "Intel", "0x10de": "NVIDIA"}
_PCI_IDS = ("/usr/share/hwdata/pci.ids", "/usr/share/misc/pci.ids", "/usr/share/pci.ids")


def pci_device_name(vendor: str, device: str, paths=_PCI_IDS) -> str | None:
    """Marketing name from pci.ids: ('0x1002', '0x73bf') -> 'Radeon RX 6800/6800 XT / 6900 XT'."""
    v, d = vendor.lower().removeprefix("0x"), device.lower().removeprefix("0x")
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                in_vendor = False
                for line in f:
                    if not line.strip() or line.startswith("#"):
                        continue
                    if not line.startswith("\t"):
                        if in_vendor:
                            return None           # left the vendor block without a match
                        in_vendor = line[:4].lower() == v
                    elif in_vendor and not line.startswith("\t\t") and line[1:5].lower() == d:
                        name = line[5:].strip()
                        m = re.search(r"\[(.+)\]", name)
                        return m.group(1) if m else name
        except OSError:
            continue
    return None


def _current_dpm_mhz(path: str) -> float | None:
    """amdgpu pp_dpm_sclk: the line ending in '*' is the active level ('1: 2400Mhz *')."""
    for line in (read_text(path) or "").splitlines():
        if line.rstrip().endswith("*"):
            m = re.search(r"(\d+)\s*Mhz", line, re.IGNORECASE)
            if m:
                return float(m.group(1))
    return None


class GpuSource:
    def __init__(self, roots: Roots, pci_ids=_PCI_IDS):
        self.roots = roots
        self.pci_ids = pci_ids
        self._names: dict[str, str] = {}

    def close(self):
        pass

    def sample(self, now: float, pool: HwmonPool) -> list[Device]:
        devices: list[Device] = []
        base = self.roots.s("class", "drm")
        for card in list_dir(base):
            if not re.fullmatch(r"card\d+", card):
                continue
            dev = os.path.join(base, card, "device")
            vendor = read_text(os.path.join(dev, "vendor"))
            if vendor not in _VENDORS:
                continue
            devices.append(self._sysfs_card(card, dev, vendor, pool))
        return devices

    def _name(self, card: str, dev: str, vendor: str) -> str:
        if card not in self._names:
            device_id = read_text(os.path.join(dev, "device")) or ""
            nice = pci_device_name(vendor, device_id, self.pci_ids)
            self._names[card] = nice or f"{_VENDORS[vendor]} GPU"
        return self._names[card]

    def _sysfs_card(self, card: str, dev: str, vendor: str, pool: HwmonPool) -> Device:
        p = f"gpu/{card}"
        chips = pool.take_by_device(real(dev))
        groups = []
        hw = [r for c in chips for r in c.readings()]
        temps = [r for r in hw if r.kind == Kind.TEMP]
        if temps:
            groups.append(Group("Temperatures", tuple(temps)))

        load = []
        busy = read_int(os.path.join(dev, "gpu_busy_percent"))
        if busy is not None:
            load.append(Reading(f"{p}/load", "GPU", Kind.LOAD, float(busy)))
        used = read_int(os.path.join(dev, "mem_info_vram_used"))
        total = read_int(os.path.join(dev, "mem_info_vram_total"))
        if used is not None and total:
            load.append(Reading(f"{p}/vram_load", "VRAM", Kind.LOAD, 100.0 * used / total))
        groups.append(Group("Load", tuple(load)))
        if used is not None and total:
            groups.append(Group("Memory", (
                Reading(f"{p}/vram_used", "VRAM used", Kind.DATA, float(used)),
                Reading(f"{p}/vram_total", "VRAM total", Kind.DATA, float(total)),
            )))
        groups.append(Group("Power", tuple(r for r in hw if r.kind == Kind.POWER)))

        clocks = []
        sclk = _current_dpm_mhz(os.path.join(dev, "pp_dpm_sclk"))
        mclk = _current_dpm_mhz(os.path.join(dev, "pp_dpm_mclk"))
        if sclk is None:                                     # Intel i915
            i915 = read_int(os.path.join(base_card(dev), "gt_cur_freq_mhz"))
            sclk = float(i915) if i915 else None
        if sclk:
            clocks.append(Reading(f"{p}/clock_core", "Core", Kind.CLOCK, sclk))
        if mclk:
            clocks.append(Reading(f"{p}/clock_mem", "Memory", Kind.CLOCK, mclk))
        groups.append(Group("Clocks", tuple(clocks)))
        groups.append(Group("Fans", tuple(r for r in hw if r.kind == Kind.FAN)))
        groups.append(Group("Voltages", tuple(r for r in hw if r.kind == Kind.VOLT)))

        return Device(p, self._name(card, dev, vendor), DeviceKind.GPU,
                      f"{_VENDORS[vendor]} · {card}").with_groups(groups)


def base_card(dev: str) -> str:
    """/sys/class/drm/card0/device -> /sys/class/drm/card0"""
    return os.path.dirname(dev)
