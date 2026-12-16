"""One ZenWatt profile: TOML plus sidecar, apply, boot, and file actions."""

from __future__ import annotations

import io
import json
import tomllib
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from corecycler.engine import freq_cap
from corecycler.power import boot_profile, fmax_floor, zenwatt_profile
from corecycler.power.boot_profile import BootProfile, BootProfileStatus, summary_text
from corecycler.power.igpu_boot import BootStatus
from corecycler.power.zensmu import PboInfo, ZenSmu, merge_live
from corecycler.power.zenwatt_profile import Extras
from corecycler.systemd_files import MARKER

FIX = Path(__file__).parent / "fixtures"
RUN = "corecycler.power.zensmu.subprocess.run"
EXE = "/usr/bin/zensmu"
SPEC = SimpleNamespace(python="/opt/venv/bin/python", pythonpath="/opt/src", owner="alice")


class Runner:
    def __init__(self, rc=0):
        self.calls = []
        self.rc = rc

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return SimpleNamespace(returncode=self.rc, stdout="", stderr="boom" if self.rc else "")


def _profile(d: Path, name: str = "p", extras: Extras | None = None) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    toml = d / f"{name}.toml"
    toml.write_text((FIX / "zensmu_profile.toml").read_text())
    if extras is not None:
        zenwatt_profile.sidecar_path(toml).write_text(zenwatt_profile.sidecar_text(extras))
    return toml


# --- sidecar ---------------------------------------------------------------------


def test_sidecar_round_trip(tmp_path):
    toml = _profile(tmp_path, "p", Extras(3550, 2600))
    assert zenwatt_profile.sidecar_path(toml).name == "p.zenwatt.json"
    assert zenwatt_profile.load_sidecar(toml) == (Extras(3550, 2600), None)
    assert zenwatt_profile.parse_sidecar(zenwatt_profile.sidecar_text(Extras())) == Extras()


def test_no_sidecar_and_bad_sidecar(tmp_path):
    toml = _profile(tmp_path)
    assert zenwatt_profile.load_sidecar(toml) == (None, None)
    zenwatt_profile.sidecar_path(toml).write_text(json.dumps({"schema": 1, "cpu_clock_limit_mhz": 5}))
    extras, err = zenwatt_profile.load_sidecar(toml)
    assert extras is None and "cpu_clock_limit_mhz" in err


def _fake_save(argv, **kw):
    Path(argv[argv.index("save") + 1]).write_text((FIX / "zensmu_profile.toml").read_text())
    return MagicMock(returncode=0, stdout="", stderr="")


def test_save_writes_toml_with_fast_and_all_core_and_sidecar(tmp_path):
    side = zenwatt_profile.sidecar_text(Extras(3550, 2600))
    with patch(RUN, side_effect=_fake_save):
        ok, _, path = ZenSmu(binary=EXE).save_profile(
            tmp_path, "full", {c: -20 for c in range(16)}, fast_w=152.0, cores=16, sidecar=side
        )
    assert ok and path.name == "full.toml"
    data = tomllib.loads(path.read_text())
    assert data["apu"]["fast_w"] == data["pbo"]["ppt_w"] == 154  # zensmu: they must agree on an APU
    assert data["curve_optimizer"]["all"] == -20 and "per_core" not in data["curve_optimizer"]
    assert zenwatt_profile.load_sidecar(path) == (Extras(3550, 2600), None)


def test_save_never_overwrites_either_file(tmp_path):
    (tmp_path / "p.toml").write_text("keep toml")
    (tmp_path / "p (2).zenwatt.json").write_text("keep stray sidecar")
    side = zenwatt_profile.sidecar_text(Extras(3550, None))
    with patch(RUN, side_effect=_fake_save):
        ok, _, path = ZenSmu(binary=EXE).save_profile(tmp_path, "p", sidecar=side)
    assert ok and path.name == "p (3).toml"
    assert (tmp_path / "p (3).zenwatt.json").exists()
    assert (tmp_path / "p.toml").read_text() == "keep toml"
    assert (tmp_path / "p (2).zenwatt.json").read_text() == "keep stray sidecar"


def test_merge_live_uses_telemetry_fast_without_ppt():
    data = {"apu": {"stapm_w": 60}}
    merge_live(data, None, 151.6)
    assert data["apu"]["fast_w"] == 152


