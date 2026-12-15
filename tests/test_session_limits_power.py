"""Session power limits above zensmu's generic 100 W guard must still apply."""

from unittest.mock import MagicMock

from corecycler.tuner import session_limits
from corecycler.tuner.config import TunerConfig


def test_session_power_passes_the_100w_guard():
    zen = MagicMock()
    zen.set_limits.return_value = (True, "Limits applied")
    cfg = TunerConfig(session_power_w=[132, 152, 154])
    ok, _ = session_limits.apply_session_limits(cfg, zen=zen)
    assert ok
    zen.set_limits.assert_called_once_with(132, 152, 154, allow_extreme=True)


def test_a_board_capped_limit_still_starts_and_is_noted():
    # zensmu reports a firmware clamp as an error, but the SMU took the
    # command and runs at the (lower) board ceiling: the session may start.
    zen = MagicMock()
    zen.set_limits.return_value = (
        False,
        "error: motherboard/bios firmware clamped apu.fast_w (req 160W cap 154) "
        "(SMU accepted the command but capped the limit at the board VRM/BIOS ceiling)",
    )
    ok, lines = session_limits.apply_session_limits(TunerConfig(session_power_w=[132, 152, 160]), zen=zen)
    assert ok
    assert any("capped" in line for line in lines)


def test_a_real_power_failure_still_refuses():
    zen = MagicMock()
    zen.set_limits.return_value = (False, "error: root required")
    ok, _ = session_limits.apply_session_limits(TunerConfig(session_power_w=[132, 152, 154]), zen=zen)
    assert not ok
