"""Settings that appear in more than one place say which kind they are: saved
in a profile, live on the chip, per session, or the persistent iGPU cap."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtWidgets import QApplication

from corecycler.gui.widgets import limit_hint
from corecycler.power.igpu_boot import BootStatus, enforced_hint, enforced_text
from corecycler.power.igpu_clock import IgpuClockState
from corecycler.power.zensmu import PboInfo, ZenSmu


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _clock_state(od_max: int, level: str = "manual") -> IgpuClockState:
    return IgpuClockState(
        level=level,
        od_min=600,
        od_max=od_max,
        range_min=600,
        range_max=2900,
        current_mhz=800,
    )


def zensmu_tab(boot: BootStatus | None = None, live: int = 2650):
    from corecycler.gui.zensmu_tab import ZenSmuTab

    zen = MagicMock(spec=ZenSmu)
    zen.available.return_value = True
    zen.telemetry.return_value = None
    zen.pbo_get.return_value = PboInfo(fmax_mhz=4150.0)
    zen.persist_status.return_value = None
    zen.profile_list.return_value = []
    clock = MagicMock()
    clock.read.return_value = _clock_state(live)
    igpu_boot = MagicMock()
    igpu_boot.status.return_value = boot or BootStatus(False, None, 5)
    with patch("corecycler.gui.zensmu_tab.threading.Thread"):
        tab = ZenSmuTab(zen, capabilities=frozenset({"fmax_boost_limit"}), igpu_clock=clock, igpu_boot=igpu_boot)
    return tab


class TestStartupCapText:
    def test_off(self):
        text, conflict = enforced_text(BootStatus(False, None, 5))
        assert text.startswith("Off") and not conflict

    def test_enforced_with_a_timer_names_the_interval(self):
        text, conflict = enforced_text(BootStatus(True, 2600, 5), 2600)
        assert "every 5 min" in text and "2600 MHz" in text and not conflict

    def test_a_different_live_cap_is_flagged_as_set_back(self):
        text, conflict = enforced_text(BootStatus(True, 2600, 5), 2650)
        assert conflict and "2650 MHz will be set back within 5 min" in text

    def test_hint_beside_other_igpu_boxes(self):
        assert enforced_hint(BootStatus(True, 2600, 5), 2650) == "startup cap 2600 MHz re-applied every 5 min"
        assert enforced_hint(BootStatus(True, 2600, 5), 2600) is None
        assert enforced_hint(BootStatus(True, 2600, 5), 0) is None  # "Leave"
        assert enforced_hint(BootStatus(False, None, 5), 2650) is None


class TestZenSmuTab:
    def test_live_group_is_gone_and_the_editor_says_so(self, qapp):
        tab = zensmu_tab()
        assert "advanced" not in tab._groups
        assert tab._workload_panel._editor_box.title() == "Saved in profile (applies when the profile is applied)"
        assert "Try now" in tab._workload_panel._editor_box.toolTip()

    def test_startup_cap_follows_the_boot_profile(self, qapp):
        tab = zensmu_tab(BootStatus(True, 2600, 5), live=2650)
        tab._show_igpu_boot(BootStatus(True, 2600, 5))
        tab._show_igpu_clock(_clock_state(2650))
        assert not hasattr(tab, "_igpu_boot_chk")  # no separate startup-cap setting any more
        # The summary at the top says where the 2600 MHz every 5 min comes from.
        assert "iGPU max 2600 MHz (re-checked every 5 min, set before boot profiles)" in tab._boot_summary.text()
        assert tab._summary_stop_btn.isEnabled()

    def test_live_fmax_shows_the_linux_limit_in_force(self, qapp):
        tab = zensmu_tab()
        tab._on_slow({"pbo": PboInfo(fmax_mhz=4150.0), "fmax_limit": 3550})
        assert tab._workload_panel._now["fmax"].text() == "now 3550 MHz"

    def test_live_igpu_clock_shows_in_the_editor(self, qapp):
        tab = zensmu_tab()
        tab._show_igpu_clock(_clock_state(2650))
        assert tab._workload_panel._now["igpu"].text() == "now 2650 MHz"


class TestOtherIgpuBoxes:
    def test_profile_editor_igpu_cap_turns_red_against_the_startup_cap(self, qapp):
        from corecycler.gui.profiles_panel import ProfilesPanel

        zen, ig = MagicMock(), MagicMock()
        ig.read.return_value = None
        panel = ProfilesPanel(zen, ig, snapshot_rows=lambda: [], is_tuning=lambda: False, async_io=False)
        limit_hint.set_igpu_boot(BootStatus(True, 2600, 5))
        panel._igpu_auto.setChecked(False)
        panel._igpu_mhz.setValue(2650)
        row = panel._igpu_mhz.parentWidget().parentWidget()
        assert isinstance(row, limit_hint.IgpuCapHintRow)
        assert row.hint.text() == "startup cap 2600 MHz re-applied every 5 min" and not row.hint.isHidden()
        panel._igpu_auto.setChecked(True)
        assert row.hint.isHidden()