def test_merge_live_keeps_per_core_when_values_differ_and_never_replaces_fast():
    data = {"apu": {"fast_w": 90}}
    merge_live(data, {0: -10, 1: -20}, 152.0, cores=2)
    assert data["curve_optimizer"]["per_core"] == {"0": -10, "1": -20}
    assert data["apu"]["fast_w"] == 90


# --- apply now ---------------------------------------------------------------------


def _zen(fmax=4150.0):
    zen = MagicMock()
    zen.dry_run = False
    zen.pbo_get.return_value = PboInfo(fmax_mhz=fmax)
    return zen


def _capper():
    c = MagicMock()
    c.set_ceiling.return_value = None
    c.clear_ceiling.return_value = True
    c.ceiling_khz.return_value = None
    return c


def test_profile_without_sidecar_applies_as_before(tmp_path):
    toml = _profile(tmp_path)
    order = []
    igpu = MagicMock()
    with patch.object(fmax_floor, "sync", side_effect=lambda *a: order.append("sync") or True) as sync:
        res = zenwatt_profile.apply_now(toml, lambda: order.append("toml") or True, _zen(), _capper(), igpu)
    assert res.ok and order == ["toml", "sync"] and sync.called
    igpu.set_max.assert_not_called()
    igpu.reset.assert_not_called()


def test_apply_runs_every_part_in_order(tmp_path):
    toml = _profile(tmp_path, extras=Extras(3550, 2600))
    order = []
    capper = _capper()
    capper.set_ceiling.side_effect = lambda khz: order.append(("clock", khz))
    igpu = MagicMock()
    igpu.set_max.side_effect = lambda mhz: order.append(("igpu", mhz)) or (True, "ok")
    res = zenwatt_profile.apply_now(toml, lambda: order.append("toml") or True, _zen(), capper, igpu)
    assert res.ok, res.message()
    assert order == ["toml", ("clock", 3550_000), ("igpu", 2600)]
    assert res.applied == ["ZenSMU profile", "CPU clock limit 3550 MHz", "iGPU clock 2600 MHz"]


def test_apply_reports_a_partial_failure_and_stops(tmp_path):
    toml = _profile(tmp_path, extras=Extras(3550, 2600))
    capper = _capper()
    capper.set_ceiling.return_value = "cpu0 scaling_max_freq is not writable"
    igpu = MagicMock()
    res = zenwatt_profile.apply_now(toml, lambda: True, _zen(), capper, igpu)
    assert not res.ok
    assert res.applied == ["ZenSMU profile"]
    assert res.failed[0] == "CPU clock limit 3550 MHz" and "not writable" in res.failed[1]
    assert res.skipped == ["iGPU clock 2600 MHz"]
    igpu.set_max.assert_not_called()
    assert "Done: ZenSMU profile" in res.message() and "Not done: iGPU clock 2600 MHz" in res.message()


def test_apply_cancelled_toml_writes_nothing_else(tmp_path):
    toml = _profile(tmp_path, extras=Extras(3550, 2600))
    capper, igpu = _capper(), MagicMock()
    res = zenwatt_profile.apply_now(toml, lambda: False, _zen(), capper, igpu)
    assert res.failed[0] == "ZenSMU profile" and not res.applied
    capper.set_ceiling.assert_not_called()
    igpu.set_max.assert_not_called()


def test_apply_without_limit_lifts_it_and_resets_igpu(tmp_path):
    toml = _profile(tmp_path, extras=Extras(None, None))
    capper, igpu = _capper(), MagicMock()
    igpu.reset.return_value = (True, "auto")
    res = zenwatt_profile.apply_now(toml, lambda: True, _zen(), capper, igpu)
    assert res.ok
    capper.clear_ceiling.assert_called_once()
    igpu.reset.assert_called_once()


# --- use at boot ---------------------------------------------------------------------


