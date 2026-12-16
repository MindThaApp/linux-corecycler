"""Every-setting ZenSMU support: parsers, argv builders, write door, tab (subprocess mocked)."""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from corecycler.power.zensmu import (
    ZenSmu,
    apu_set_args,
    co_set_args,
    dump_toml,
    parse_info,
    parse_pbo,
    pbo_set_args,
    shaper_set_args,
    unique_path,
)

FIX = Path(__file__).parent / "fixtures"
RUN = "corecycler.power.zensmu.subprocess.run"
EXE = "/usr/bin/zensmu"


def _zen(**kw):
    return ZenSmu(binary=EXE, **kw)


def _ok(stdout="", stderr=""):
    return MagicMock(returncode=0, stdout=stdout, stderr=stderr)


# --- parsing -----------------------------------------------------------------


def test_parse_info_fixture():
    info = parse_info((FIX / "zensmu_info.json").read_text())
    assert {"curve_optimizer_write", "igpu_co", "apu_dptc", "pbo_limits"} <= info.caps
    assert "curve_optimizer_read" not in info.caps
    assert "curve_shaper" not in info.caps
    assert info.physical_cores == 16
    assert (info.co_min, info.co_max, info.co_soft_min) == (-50, 50, -35)


def test_parse_info_garbage():
    assert parse_info("nope").caps == frozenset()


def test_parse_pbo_fixture():
    pbo = parse_pbo(json.loads((FIX / "zensmu_pbo_get.json").read_text()))
    assert pbo is not None
    assert (pbo.ppt_w, pbo.tdc_a, pbo.tctl_c, pbo.scalar, pbo.fmax_mhz) == (154.0, 160.0, 95.0, 1.0, 5150.0)
    assert pbo.edc_a is None
    assert pbo.fused and pbo.fused["ppt_w"] == 160
    assert pbo.core_scores and len(pbo.core_scores) == 16


def test_parse_pbo_error_payload():
    assert parse_pbo(json.loads((FIX / "zensmu_co_get_unsupported.json").read_text())) is None
    assert parse_pbo(None) is None


def test_persist_status_fixture_read():
    with patch(RUN, return_value=_ok((FIX / "zensmu_persist_status.json").read_text())) as run:
        st = _zen().persist_status()
    assert st and st["service_state"] == "disabled"
    assert run.call_args.args[0] == [EXE, "persist", "status", "--json"]


def test_capabilities_cached_and_empty_on_failure():
    z = _zen()
    with patch(RUN, return_value=_ok((FIX / "zensmu_info.json").read_text())) as run:
        assert "apu_dptc" in z.capabilities()
        z.capabilities()
    assert run.call_count == 1
    assert run.call_args.args[0] == [EXE, "info", "--json"]
    with patch(RUN, return_value=MagicMock(returncode=1, stdout="", stderr="x")):
        assert _zen().capabilities() == frozenset()


# --- argv builders -----------------------------------------------------------


def test_apu_only_changed_flags():
    assert apu_set_args({"stapm": 40, "edc_soc": 60.0, "mode": "power-saving"}) == [
        "apu", "set", "--stapm", "40", "--edc-soc", "60", "--mode", "power-saving",
    ]  # fmt: skip
    assert apu_set_args({"fast": None}) == ["apu", "set"]
    with pytest.raises(ValueError):
        apu_set_args({"mode": "turbo"})


def test_apu_all_flags():
    vals = dict(
        stapm=1, stapm_time=2, slow=3, slow_time=4, fast=5, apu_slow=6, tdc_soc=7, edc_soc=8, apu_skin=9, dgpu_skin=10
    )
    args = apu_set_args({**vals, "mode": "max-performance"})
    for flag in (
        "--stapm", "--stapm-time", "--slow", "--slow-time", "--fast", "--apu-slow",
        "--tdc-soc", "--edc-soc", "--apu-skin", "--dgpu-skin", "--mode",
    ):  # fmt: skip
        assert flag in args


def test_pbo_args():
    assert pbo_set_args({"ppt": 120, "scalar": 3.0, "tdc": None, "fmax": 5200}) == [
        "pbo", "set", "--ppt", "120", "--scalar", "3", "--fmax", "5200",
    ]  # fmt: skip


