"""Offscreen panel: badges, editor, apply flow with mocked confirmations."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtWidgets import QMessageBox

from corecycler.gui.profiles_panel import ProfilesPanel
from corecycler.profiles import workload as wl

Q = "corecycler.gui.profiles_panel.QMessageBox.question"
YES = QMessageBox.StandardButton.Yes
NO = QMessageBox.StandardButton.No

ROW = {
    "id": 1,
    "session_id": 1,
    "created_at": "2026-03-01T10:00:00",
    "snapshot_json": json.dumps({"offsets": {"0": -20}, "fmax_mhz": 4000.0, "recipe": {}}),
}


def _igpu():
    ig = MagicMock()
    ig.read.return_value = MagicMock(range_max=2900, od_max=2900)
    ig.set_max.return_value = (True, "ok")
    ig.reset.return_value = (True, "ok")
    return ig


def _zen():
    z = MagicMock()
    z.pbo_get.return_value = MagicMock(fmax_mhz=4800.0)

    def run_write(args, **_kw):  # the read-back follows an Fmax write
        if "--fmax" in args:
            z.pbo_get.return_value = MagicMock(fmax_mhz=float(args[args.index("--fmax") + 1]))
        return True, "ok"

    z.run_write.side_effect = run_write
    z.telemetry.return_value = None
    return z


@pytest.fixture
def panel(tmp_path):
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    zen, ig = _zen(), _igpu()
    p = ProfilesPanel(zen, ig, base=tmp_path, snapshot_rows=lambda: [ROW], is_tuning=lambda: False, async_io=False)
    p._zen_mock, p._igpu_mock = zen, ig
    return p


def _select(p, name):
    for i in range(p._list.count()):
        if p._list.item(i).data(0x0100) == name:
            p._list.setCurrentRow(i)
            return
    raise AssertionError(name)


def test_builds_with_badges(panel):
    texts = [panel._list.item(i).text() for i in range(panel._list.count())]
    assert len(texts) == 6
    assert all(t.startswith("[Proven]") for t in texts)  # Stock results seeded
    assert panel._res_table.rowCount() == 3  # Stock CPU, tuned CPU, Stock GPU


def test_unproven_badge_and_tooltip(panel, tmp_path):
    rid = next(r.id for r in panel._results if not r.stock)
    p = wl.get_profile("Max", tmp_path)
    p.cpu_result = rid
    wl.update_profile("Max", p, tmp_path)
    panel.reload()
    _select(panel, "Max")
    item = panel._list.currentItem()
    assert item.text().startswith("[Unproven]") and "4000" in item.toolTip()


def test_apply_calls_through_after_yes(panel):
    _select(panel, "Quiet")
    with patch(Q, return_value=YES) as q:
        panel._apply()
    assert q.called and "Planned steps" in q.call_args.args[2]
    assert panel._zen_mock.run_write.called
    panel._igpu_mock.set_max.assert_called_with(1800)
    assert panel._status.text().startswith("Applied")


def test_apply_declined_writes_nothing(panel):
    _select(panel, "Quiet")
    with patch(Q, return_value=NO):
        panel._apply()
    panel._zen_mock.run_write.assert_not_called()
    assert not panel._busy


def test_unproven_apply_needs_warning_confirm(panel, tmp_path):
    rid = next(r.id for r in panel._results if not r.stock)
    p = wl.get_profile("Max", tmp_path)
    p.cpu_result = rid
    wl.update_profile("Max", p, tmp_path)
    panel.reload()
    _select(panel, "Max")
    with patch(Q, return_value=NO) as q:
        panel._apply()
    assert "UNPROVEN" in q.call_args.args[2]
    panel._zen_mock.run_write.assert_not_called()


def test_apply_refused_while_tuning(panel):
    panel._is_tuning = lambda: True
    _select(panel, "Quiet")
    with patch(Q) as q:
        panel._apply()
    q.assert_not_called()
    assert "tuning" in panel._status.text()


def test_delete_asks_first(panel, tmp_path):
    _select(panel, "Quiet")
    with patch(Q, return_value=NO):
        panel._delete()
    assert wl.get_profile("Quiet", tmp_path)
    with patch(Q, return_value=YES):
        panel._delete()
    assert wl.get_profile("Quiet", tmp_path) is None


def test_new_duplicate_save_and_unique(panel, tmp_path):
    _select(panel, "Quiet")
    panel._duplicate()
    assert wl.get_profile("Quiet (2)", tmp_path)
    panel._name.setText("Max")
    panel._save()
    assert "already exists" in panel._status.text()
    panel._name.setText("Renamed")
    panel._fmax.setValue(3000)
    panel._save()
    assert wl.get_profile("Renamed", tmp_path).fmax_mhz == 3000
    panel._new()
    assert wl.get_profile("New profile 1", tmp_path)


def test_rename_and_hide_result(panel, tmp_path):
    panel._res_table.selectRow(1)
    with patch("corecycler.gui.profiles_panel.QInputDialog.getText", return_value=("Best", True)):
        panel._rename_result()
    assert any(r.name == "Best" for r in panel._results)
    panel._toggle_hidden()
    assert panel._res_table.rowCount() == 2
    panel._show_hidden.setChecked(True)
    assert panel._res_table.rowCount() == 3


def test_autoswitch_enable_confirm_and_save(panel, tmp_path):
    with patch(Q, return_value=NO):
        panel._auto.setChecked(True)
        panel._toggle_auto(True)
    assert not panel._auto.isChecked()
    with patch(Q, return_value=YES):
        panel._auto.setChecked(True)
        panel._toggle_auto(True)
    assert wl.load_store(tmp_path)["autoswitch"]["enabled"] is True
    assert panel._timer.isActive()
    panel._add_rule_row("steam", "AI GPU")
    panel._save_rules()
    assert {"pattern": "steam", "profile": "AI GPU"} in wl.load_store(tmp_path)["autoswitch"]["rules"]
    panel._timer.stop()


def test_main_window_tuning_state_feeds_panel(monkeypatch):
    from types import SimpleNamespace

    from corecycler.gui.main_window import MainWindow

    fake = SimpleNamespace(_tuner_tab=SimpleNamespace(is_running=False), _igpu_tab=SimpleNamespace(is_running=False))
    monkeypatch.setattr("corecycler.service.service_running", lambda: False)
    assert MainWindow._tuning_active(fake) is False
    fake._igpu_tab.is_running = True
    assert MainWindow._tuning_active(fake) is True
    fake._igpu_tab.is_running = False
    fake._tuner_tab.is_running = True
    assert MainWindow._tuning_active(fake) is True
    fake._tuner_tab.is_running = False
    monkeypatch.setattr("corecycler.service.service_running", lambda: True)
    assert MainWindow._tuning_active(fake) is True


def test_showing_the_panel_reloads_it(panel):
    from corecycler.profiles import results as res

    res.add_user_cpu_result("Saved later", {0: -40}, 4450, "t", base=panel._base)
    panel.show()
    assert any(r.name == "Saved later" for r in panel._results)
    panel.hide()


# --- Try now / now labels ----------------------------------------------------------


def _profile_files(tmp_path):
    return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and "clock-caps" not in p.parts}


def test_try_now_applies_unsaved_values_without_saving(panel, tmp_path):
    _select(panel, "Quiet")
    panel._igpu_auto.setChecked(False)
    panel._igpu_mhz.setValue(1500)  # not saved
    before = _profile_files(tmp_path)
    with patch(Q, return_value=YES) as q:
        panel._try_now()
    assert q.called
    panel._igpu_mock.set_max.assert_called_with(1500)
    assert wl.get_profile("Quiet", tmp_path).igpu_max_mhz != 1500
    assert _profile_files(tmp_path) == before  # no profile file written
    assert "Try now" in panel._try_btn.text() and "without saving" in panel._try_btn.toolTip()


def test_try_now_blocked_while_tuning(panel):
    panel._is_tuning = lambda: True
    _select(panel, "Quiet")
    with patch(Q) as q:
        panel._try_now()
    q.assert_not_called()
    panel._zen_mock.run_write.assert_not_called()
    assert "tuning" in panel._status.text()


def test_try_now_declined_writes_nothing(panel):
    _select(panel, "Quiet")
    with patch(Q, return_value=NO):
        panel._try_now()
    panel._zen_mock.run_write.assert_not_called()


def test_try_now_goes_through_the_clock_guard(panel):
    seen = []
    panel._clock_guard = lambda apply, **kw: seen.append(kw) or False
    _select(panel, "Quiet")
    panel._fmax.setValue(5000)
    with patch(Q) as q:
        panel._try_now()
    assert seen and seen[0]["new_fmax"] == 5000
    q.assert_not_called()
    panel._zen_mock.run_write.assert_not_called()


def test_now_labels_show_values_and_question_mark(panel):
    assert panel._now["stapm"].text() == "now ?"
    panel.set_now(stapm="55 W", fmax=None)
    assert panel._now["stapm"].text() == "now 55 W"
    assert panel._now["fmax"].text() == "now ?"
