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
