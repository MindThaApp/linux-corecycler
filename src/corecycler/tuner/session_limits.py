"""Per-session Fmax and power limits (TunerConfig.session_*), and the iGPU clock read.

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
    return bool(cfg.session_fmax_mhz or cfg.session_power_w)


def ignored_igpu_note(cfg: TunerConfig) -> str:
    """A line for a CPU session saved with an iGPU clock ('' when none): the
    Auto-Tuner leaves the iGPU clock as it is in force."""
    if not cfg.session_igpu_mhz:
        return ""
    return (
        f"This session was saved with an iGPU clock of {cfg.session_igpu_mhz} MHz; it is ignored and the "
        "iGPU clock stays as it is (set it in the iGPU Tuning tab)."
    )


def apply_power_limits(watts: list[int], zen: ZenSmu) -> tuple[bool, list[str]]:
    """Write STAPM/Slow/Fast for a session. (ok, log lines)."""
    stapm, slow, fast = watts
    # The app bounds watts itself; zensmu's generic 100 W guard would refuse stock limits.
    ok, msg = zen.set_limits(stapm, slow, fast, allow_extreme=True)
    if not ok and "firmware clamped" in msg:
        # Not above the board ceiling: zensmu reports the cap (and may roll back); safe to run.
        return True, [
            f"Session power limits {stapm}/{slow}/{fast} W capped by the board (actual limits logged next): {msg}"
        ]
    if not ok:
        return False, [f"Session power limits {stapm}/{slow}/{fast} W could not be set: {msg}"]
    return True, [f"Session power limits set to {stapm}/{slow}/{fast} W"]


def apply_session_limits(cfg: TunerConfig, zen: ZenSmu | None = None) -> tuple[bool, list[str]]:
    """Write the chosen limits. (ok, log lines); the first failure stops and
    is reported, because a session must not run under other conditions. The
    iGPU clock is not touched: the iGPU Tuning tab owns it."""
    if not wanted(cfg):
        return True, []
    from corecycler.power import zensmu as zs

    lines: list[str] = []
    zen = zen or zs.ZenSmu()
    if cfg.session_fmax_mhz:
        from corecycler.power import fmax_floor

        # The SMU alone (no Linux clock limit during tuning); the read-back
        # teaches the firmware floor.
        ok, msg, back = fmax_floor.write_fmax(zen, cfg.session_fmax_mhz)
        if not ok:
            return False, [f"Session Fmax {cfg.session_fmax_mhz} MHz could not be set: {msg}"]
        if back is not None and back > cfg.session_fmax_mhz + fmax_floor.SLACK_MHZ:
            lines.append(f"Session Fmax {cfg.session_fmax_mhz} MHz is below the firmware floor: runs at {back:g} MHz")
        else:
            lines.append(f"Session Fmax set to {cfg.session_fmax_mhz} MHz")
    if cfg.session_power_w:
        ok, more = apply_power_limits(cfg.session_power_w, zen)
        lines += more
        if not ok:
            return False, lines
    return True, lines


def read_igpu_cap(igpu: IgpuClock | None = None) -> int | None:
    """The iGPU maximum clock in force when it is capped (manual), else None."""
    from corecycler.power.igpu_clock import IgpuClock

    st = (igpu or IgpuClock()).read()
    if st is None or st.level != "manual":
        return None
    return st.od_max
