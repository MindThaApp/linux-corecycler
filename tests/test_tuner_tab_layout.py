"""Auto-Tuner tab layout: three non-collapsible panes, fixed button bar, saved sizes."""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QScrollArea, QSplitter

from corecycler.config import settings as cfg
from corecycler.gui.tuner_tab import TunerTab


@pytest.fixture
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture
def tab(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
    t = TunerTab(None, None, None)
    t.resize(1000, 900)
    t.show()
    return t


def test_three_panes_not_collapsible(tab):
    sp = tab._splitter
    assert isinstance(sp, QSplitter)
    assert sp.count() == 3
    assert not sp.childrenCollapsible()


def test_settings_pane_scrolls_and_core_table_min_rows(tab):
    assert isinstance(tab._splitter.widget(0), QScrollArea)
    assert tab._splitter.widget(1) is tab._core_table
    assert tab._core_table.minimumHeight() >= 8 * tab._core_table.verticalHeader().defaultSectionSize()


def test_button_row_outside_splitter(tab):
    for btn in (tab._start_btn, tab._pause_btn, tab._resume_btn, tab._abort_btn, tab._validate_btn, tab._export_btn):
        assert not tab._splitter.isAncestorOf(btn)


def test_core_table_gets_largest_share(tab):
    s = tab._splitter.sizes()
    assert s[1] == max(s)


def test_state_persists_and_restores(tab):
    tab._splitter.setSizes([200, 400, 200])
    tab._save_splitter()
    assert cfg.load_settings().tuner_splitter_state
    t2 = TunerTab(None, None, None)
    assert t2._restore_splitter()


def test_collapsed_state_rejected(tab):
    mins = tab._pane_minimums()
    for i in range(3):
        tab._splitter.widget(i).setMinimumHeight(0)
    tab._splitter.setChildrenCollapsible(True)
    tab._splitter.setSizes([0, 800, 100])
    bad = bytes(tab._splitter.saveState().toBase64()).decode()
    for i, m in enumerate(mins):
        tab._splitter.widget(i).setMinimumHeight(m)
    s = cfg.load_settings()
    s.tuner_splitter_state = bad
    cfg.save_settings(s)
    tab._splitter.setChildrenCollapsible(False)
    assert not tab._restore_splitter()


def test_garbage_state_rejected(tab):
    s = cfg.load_settings()
    s.tuner_splitter_state = "not-a-state"
    cfg.save_settings(s)
    assert not tab._restore_splitter()


def test_reset_layout_restores_defaults(tab):
    default = tab._splitter.sizes()
    tab._splitter.setSizes([150, 300, 400])
    tab._reset_splitter()
    after = tab._splitter.sizes()
    assert after[1] == max(after)
    assert all(a >= m for a, m in zip(after, tab._pane_minimums(), strict=True))
    assert Qt.Orientation.Vertical == tab._splitter.orientation()
    assert len(default) == 3


def test_columns_are_resizable_and_the_last_fills_the_row(tab):
    from PySide6.QtWidgets import QHeaderView

    for table in (tab._core_table, tab._log_table):
        header = table.horizontalHeader()
        assert header.stretchLastSection()
        for col in range(table.columnCount()):
            assert header.sectionResizeMode(col) == QHeaderView.ResizeMode.Interactive


def test_log_time_column_fits_a_full_timestamp(tab):
    width = tab._log_table.fontMetrics().horizontalAdvance("2026-12-31 23:59:59")
    assert tab._log_table.columnWidth(0) > width


def test_column_widths_persist(tab, qapp, tmp_path, monkeypatch):
    tab._log_table.horizontalHeader().resizeSection(0, 260)
    assert tab._columns_save_timer.isActive()  # saved once the drag settles
    tab._save_columns()
    saved = cfg.load_settings()
    assert saved.tuner_log_columns[0] == 260
    assert len(saved.tuner_core_columns) == tab._core_table.columnCount()
    again = TunerTab(None, None, None)
    assert again._log_table.columnWidth(0) == 260


@pytest.mark.parametrize("bad", [[100, 100], ["x"] * 7, [True] * 7, [5] * 7, "260"])
def test_invalid_saved_widths_are_ignored(qapp, tmp_path, monkeypatch, bad):
    monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
    s = cfg.load_settings()
    s.tuner_log_columns = bad
    cfg.save_settings(s)
    default = TunerTab(None, None, None)._log_table.columnWidth(0)
    assert default > 100  # the full-timestamp default, not a saved value


def test_reset_layout_restores_default_columns(tab):
    default = tab._log_table.columnWidth(0)
    tab._log_table.horizontalHeader().resizeSection(0, 400)
    tab._save_columns()
    tab._reset_layout()
    assert tab._log_table.columnWidth(0) == default
    assert cfg.load_settings().tuner_log_columns == []
    assert not tab._columns_save_timer.isActive()


def test_other_tabs_use_resizable_columns(qapp):
    from PySide6.QtWidgets import QHeaderView, QTableWidget

    from corecycler.gui.widgets.columns import resizable_columns, valid_widths

    table = QTableWidget(0, 4)
    resizable_columns(table, {0: 70})
    header = table.horizontalHeader()
    assert header.stretchLastSection()
    assert all(header.sectionResizeMode(c) == QHeaderView.ResizeMode.Interactive for c in range(4))
    assert table.columnWidth(0) == 70
    assert valid_widths([50, 60], 2) == [50, 60]
    assert valid_widths([50], 2) is None

    from pathlib import Path

    gui = Path(__file__).parent.parent / "src" / "corecycler" / "gui"
    for name in ("results_tab.py", "history_tab.py", "smu_tab.py", "memory_tab.py", "tuner_tab.py"):
        text = (gui / name).read_text()
        assert "ResizeMode.Stretch" not in text and "ResizeMode.Fixed" not in text, name