def test_boot_apply_writes_expected_config(tmp_path):
    toml = _profile(tmp_path / "profiles", "daily", Extras(3550, 2600))
    run = Runner()
    bp = BootProfile(tmp_path / "root", run)
    igpu_boot = MagicMock()
    igpu_boot.enable.return_value = (True, "ok")
    persist = MagicMock(return_value=(True, "Done"))
    res = zenwatt_profile.set_boot(toml, persist, igpu_boot, bp, SPEC, keep_minutes=0)
    assert res.ok, res.message()
    persist.assert_called_once()
    igpu_boot.enable.assert_called_once_with(2600, 0)
    conf = (tmp_path / "root/etc/corecycler/boot-profile.conf").read_text()
    assert conf == f"{MARKER}\nPROFILE=daily\nSOURCE={toml}\nCPU_CLOCK_MAX_MHZ=3550\nIGPU_MAX_MHZ=2600\n"
    unit = (tmp_path / "root/etc/systemd/system/corecycler-cpu-clock.service").read_text()
    assert unit.startswith(MARKER)
    assert 'ExecStart="/opt/venv/bin/python" -m corecycler.power.boot_profile apply' in unit
    assert "User=alice\nSupplementaryGroups=zenwatt" in unit and "Before=corecycler-tuner.service" in unit
    resume = (tmp_path / "root/etc/systemd/system/corecycler-cpu-clock-resume.service").read_text()
    assert "boot_profile resume" in resume and "WantedBy=suspend.target" in resume
    assert ["systemctl", "enable", "corecycler-cpu-clock.service", "corecycler-cpu-clock-resume.service"] in run.calls
    assert bp.status() == BootProfileStatus("daily", str(toml), 3550, 2600)


def test_boot_profile_without_sidecar_turns_the_old_startup_cap_off(tmp_path):
    toml = _profile(tmp_path / "profiles", "plain")
    bp = BootProfile(tmp_path / "root", Runner())
    igpu_boot = MagicMock()
    igpu_boot.status.return_value = BootStatus(True, 2600, 5)
    igpu_boot.disable.return_value = (True, "off")
    res = zenwatt_profile.set_boot(toml, lambda: (True, ""), igpu_boot, bp, SPEC)
    assert res.ok
    igpu_boot.disable.assert_called_once()
    assert not (tmp_path / "root/etc/systemd/system/corecycler-cpu-clock.service").exists()
    assert bp.status().name == "plain" and bp.status().cpu_mhz is None


def test_boot_stops_at_a_failed_persist(tmp_path):
    toml = _profile(tmp_path / "profiles", "daily", Extras(3550, 2600))
    bp = BootProfile(tmp_path / "root", Runner())
    igpu_boot = MagicMock()
    res = zenwatt_profile.set_boot(toml, lambda: (False, "root required"), igpu_boot, bp, SPEC)
    assert res.failed == ("ZenSMU boot profile", "root required")
    igpu_boot.enable.assert_not_called()
    assert not (tmp_path / "root/etc/corecycler/boot-profile.conf").exists()


def test_boot_profile_refuses_a_foreign_file(tmp_path):
    conf = tmp_path / "etc/corecycler/boot-profile.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("PROFILE=someone else's\n")
    ok, msg = BootProfile(tmp_path, Runner()).enable("x", "/p.toml", 3550, None, **vars(SPEC))
    assert not ok and "not overwriting" in msg
    assert conf.read_text() == "PROFILE=someone else's\n"


def test_boot_run_holds_the_limit_through_freq_capper():
    capper = _capper()
    boot = BootProfileStatus("daily", "/p.toml", 3550, None)
    with patch.object(freq_cap, "recorded_earlier_boot", return_value=False):
        assert boot_profile.run(["apply"], capper, boot) == 0
    capper.set_ceiling.assert_called_once_with(3550_000)
    capper.set_ceiling.return_value = "not writable"
    assert boot_profile.run(["resume"], capper, boot) == 1
    assert boot_profile.run(["apply"], capper, BootProfileStatus()) == 0
    assert boot_profile.run(["bogus"], capper, boot) == 2


def test_the_boot_limit_counts_as_valid_for_the_restore_guard(tmp_path):
    BootProfile(None, Runner()).enable("daily", "/p.toml", 3550, None, **vars(SPEC))
    assert boot_profile.holds(3550_000)
    assert fmax_floor.ceiling_still_valid(3550_000)
    assert not boot_profile.holds(3600_000)


def test_summary_shows_where_the_startup_cap_comes_from():
    legacy = summary_text(BootProfileStatus(), BootStatus(True, 2600, 5), True)
    assert "no ZenWatt profile" in legacy and "iGPU max 2600 MHz (re-checked every 5 min, set before boot" in legacy
    line = summary_text(BootProfileStatus("daily", "/p", 3550, 2600), BootStatus(True, 2600, 0), False)
    assert line == (
        "At boot: profile daily · ZenSMU limits off · iGPU max 2600 MHz (no re-check) · CPU clock limit 3550 MHz"
    )


