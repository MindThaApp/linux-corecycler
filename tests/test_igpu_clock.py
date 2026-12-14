from pathlib import Path

import pytest

from corecycler.power.igpu_clock import IgpuClock

OD = "OD_SCLK:\n0:        600Mhz\n1:       2900Mhz\nOD_RANGE:\nSCLK:     600Mhz       2900Mhz\n"
DPM = "0: 600Mhz\n1: 1200Mhz *\n2: 2900Mhz\n"


def make(root: Path, name="card1", driver="amdgpu", od=True) -> Path:
    dev = root / name / "device"
    dev.mkdir(parents=True)
    drv = root / "drivers" / driver
    drv.mkdir(parents=True, exist_ok=True)
    (dev / "driver").symlink_to(drv)
    (dev / "power_dpm_force_performance_level").write_text("auto\n")
    (dev / "pp_dpm_sclk").write_text(DPM)
    if od:
        (dev / "pp_od_clk_voltage").write_text(OD)
    return dev


def test_find_skips_non_amdgpu(tmp_path):
    make(tmp_path, "card0", driver="i915")
    assert IgpuClock(tmp_path).find() is None
    dev = make(tmp_path, "card1")
    assert IgpuClock(tmp_path).find() == dev
    assert IgpuClock(tmp_path / "nothing").find() is None


def test_read(tmp_path):
    make(tmp_path)
    st = IgpuClock(tmp_path).read()
    assert (st.level, st.od_min, st.od_max, st.range_min, st.range_max, st.current_mhz) == (
        "auto",
        600,
        2900,
        600,
        2900,
        1200,
    )


def test_set_max_sequence(tmp_path, monkeypatch):
    make(tmp_path)
    c = IgpuClock(tmp_path)
    calls = []
    monkeypatch.setattr(c, "_write", lambda d, n, v: calls.append((n, v)))
    assert c.set_max(1800)[0]
    assert calls == [
        ("power_dpm_force_performance_level", "manual"),
        ("pp_od_clk_voltage", "s 1 1800"),
        ("pp_od_clk_voltage", "c"),
    ]


@pytest.mark.parametrize("bad", [599, 2901, 1800.5, "1800", None, True])
def test_set_max_validation(tmp_path, monkeypatch, bad):
    make(tmp_path)
    c = IgpuClock(tmp_path)
    calls = []
    monkeypatch.setattr(c, "_write", lambda d, n, v: calls.append(v))
    ok, _ = c.set_max(bad)
    assert not ok and not calls


def test_below_od_min(tmp_path):
    dev = make(tmp_path)
    (dev / "pp_od_clk_voltage").write_text(OD.replace("0:        600Mhz", "0:        800Mhz"))
    assert not IgpuClock(tmp_path).set_max(700)[0]


def test_error_mid_sequence_resets(tmp_path, monkeypatch):
    make(tmp_path)
    c = IgpuClock(tmp_path)
    calls = []

    def w(d, n, v):
        calls.append(v)
        if v == "s 1 1800":
            raise PermissionError("denied")

    monkeypatch.setattr(c, "_write", w)
    ok, msg = c.set_max(1800)
    assert not ok and "denied" in msg
    assert calls[-3:] == ["r", "c", "auto"]


def test_reset_sequence_and_real_writes(tmp_path):
    dev = make(tmp_path)
    c = IgpuClock(tmp_path)
    assert c.reset()[0]
    assert (dev / "power_dpm_force_performance_level").read_text().strip() == "auto"
    assert (dev / "pp_od_clk_voltage").read_text().strip() == "c"


def test_dry_run_writes_nothing(tmp_path):
    dev = make(tmp_path)
    c = IgpuClock(tmp_path, dry_run=True)
    assert c.set_max(1800)[0] and c.reset()[0]
    assert (dev / "pp_od_clk_voltage").read_text() == OD
    assert (dev / "power_dpm_force_performance_level").read_text() == "auto\n"
