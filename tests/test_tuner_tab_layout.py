"""Auto-Tuner tab layout: one scrolling page, full-height sections, saved column widths."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QPoint, Qt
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


def test_one_page_without_splitter_or_inner_scroll(tab):
    assert not tab.findChildren(QSplitter)
    assert isinstance(tab.page_scroll, QScrollArea)
    page = tab.page_scroll.widget()
    for view in (tab._core_table, tab._log_table, tab._summary_events):
        assert page.isAncestorOf(view)
        assert view.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff


def test_button_row_is_on_the_page(tab):
    page = tab.page_scroll.widget()
    for btn in (tab._start_btn, tab._pause_btn, tab._resume_btn, tab._abort_btn, tab._validate_btn, tab._export_btn):
        assert page.isAncestorOf(btn)


def test_sections_stack_in_order(tab):
    from PySide6.QtWidgets import QApplication

    QApplication.processEvents()
    assert tab._core_table.mapTo(tab, QPoint(0, 0)).y() < tab._log_table.mapTo(tab, QPoint(0, 0)).y()


def test_reset_layout_restores_full_height_sections(tab):
    from corecycler.gui.widgets.fit import refit

    tab._core_table._fit.cap = 60
    refit(tab._core_table)
    tab._reset_layout()
    assert tab._core_table._fit.cap is None
    assert tab._core_table.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff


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
