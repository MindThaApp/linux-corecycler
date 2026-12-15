"""Per-session Fmax, power limits and iGPU clock cap (TunerConfig.session_*).

Applied before a session starts so it tunes under the conditions the user
chose, then recorded with the session like the limits read at start.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from corecycler.power.igpu_clock import IgpuClock
    from corecycler.power.zensmu import ZenSmu
    from corecycler.tuner.config import TunerConfig


def wanted(cfg: TunerConfig) -> bool:
    return bool(cfg.session_fmax_mhz or cfg.session_power_w or cfg.session_igpu_mhz)


def apply_session_limits(
    cfg: TunerConfig, zen: ZenSmu | None = None, igpu: IgpuClock | None = None
) -> tuple[bool, list[str]]:
    """Write the chosen limits. (ok, log lines); the first failure stops and
    is reported, because a session must not run under other conditions."""
    if not wanted(cfg):
        return True, []
    from corecycler.power import zensmu as zs
    from corecycler.power.igpu_clock import IgpuClock

    lines: list[str] = []
    if cfg.session_fmax_mhz or cfg.session_power_w:
        zen = zen or zs.ZenSmu()
    if cfg.session_fmax_mhz:
        ok, msg = zen.run_write(zs.pbo_set_args({"fmax": cfg.session_fmax_mhz}))
        if not ok:
            return False, [f"Session Fmax {cfg.session_fmax_mhz} MHz could not be set: {msg}"]
        lines.append(f"Session Fmax set to {cfg.session_fmax_mhz} MHz")
    if cfg.session_power_w:
        stapm, slow, fast = cfg.session_power_w
        # The app bounds watts itself; zensmu's generic 100 W guard would refuse stock limits.
        ok, msg = zen.set_limits(stapm, slow, fast, allow_extreme=True)
        if not ok and "firmware clamped" in msg:
            # Not above the board ceiling: zensmu reports the cap (and may roll back); safe to run.
            lines.append(
                f"Session power limits {stapm}/{slow}/{fast} W capped by the board (actual limits logged next): {msg}"
            )
        elif not ok:
            return False, [*lines, f"Session power limits {stapm}/{slow}/{fast} W could not be set: {msg}"]
        else:
            lines.append(f"Session power limits set to {stapm}/{slow}/{fast} W")
    if cfg.session_igpu_mhz:
        ok, msg = (igpu or IgpuClock()).set_max(cfg.session_igpu_mhz)
        if not ok:
            return False, [*lines, f"Session iGPU clock {cfg.session_igpu_mhz} MHz could not be set: {msg}"]
        lines.append(f"Session iGPU max clock set to {cfg.session_igpu_mhz} MHz")
    return True, lines


def read_igpu_cap(igpu: IgpuClock | None = None) -> int | None:
    """The iGPU maximum clock in force when it is capped (manual), else None."""
    from corecycler.power.igpu_clock import IgpuClock

    st = (igpu or IgpuClock()).read()
    if st is None or st.level != "manual":
        return None
    return st.od_max