def test_co_args():
    assert co_set_args(all_core=-10) == ["co", "set", "--all", "-10"]
    assert co_set_args(per_core={3: -20, 0: -15}) == ["co", "set", "--core", "0=-15,3=-20"]
    assert co_set_args(igpu=0) == ["co", "set", "--igpu", "0"]
    assert co_set_args(all_core=-5, per_core={1: -2}, igpu=-3) == [
        "co", "set", "--all", "-5", "--core", "1=-2", "--igpu", "-3",
    ]  # fmt: skip


def test_shaper_args():
    assert shaper_set_args(all_margin=-10) == ["shaper", "set", "--all", "-10"]
    assert shaper_set_args(freq="high", temps={"med": -15, "low": -10}) == [
        "shaper", "set", "--freq", "high", "--temp", "low=-10,med=-15",
    ]  # fmt: skip
    with pytest.raises(ValueError):
        shaper_set_args(freq="ultra")


# --- the write door ------------------------------------------------------------


def test_run_write_adds_yes_quiet_no_shell():
    with patch(RUN, return_value=_ok("done")) as run:
        assert _zen().run_write(["rollback"]) == (True, "done")
    assert run.call_args.args[0] == [EXE, "rollback", "-y", "-q"]
    assert "shell" not in run.call_args.kwargs
    assert run.call_args.kwargs["timeout"] == 30


def test_run_write_preview_uses_zensmu_dry_run():
    with patch(RUN, return_value=_ok("plan")) as run:
        assert _zen().run_write(["co", "reset"], preview=True) == (True, "plan")
    argv = run.call_args.args[0]
    assert argv == [EXE, "co", "reset", "-y", "--dry-run"]
    assert "-q" not in argv


def test_run_write_allow_extreme_and_failure():
    with patch(RUN, return_value=MagicMock(returncode=2, stdout="", stderr="root required")) as run:
        assert _zen().run_write(["pbo", "reset"], allow_extreme=True) == (False, "root required")
    assert run.call_args.args[0][-1] == "--allow-extreme"


def test_app_dry_run_never_calls_subprocess():
    z = _zen(dry_run=True)
    with patch(RUN) as run:
        assert z.run_write(["rollback"])[0] is True
        assert z.run_write(["rollback"], preview=True)[0] is True
        assert z.save_profile(Path("/nonexistent/x"), "a")[0] is True
        run.assert_not_called()


@pytest.mark.parametrize(
    "args",
    [
        ["apu", "set", "--stapm", "40"],
        ["pbo", "set", "--ppt", "100"],
        ["pbo", "reset"],
        ["co", "set", "--all", "-5"],
        ["co", "reset"],
        ["shaper", "reset"],
        ["profile", "apply", "/x.toml"],
        ["persist", "save"],
        ["persist", "enable"],
        ["persist", "enforce-disable"],
        ["rollback"],
        ["reset", "--stock"],
    ],
)
def test_every_write_goes_through_door(args):
    with patch(RUN, return_value=_ok()) as run:
        assert _zen().run_write(args)[0]
    assert run.call_args.args[0][:-2] == [EXE, *args]
    assert run.call_args.args[0][-2:] == ["-y", "-q"]


# --- profiles ----------------------------------------------------------------


def test_profile_check_validate_and_diff():
    with patch(RUN, return_value=_ok((FIX / "zensmu_profile_validate.json").read_text())) as run:
        ok, _ = _zen().profile_check("validate", Path("/p.toml"), allow_extreme=True)
    assert ok
    assert run.call_args.args[0] == [EXE, "profile", "validate", "/p.toml", "--json", "--allow-extreme"]
    err = '{"ok":false,"kind":"extreme_value_blocked","error":"too big"}'
    with patch(RUN, return_value=MagicMock(returncode=1, stdout=err, stderr="")):
        assert _zen().profile_check("validate", Path("/p.toml")) == (False, "too big")
    with patch(RUN, return_value=_ok('{"identical": true, "diffs": []}')):
        assert _zen().profile_check("diff", Path("/p.toml"))[0] is True


