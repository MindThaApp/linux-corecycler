"""ZenSMU tab: the profile editor's "now" labels show the values in force; no box says "unchanged"."""

from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtWidgets import QApplication

from corecycler.power.zensmu import PboInfo, PowerReading, ZenSmu

QApplication.instance() or QApplication([])


def _tab(caps=frozenset({"apu_dptc", "pbo_limits", "pbo_scalar", "fmax_boost_limit"})):
    from corecycler.gui.zensmu_tab import ZenSmuTab

    zen = MagicMock(spec=ZenSmu)
    zen.available.return_value = True
    zen.telemetry.return_value = None
    zen.pbo_get.return_value = None
    zen.persist_status.return_value = None
    zen.profile_list.return_value = []
    clock = MagicMock()
    clock.read.return_value = None
    with patch("corecycler.gui.zensmu_tab.threading.Thread"):
        tab = ZenSmuTab(zen, capabilities=caps, igpu_clock=clock, igpu_boot=MagicMock())
    return tab


def _reading(stapm=132.0, slow=142.0, fast=155.0, apu_slow=154.0):
    return PowerReading(stapm_limit_w=stapm, slow_limit_w=slow, fast_limit_w=fast, apu_slow_limit_w=apu_slow)


def _visible_texts(tab):
    from PySide6.QtWidgets import QAbstractSpinBox, QComboBox

    tab.resize(1200, 3000)
    tab.show()
    for sec in tab._workload_panel._sections.values():
        sec.toggle.setChecked(True)
    QApplication.processEvents()
    texts = []
    for w in tab.findChildren(QAbstractSpinBox):
        if w.isVisible():
            texts.append(w.text())
    for w in tab.findChildren(QComboBox):
        if w.isVisible():
            texts.append(w.currentText())
    tab.hide()
    return texts


def test_no_visible_box_says_unchanged():
    tab = _tab()
    tab._on_sample(_reading())
    tab._on_slow({"pbo": PboInfo(ppt_w=155, tdc_a=176, edc_a=200, tctl_c=95, scalar=1, fmax_mhz=4800)})
    assert not [t for t in _visible_texts(tab) if "unchanged" in t.lower()]


def test_unsupported_shaper_is_hidden():
    tab = _tab()
    tab._apply_caps(frozenset({"apu_dptc"}), tab._zen.info())
    tab.show()
    QApplication.processEvents()
    assert not tab._groups["shaper"].isVisible()
    tab.hide()


# --- boxes ZenSMU cannot read back --------------------------------------------


@pytest.fixture
def remembered(tmp_path, monkeypatch):
    import corecycler.gui.zensmu_tab as zt

    f = tmp_path / "zensmu-set.json"
    monkeypatch.setattr(zt, "_remembered_path", lambda: f)
    monkeypatch.setattr(zt, "_boot_id", lambda: "boot-a")
    return f


def _apply(panel, prof, ok=True):
    from corecycler.profiles import workload as wl

    panel._after_apply(prof, wl.ApplyReport(ok, "Applied" if ok else "failed"))


def test_unreadable_values_show_not_readable(remembered):
    now = _now(_tab())
    for key in ("stapm_time", "slow_time", "tdc_soc", "edc_soc", "apu_skin", "dgpu_skin", "mode"):
        assert now[key] == "now not readable", key


def test_applied_values_are_remembered_for_this_boot(remembered):
    from corecycler.profiles import workload as wl

    tab = _tab()
    _apply(tab._workload_panel, wl.WorkloadProfile("p", stapm_time_s=300, mode="max-performance"))
    again = _now(_tab())
    assert again["stapm_time"] == "now 300 s (set this boot)"
    assert again["mode"] == "now max-performance (set this boot)"
    assert again["slow_time"] == "now not readable"


def test_a_failed_apply_remembers_nothing(remembered):
    from corecycler.profiles import workload as wl

    tab = _tab()
    _apply(tab._workload_panel, wl.WorkloadProfile("p", stapm_time_s=300), ok=False)
    assert _now(_tab())["stapm_time"] == "now not readable"