# --- file actions ----------------------------------------------------------------------


def test_rename_moves_both_files_and_never_overwrites(tmp_path):
    toml = _profile(tmp_path, "a", Extras(3550, None))
    other = _profile(tmp_path, "b")
    ok, msg, _ = zenwatt_profile.rename(toml, "b")
    assert not ok and "already exists" in msg
    assert other.read_text() == toml.read_text() and zenwatt_profile.sidecar_path(toml).exists()
    (tmp_path / "c.zenwatt.json").write_text("stray")
    assert not zenwatt_profile.rename(toml, "c")[0]
    assert (tmp_path / "c.zenwatt.json").read_text() == "stray"
    ok, _, new = zenwatt_profile.rename(toml, "d")
    assert ok and new == tmp_path / "d.toml"
    assert not toml.exists() and not zenwatt_profile.sidecar_path(toml).exists()
    assert zenwatt_profile.load_sidecar(new) == (Extras(3550, None), None)


def test_rename_and_delete_refuse_the_boot_profile(tmp_path):
    toml = _profile(tmp_path, "a")
    assert "used at boot" in zenwatt_profile.rename(toml, "z", boot_source=str(toml))[1]
    run = MagicMock()
    ok, msg = zenwatt_profile.trash(toml, boot_source=toml, run=run)
    assert not ok and "used at boot" in msg
    run.assert_not_called()
    assert toml.exists()


def test_duplicate_gets_a_unique_name_for_both_files(tmp_path):
    toml = _profile(tmp_path, "a", Extras(None, 2600))
    ok, _, dup = zenwatt_profile.duplicate(toml)
    assert ok and dup.name == "a (2).toml"
    assert zenwatt_profile.load_sidecar(dup) == (Extras(None, 2600), None)
    assert zenwatt_profile.duplicate(toml)[2].name == "a (3).toml"


def test_delete_moves_both_files_to_the_trash(tmp_path, monkeypatch):
    toml = _profile(tmp_path, "a", Extras(3550, None))
    monkeypatch.setattr(zenwatt_profile.shutil, "which", lambda n: "/usr/bin/gio" if n == "gio" else None)
    run = MagicMock(return_value=SimpleNamespace(returncode=0, stderr=""))
    ok, _ = zenwatt_profile.trash(toml, run=run)
    assert ok
    assert run.call_args.args[0] == ["/usr/bin/gio", "trash", "--", str(toml), str(tmp_path / "a.zenwatt.json")]


def test_delete_without_gio_deletes_nothing(tmp_path, monkeypatch):
    toml = _profile(tmp_path, "a")
    monkeypatch.setattr(zenwatt_profile.shutil, "which", lambda n: None)
    assert not zenwatt_profile.trash(toml, run=MagicMock())[0]
    assert toml.exists()


# --- export and import --------------------------------------------------------------------


def _checker(ok=True, msg="Profile is valid"):
    zen = MagicMock()
    zen.profile_check.return_value = (ok, msg)
    return zen


def test_export_import_round_trip(tmp_path):
    toml = _profile(tmp_path / "src", "daily", Extras(3550, 2600))
    bundle = tmp_path / "out" / zenwatt_profile.bundle_name(toml)
    bundle.parent.mkdir()
    assert zenwatt_profile.export_bundle(toml, bundle)[0]
    dest_dir = tmp_path / "dest"
    ok, msg, new = zenwatt_profile.import_profile(bundle, dest_dir, _checker())
    assert ok, msg
    assert new == dest_dir / "daily.toml" and "not applied" in msg
    assert new.read_text() == toml.read_text()
    assert zenwatt_profile.load_sidecar(new) == (Extras(3550, 2600), None)


def test_export_overwrite_only_when_asked(tmp_path):
    toml = _profile(tmp_path, "daily")
    dest = tmp_path / "x.zenwatt-profile.zip"
    dest.write_text("old")
    ok, msg = zenwatt_profile.export_bundle(toml, dest)
    assert not ok and "not overwriting" in msg and dest.read_text() == "old"
    assert zenwatt_profile.export_bundle(toml, dest, overwrite=True)[0]
    assert zipfile.is_zipfile(dest)
    stray = tmp_path / ".y.zenwatt-profile.zip.tmp"
    stray.write_text("not ours")
    assert not zenwatt_profile.export_bundle(toml, tmp_path / "y.zenwatt-profile.zip")[0]
    assert stray.read_text() == "not ours"