def test_profile_list_parses(tmp_path):
    out = json.dumps({"dir": "x", "profiles": [{"name": "a.toml", "path": "/x/a.toml", "valid": True}]})
    with patch(RUN, return_value=_ok(out)) as run:
        rows = _zen().profile_list(tmp_path)
    assert rows[0]["name"] == "a.toml"
    assert run.call_args.args[0] == [EXE, "profile", "list", "--dir", str(tmp_path), "--json"]


def test_unique_path_never_overwrites(tmp_path):
    (tmp_path / "p.toml").write_text("x")
    assert unique_path(tmp_path, "p").name == "p (2).toml"
    (tmp_path / "p (2).toml").write_text("x")
    assert unique_path(tmp_path, "p").name == "p (3).toml"


def test_dump_toml_roundtrip():
    data = tomllib.loads((FIX / "zensmu_profile.toml").read_text())
    data["curve_optimizer"]["per_core"] = {"0": -15, "3": -20}
    assert tomllib.loads(dump_toml(data)) == data


def _fake_save(captured):
    def run(argv, **kw):
        captured.append(argv)
        Path(argv[argv.index("save") + 1]).write_text((FIX / "zensmu_profile.toml").read_text())
        return _ok()

    return run


def test_save_profile_merges_tuned_co_and_keeps_existing(tmp_path):
    (tmp_path / "tuned.toml").write_text("keep me")
    calls: list = []
    with patch(RUN, side_effect=_fake_save(calls)):
        ok, _, path = _zen().save_profile(tmp_path, "tuned", {2: -18, 0: -10})
    assert ok and path is not None and path.name == "tuned (2).toml"
    assert (tmp_path / "tuned.toml").read_text() == "keep me"
    data = tomllib.loads(path.read_text())
    assert data["curve_optimizer"]["per_core"] == {"0": -10, "2": -18}
    assert data["curve_optimizer"]["igpu"] == 0
    assert data["pbo"]["ppt_w"] == 154
    assert calls[0][:3] == [EXE, "profile", "save"] and calls[0][-2:] == ["-y", "-q"]


# --- tab ---------------------------------------------------------------------

qt = pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return qt.QApplication.instance() or qt.QApplication([])


def _tab(app, caps, zen=None, igpu_clock=None, igpu_boot=None):
    from corecycler.gui.zensmu_tab import ZenSmuTab
    from corecycler.power.zensmu import ZenInfo

    zen = zen or MagicMock(spec=ZenSmu)
    zen.available.return_value = True
    zen.telemetry.return_value = None
    zen.pbo_get.return_value = None
    zen.persist_status.return_value = None
    zen.profile_list.return_value = []
    with patch("corecycler.gui.zensmu_tab.threading.Thread"):
        tab = ZenSmuTab(zen, capabilities=caps, igpu_clock=igpu_clock, igpu_boot=igpu_boot)
    tab._set_co_bounds(ZenInfo(caps=caps, physical_cores=4, co_soft_min=-35))
    return tab, zen


def test_tab_without_zensmu_everything_disabled(app, monkeypatch):
    from corecycler.gui.zensmu_tab import ZenSmuTab

    monkeypatch.delenv("CORECYCLER_ZENSMU_BIN", raising=False)
    with patch("corecycler.power.zensmu.shutil.which", return_value=None):
        tab = ZenSmuTab()
    assert tab._missing.isVisibleTo(tab)
    assert not any(tab._groups[k].isEnabled() for k in ("co", "shaper", "persist", "undo"))


def test_tab_section_gating_on_this_cpu(app):
    caps = frozenset(
        {
            "curve_optimizer_write",
            "igpu_co",
            "pbo_limits",
            "pbo_scalar",
            "fmax_boost_limit",
            "fused_factory_limits",
            "apu_dptc",
        }
    )
    tab, _ = _tab(app, caps)
    g = tab._groups
    assert all(g[k].isEnabled() for k in ("co", "profiles", "persist", "undo"))
    assert all(w.isEnabled() for w in tab._workload_panel._rows_w.values())
    assert not g["shaper"].isEnabled()
    assert "not supported" in g["shaper"].title()
    assert "unknown (read-back unsupported)" in tab._co_note.text()
    assert "Read-only" in tab._groups["co"].toolTip()