def test_values_from_another_boot_are_forgotten(remembered, monkeypatch):
    import corecycler.gui.zensmu_tab as zt
    from corecycler.profiles import workload as wl

    _apply(_tab()._workload_panel, wl.WorkloadProfile("p", stapm_time_s=300))
    monkeypatch.setattr(zt, "_boot_id", lambda: "boot-b")
    assert _now(_tab())["stapm_time"] == "now not readable"


def test_pbo_values_show_as_now_and_unreadable_ones_as_question_mark(remembered):
    tab = _tab()
    tab._on_slow({"pbo": PboInfo(ppt_w=155, tdc_a=176, edc_a=None, tctl_c=95, scalar=1, fmax_mhz=4450)})
    now = _now(tab)
    assert (now["ppt"], now["tdc"], now["tctl"], now["scalar"]) == ("now 155 W", "now 176 A", "now 95 C", "now 1x")
    assert now["edc"] == "now ?"


# --- "now" labels in the profile editor ------------------------------------------


def _now(tab):
    return {k: lab.text() for k, lab in tab._workload_panel._now.items()}


def test_now_labels_follow_the_live_limits():
    tab = _tab()
    assert _now(tab)["stapm"] == "now ?"
    tab._on_sample(_reading())
    assert _now(tab)["stapm"] == "now 132 W"
    tab._on_sample(_reading(stapm=125.0))
    now = _now(tab)
    assert (now["stapm"], now["slow"], now["fast"]) == ("now 125 W", "now 142 W", "now 155 W")


def test_now_labels_show_question_mark_when_unreadable():
    tab = _tab()
    tab._on_sample(_reading())
    tab._on_sample(None)
    assert {_now(tab)[k] for k in ("stapm", "slow", "fast")} == {"now ?"}
    tab._on_slow({"pbo": None, "fmax_limit": None, "igpu_clock": None, "os_power_mode": None})
    assert {_now(tab)[k] for k in ("fmax", "igpu", "os_mode")} == {"now ?"}


def test_now_labels_show_fmax_and_os_mode():
    tab = _tab()
    tab._on_slow({"pbo": PboInfo(fmax_mhz=4800)})
    assert _now(tab)["fmax"] == "now 4800 MHz"
    tab._on_slow({"pbo": PboInfo(fmax_mhz=3550), "fmax_limit": 3400, "os_power_mode": "performance"})
    assert _now(tab)["fmax"] == "now 3400 MHz"
    assert _now(tab)["os_mode"] == "now Performance"


def test_fmax_now_says_no_limit_when_unreadable_and_cpus_run_at_their_maximum():
    tab = _tab()
    tab._on_slow({"pbo": None, "fmax_limit": None, "cpu_at_max": True})
    assert _now(tab)["fmax"] == "now no limit"
    tab._on_slow({"pbo": None, "fmax_limit": None, "cpu_at_max": False})
    assert _now(tab)["fmax"] == "now ?"
    tab._on_slow({"pbo": None, "fmax_limit": 3400, "cpu_at_max": False})
    assert _now(tab)["fmax"] == "now 3400 MHz"


def test_cpus_at_hardware_max_is_read_from_cpufreq(tmp_path):
    from corecycler.power import fmax_floor

    assert fmax_floor.at_hardware_max(tmp_path) is None
    for n, cur in ((0, 5150000), (1, 5150000)):
        d = tmp_path / f"cpu{n}" / "cpufreq"
        d.mkdir(parents=True)
        (d / "scaling_max_freq").write_text(f"{cur}\n")
        (d / "cpuinfo_max_freq").write_text("5150000\n")
    assert fmax_floor.at_hardware_max(tmp_path) is True
    (tmp_path / "cpu1" / "cpufreq" / "scaling_max_freq").write_text("3400000\n")
    assert fmax_floor.at_hardware_max(tmp_path) is False
