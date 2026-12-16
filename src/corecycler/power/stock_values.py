"""Stock (factory/default) and maximum values shown beside the ZenSMU boxes.

Stock is the factory value the chip reports (``pbo get`` status.fused) or a
short table of documented values. Maximum comes from what the board reported
(learned ceilings) or the CPU/iGPU itself. Nothing is invented: unknown shows
"?". This module never writes to disk.
"""

from __future__ import annotations

from pathlib import Path

from corecycler.power import board_limits

# Documented stock values for this chip (Ryzen AI Max+ 395); scalar 1x is stock.
DOCUMENTED = {"scalar": 1, "igpu_clk": 2900}
# Box key -> field of ``zensmu pbo get`` status.fused (the factory values the chip reports).
FUSED_FIELDS = {
    "ppt": "ppt_w",
    "slow": "slow_w",
    "fast": "fast_w",
    "apu_slow": "apu_slow_w",
    "tdc": "vdd_tdc_a",
    "tdc_soc": "soc_tdc_a",
    "stapm": "tdp_w",
    "tctl": "tjmax_c",
    "edc": "edc_a",
}
_CPUFREQ = Path("/sys/devices/system/cpu/cpu0/cpufreq")


def stock(key: str, fused: dict | None = None) -> float | None:
    """Factory value the chip reports (null/missing -> None), else a documented one."""
    field = FUSED_FIELDS.get(key)
    v = (fused or {}).get(field) if field else None
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
        return v
    return DOCUMENTED.get(key)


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