def test_plain_toml_import_and_never_overwrites(tmp_path):
    src = _profile(tmp_path / "src", "daily")
    dest_dir = tmp_path / "dest"
    _profile(dest_dir, "daily")
    ok, _, new = zenwatt_profile.import_profile(src, dest_dir, _checker())
    assert ok and new.name == "daily (2).toml"
    assert not zenwatt_profile.sidecar_path(new).exists()


def test_invalid_or_wrong_codename_is_rejected(tmp_path):
    src = _profile(tmp_path / "src", "daily")
    zen = _checker(False, "profile target mismatch: profile targets Phoenix")
    ok, msg, _ = zenwatt_profile.import_profile(src, tmp_path / "dest", zen)
    assert not ok and "target mismatch" in msg and not (tmp_path / "dest").exists()
    bad = tmp_path / "src" / "notarget.toml"
    bad.write_text("schema = 1\n[pbo]\nppt_w = 10\n")
    assert "target" in zenwatt_profile.import_profile(bad, tmp_path / "dest", _checker())[1]
    garbage = tmp_path / "src" / "garbage.toml"
    garbage.write_text("this is = = not toml")
    assert not zenwatt_profile.import_profile(garbage, tmp_path / "dest", _checker())[0]


def _zip(path: Path, members: dict[str, bytes]) -> Path:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    path.write_bytes(buf.getvalue())
    return path


def test_zip_traversal_is_rejected(tmp_path):
    good = (FIX / "zensmu_profile.toml").read_bytes()
    for evil in ("../evil.toml", "/etc/evil.toml", "a/../../evil"):
        bundle = _zip(tmp_path / "evil.zenwatt-profile.zip", {"profile.toml": good, evil: b"x"})
        ok, msg, _ = zenwatt_profile.import_profile(bundle, tmp_path / "dest", _checker())
        assert not ok and "unsafe path" in msg
    assert not (tmp_path / "evil.toml").exists() and not (tmp_path / "dest").exists()


def test_unexpected_members_are_ignored(tmp_path):
    good = (FIX / "zensmu_profile.toml").read_bytes()
    bundle = _zip(tmp_path / "b.zenwatt-profile.zip", {"profile.toml": good, "notes/readme.txt": b"hi"})
    ok, _, new = zenwatt_profile.import_profile(bundle, tmp_path / "dest", _checker())
    assert ok and sorted(p.name for p in new.parent.iterdir()) == ["b.toml"]


def test_oversize_input_is_rejected(tmp_path):
    big = tmp_path / "big.toml"
    big.write_bytes(b"#" * (zenwatt_profile.MAX_IMPORT_BYTES + 1))
    assert "larger than" in zenwatt_profile.import_profile(big, tmp_path / "dest", _checker())[1]
    member = _zip(tmp_path / "m.zip", {"profile.toml": b"#" * (zenwatt_profile.MAX_MEMBER_BYTES + 1)})
    assert "too large" in zenwatt_profile.import_profile(member, tmp_path / "dest", _checker())[1]
    plain = tmp_path / "mid.toml"
    plain.write_bytes(b"#" * (zenwatt_profile.MAX_MEMBER_BYTES + 1))
    assert "larger than" in zenwatt_profile.import_profile(plain, tmp_path / "dest", _checker())[1]


# --- freq cap -----------------------------------------------------------------------------


def test_recorded_earlier_boot(tmp_path, monkeypatch):
    capper = freq_cap.FreqCapper(tmp_path / "sys", tmp_path / "caps.json")
    assert not freq_cap.recorded_earlier_boot(capper)
    (tmp_path / "caps.json").write_text(json.dumps({"scaling_max_freq": {"0": 5000000}, "boot_id": "old"}))
    monkeypatch.setattr(freq_cap, "_boot_id", lambda: "new")
    assert freq_cap.recorded_earlier_boot(capper)


@pytest.mark.parametrize("name", ["", "a/b", ".hidden", "x\ny"])
def test_bad_names_are_refused(tmp_path, name):
    toml = _profile(tmp_path, "a")
    assert not zenwatt_profile.rename(toml, name)[0]
    assert toml.exists()


# --- ZenSMU tab ----------------------------------------------------------------------------


