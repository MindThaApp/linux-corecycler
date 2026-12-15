"""The one CPU stop temperature, shared by the Stress Test and Auto-Tuner tabs.

Both tabs show a spin box for ``AppSettings.tuner_stop_temp_c``. A change in
either one is saved and announced on ``stop_temp_bus().changed`` so the other
spin box follows at once.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QObject, Signal

from corecycler.power.limits_ranges import STOP_TEMP_MAX_C, STOP_TEMP_MIN_C, clamp_stop_temp

log = logging.getLogger(__name__)

STOP_TEMP_LABEL = "CPU stop temperature:"
STOP_TEMP_TOOLTIP = (
    "Safety backstop for the stress test and the Auto-Tuner. A test stops if the CPU "
    "passes this temperature. Set it above the chip's own slow-down temperature (Tctl) "
    "so normal throttling doesn't end tests."
)
STOP_WARNING_TEXT = "Tests will stop when the chip starts throttling"
TCTL_TOOLTIP = "The chip's own slow-down temperature (Tctl max), read from the ZenSMU limits."

__all__ = [
    "STOP_TEMP_LABEL",
    "STOP_TEMP_MAX_C",
    "STOP_TEMP_MIN_C",
    "STOP_TEMP_TOOLTIP",
    "STOP_WARNING_TEXT",
    "TCTL_TOOLTIP",
    "read_tctl_max",
    "save_stop_temp",
    "stop_below_tctl",
    "stop_temp_bus",
    "tctl_text",
]


class _StopTempBus(QObject):
    changed = Signal(int)


_bus: _StopTempBus | None = None


def stop_temp_bus() -> _StopTempBus:
    global _bus
    if _bus is None:
        _bus = _StopTempBus()
    return _bus


def save_stop_temp(value: float) -> int:
    """Store the CPU stop temperature and tell every spin box showing it."""
    from corecycler.config.settings import load_settings, save_settings

    value = clamp_stop_temp(value)
    settings = load_settings()
    if settings.tuner_stop_temp_c != value:
        settings.tuner_stop_temp_c = value
        save_settings(settings)
    stop_temp_bus().changed.emit(value)
    return value


def stop_below_tctl(stop_c: float, tctl_c: float | None) -> bool:
    """True when the test-stop temperature is at or below the chip's Tctl max."""
    return tctl_c is not None and stop_c <= tctl_c


def tctl_text(tctl_c: float | None) -> str:
    return f"Tctl: {tctl_c:g} °C" if tctl_c is not None else "Tctl: unknown"


def read_tctl_max() -> float | None:
    """The chip's Tctl max (one ZenSMU call), or None when it can't be read."""
    try:
        from corecycler.power.zensmu import ZenSmu

        zen = ZenSmu()
        pbo = zen.pbo_get() if zen.available() else None
    except (OSError, ValueError) as e:
        log.info("Tctl max not readable: %s", e)
        pbo = None
    return pbo.tctl_c if pbo is not None else None