def test_tab_partial_caps(app):
    tab, _ = _tab(app, frozenset({"pbo_limits", "curve_shaper", "curve_optimizer_read"}))
    rows = tab._workload_panel._rows_w
    assert not rows["stapm"].isEnabled() and not rows["stapm_time"].isEnabled()
    assert not tab._groups["co"].isEnabled()
    assert tab._groups["shaper"].isEnabled()
    assert rows["ppt"].isEnabled() and not rows["scalar"].isEnabled() and not rows["fmax"].isEnabled()
    assert tab._co_note.isHidden()


def _yes(answer=qt.QMessageBox.StandardButton.Yes):
    return patch("corecycler.gui.profiles_panel.QMessageBox.question", return_value=answer)


def _only(tab, **values):
    """Leave every editor field Not set except ``values`` (spin key -> number)."""
    panel = tab._workload_panel
    panel._async = False
    for key, sp in panel._spins.items():
        sp.set_opt(values.get(key))
    panel._flat.setChecked(False)
    panel._igpu_auto.setChecked(False)
    panel._igpu_mhz.set_opt(None)
    for combo in (panel._cpu, panel._gpu, panel._mode, panel._cores, panel._os_mode):
        combo.setCurrentIndex(0)
    return panel


def test_try_now_sends_only_what_is_set_after_confirm_then_preview(app):
    tab, zen = _tab(app, frozenset({"apu_dptc"}))
    zen.run_write.return_value = (True, "plan")
    panel = _only(tab, slow=80)
    with _yes() as q:
        panel._try_now()
    assert q.called and "Set power limits -/80/- W" in q.call_args.args[2]
    first, second = zen.run_write.call_args_list
    assert first.args[0] == ["apu", "set", "--slow", "80"] and first.kwargs["preview"] is True
    assert second.args[0] == ["apu", "set", "--slow", "80"] and "preview" not in second.kwargs


def test_try_now_declined_never_writes(app):
    tab, zen = _tab(app, frozenset({"apu_dptc"}))
    zen.run_write.return_value = (True, "plan")
    panel = _only(tab, fast=90)
    with _yes(qt.QMessageBox.StandardButton.No):
        panel._try_now()
    zen.run_write.assert_not_called()


def test_try_now_with_nothing_set_runs_nothing(app):
    tab, zen = _tab(app, frozenset({"apu_dptc", "pbo_limits"}))
    panel = _only(tab)
    with _yes() as q:
        panel._try_now()
    q.assert_not_called()
    zen.run_write.assert_not_called()
    assert "nothing to apply" in panel._status.text()


def test_zensmu_co_group_has_no_per_core_write_action(app):
    tab, zen = _tab(app, frozenset({"curve_optimizer_write", "igpu_co"}))
    for name in ("_apply_co", "_reset_co", "_apply_igpu", "_co_cores", "_co_all", "_co_btn", "_co_reset_btn"):
        assert not hasattr(tab, name), name
    assert "Read-only" in tab._groups["co"].toolTip()
    zen.run_write.assert_not_called()


def test_a_clamp_report_is_remembered(tmp_path, monkeypatch):
    from corecycler.power import board_limits as bl

    f = tmp_path / "board-limits.json"
    monkeypatch.setattr(bl, "default_path", lambda: f)
    clamp = "error: motherboard/BIOS firmware clamped apu.stapm_w (req 140W cap 132)"
    with patch(RUN, return_value=MagicMock(returncode=1, stdout="", stderr=clamp)):
        _zen().run_write(["apu", "set", "--stapm", "140"])
    assert bl.load(f) == {"stapm": 132}


def test_a_preview_records_nothing(tmp_path, monkeypatch):
    from corecycler.power import board_limits as bl

    f = tmp_path / "board-limits.json"
    monkeypatch.setattr(bl, "default_path", lambda: f)
    with patch(RUN, return_value=_ok("clamped apu.stapm_w (req 140W cap 132)")):
        _zen().run_write(["apu", "set", "--stapm", "140"], preview=True)
    assert not f.exists()