@pytest.fixture
def tab(tmp_path, monkeypatch):
    qt = pytest.importorskip("PySide6.QtWidgets")
    qt.QApplication.instance() or qt.QApplication([])
    from corecycler.gui import zensmu_tab
    from corecycler.power.igpu_clock import IgpuClockState
    from corecycler.profiles import store

    monkeypatch.setattr(zensmu_tab, "user_home", lambda: tmp_path / "home")
    monkeypatch.setattr(store, "default_dir", lambda: tmp_path / "profiles")
    zen = MagicMock(spec=ZenSmu)
    zen.available.return_value = True
    zen.telemetry.return_value = None
    zen.pbo_get.return_value = PboInfo(fmax_mhz=4150.0)
    zen.persist_status.return_value = None
    zen.profile_list.return_value = []
    zen.profile_check.return_value = (True, "Profile is valid")
    zen.run_write.return_value = (True, "planned")
    clock = MagicMock()
    clock.read.return_value = IgpuClockState("manual", 600, 2600, 600, 2900, 800)
    clock.set_max.return_value = (True, "ok")
    igpu_boot = MagicMock()
    igpu_boot.status.return_value = BootStatus(True, 2600, 5)
    igpu_boot.enable.return_value = (True, "ok")
    bp = BootProfile(tmp_path / "root", Runner())
    with patch("corecycler.gui.zensmu_tab.threading.Thread"):
        t = zensmu_tab.ZenSmuTab(
            zen, capabilities=frozenset({"fmax_boost_limit"}), igpu_clock=clock, igpu_boot=igpu_boot, boot_profile=bp
        )
    t._capper = _capper()
    t._show_igpu_boot(BootStatus(True, 2600, 5))
    return t


def _select(t, toml: Path) -> None:
    panel = t._workload_panel
    panel._async = False
    panel.reload()
    panel.select_path(toml)
    assert panel.selected_path() == toml


YES = "corecycler.gui.zensmu_tab.QMessageBox.question"
PANEL_YES = "corecycler.gui.profiles_panel.QMessageBox.question"


def test_tab_stop_reapplying_turns_the_check_off(tab):
    from PySide6.QtWidgets import QMessageBox

    assert "re-checked every 5 min" in tab._boot_summary.text()
    with patch(YES, return_value=QMessageBox.StandardButton.Yes):
        tab._stop_igpu_recheck()
    tab._igpu_boot.enable.assert_called_once_with(2600, 0)
    assert "no re-check" in tab._boot_summary.text()
    assert not tab._summary_stop_btn.isEnabled()


def test_tab_use_at_boot_sets_every_part(tab, tmp_path):
    from PySide6.QtWidgets import QMessageBox

    toml = _profile(tmp_path / "profiles", "daily", Extras(3550, 2600))
    _select(tab, toml)
    tab._igpu_check.setValue(10)
    with (
        patch(YES, return_value=QMessageBox.StandardButton.Yes),
        patch("corecycler.service_install.current_spec", return_value=SPEC),
    ):
        tab._use_at_boot()
    writes = [c.args[0] for c in tab._zen.run_write.call_args_list]
    assert ["persist", "save", "--from", str(toml), "--enable"] in writes
    tab._igpu_boot.enable.assert_called_once_with(2600, 10)
    assert tab._boot_profile.status() == BootProfileStatus("daily", str(toml), 3550, 2600)


def test_tab_apply_sets_the_clock_limit_and_igpu(tab, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(fmax_floor, "floor_mhz", lambda path=None: 4150)
    toml = _profile(tmp_path / "profiles", "daily", Extras(3550, 2500))
    _select(tab, toml)
    panel = tab._workload_panel
    with patch(PANEL_YES, return_value=QMessageBox.StandardButton.Yes):
        panel._apply()
    writes = [c.args[0] for c in tab._zen.run_write.call_args_list]
    assert ["pbo", "set", "--fmax", "4150"] in writes  # the firmware floor; the limit holds 3550
    assert ["apu", "set", "--stapm", "132", "--slow", "146"] in writes
    tab._capper.set_ceiling.assert_called_once_with(3550_000)
    tab._igpu_clock.set_max.assert_called_once_with(2500)
    assert panel._status.text().startswith("Applied")


def test_tab_delete_refuses_the_boot_profile(tab, tmp_path):
    toml = _profile(tmp_path / "profiles", "daily")
    _select(tab, toml)
    tab._boot_prof = BootProfileStatus("daily", str(toml), None, None)
    with patch.object(zenwatt_profile, "trash") as trash, patch(PANEL_YES) as ask:
        tab._workload_panel._delete()
    trash.assert_not_called()
    ask.assert_not_called()
    assert "used at boot" in tab._workload_panel._status.text() and toml.exists()


def test_tab_buttons_have_tooltips_and_no_text_under_them(tab):
    panel = tab._workload_panel
    for btn in (
        panel._apply_btn,
        tab._prof_boot_btn,
        tab._prof_noboot_btn,
        panel._rename_btn,
        panel._dup_btn,
        panel._delete_btn,
        panel._export_btn,
        panel._import_btn,
        panel._save_btn,
        panel._try_btn,
        tab._summary_change_btn,
        tab._summary_stop_btn,
    ):
        assert btn.toolTip() and len(btn.text()) <= 16
        assert btn.accessibleDescription() == btn.toolTip()


# --- running as root under sudo ----------------------------------------------------------


@pytest.fixture
def as_sudo_root(monkeypatch):
    import os

    chowned: list = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda p, uid, gid: chowned.append((Path(p).name, uid, gid)))
    monkeypatch.setenv("SUDO_USER", "alice")
    monkeypatch.setenv("SUDO_UID", "1000")
    monkeypatch.setenv("SUDO_GID", "1001")
    return chowned


