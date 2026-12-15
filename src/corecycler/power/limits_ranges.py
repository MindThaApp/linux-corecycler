"""One allowed range per clock, power and temperature knob.

The ZenSMU tab, the workload profile editor and the Auto-Tuner session limits
all build their spin boxes from these, so the same knob never offers
different bounds in different places.
"""

from __future__ import annotations

from corecycler.power.zensmu import MAX_WATTS, MIN_WATTS

# STAPM / Slow PPT / Fast PPT, in watts (zensmu refuses anything outside).
WATTS_MIN = MIN_WATTS
WATTS_MAX = MAX_WATTS

# Fmax (maximum boost clock), in MHz.
FMAX_MIN_MHZ = 400
FMAX_MAX_MHZ = 7000

# iGPU maximum clock, in MHz (the ZenSMU tab narrows this to the card's range).
IGPU_MIN_MHZ = 200
IGPU_MAX_MHZ = 4000

# CPU stop temperature for stress tests and the Auto-Tuner, in degrees C.
STOP_TEMP_MIN_C = 50
STOP_TEMP_MAX_C = 105
STOP_TEMP_DEFAULT_C = 95


def clamp_stop_temp(value: float) -> int:
    """A stop temperature rounded and held inside the allowed range."""
    return max(STOP_TEMP_MIN_C, min(STOP_TEMP_MAX_C, round(value)))