def test_trash_runs_as_the_desktop_user_under_sudo(tmp_path, monkeypatch, as_sudo_root):
    toml = _profile(tmp_path, "a", Extras(3550, None))
    monkeypatch.setattr(zenwatt_profile.shutil, "which", lambda n: f"/usr/bin/{n}")
    run = MagicMock(return_value=SimpleNamespace(returncode=0, stderr=""))
    assert zenwatt_profile.trash(toml, run=run)[0]
    assert run.call_args.args[0] == [
        "/usr/bin/runuser",
        "-u",
        "alice",
        "--",
        "/usr/bin/gio",
        "trash",
        "--",
        str(toml),
        str(tmp_path / "a.zenwatt.json"),
    ]


def test_trash_as_plain_root_deletes_nothing(tmp_path, monkeypatch, as_sudo_root):
    toml = _profile(tmp_path, "a")
    monkeypatch.setattr(zenwatt_profile.shutil, "which", lambda n: f"/usr/bin/{n}")
    monkeypatch.delenv("SUDO_USER")
    run = MagicMock()
    ok, msg = zenwatt_profile.trash(toml, run=run)
    assert not ok and "nothing deleted" in msg
    run.assert_not_called()
    assert toml.exists()


def test_new_files_are_handed_to_the_user_and_existing_ones_are_not(tmp_path, as_sudo_root):
    toml = _profile(tmp_path / "profiles", "a", Extras(3550, None))
    zenwatt_profile.duplicate(toml)
    assert sorted(as_sudo_root) == [("a (2).toml", 1000, 1001), ("a (2).zenwatt.json", 1000, 1001)]
    as_sudo_root.clear()
    with patch(RUN, side_effect=_fake_save):
        ZenSmu(binary=EXE).save_profile(tmp_path / "profiles", "a", sidecar=zenwatt_profile.sidecar_text(Extras()))
    assert sorted(n for n, *_ in as_sudo_root) == ["a (3).toml", "a (3).zenwatt.json"]
    as_sudo_root.clear()
    ok, _, new = zenwatt_profile.import_profile(toml, tmp_path / "new" / "dir", _checker())
    assert ok
    assert [n for n, *_ in as_sudo_root] == ["new", "dir", "a.toml"]  # folders made here, then the file
    as_sudo_root.clear()
    zenwatt_profile.rename(new, "b")  # a hard link keeps the owner: nothing to change
    assert as_sudo_root == []


def test_export_under_the_home_folder_is_handed_to_the_user(tmp_path, monkeypatch, as_sudo_root):
    toml = _profile(tmp_path / "profiles", "a")
    monkeypatch.setattr(zenwatt_profile, "user_home", lambda: tmp_path)
    assert zenwatt_profile.export_bundle(toml, tmp_path / "a.zenwatt-profile.zip")[0]
    assert as_sudo_root == [(".a.zenwatt-profile.zip.tmp", 1000, 1001)]  # renamed to the export
    as_sudo_root.clear()
    monkeypatch.setattr(zenwatt_profile, "user_home", lambda: tmp_path / "elsewhere")
    assert zenwatt_profile.export_bundle(toml, tmp_path / "b.zenwatt-profile.zip")[0]
    assert as_sudo_root == []
