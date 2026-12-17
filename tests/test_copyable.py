"""App-wide selectable text and copyable tables."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QItemSelection, QItemSelectionModel, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QLabel,
    QMainWindow,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from corecycler.gui.widgets import copyable


@pytest.fixture
def app():
    a = QApplication.instance() or QApplication([])
    flt = copyable.install(a)
    yield a
    a.removeEventFilter(flt)
    flt.deleteLater()
    # QTest.keyClick(Ctrl+C) leaves Ctrl latched in QGuiApplication, which turns
    # later selectRow() calls in other test modules into toggles.
    QTest.keyRelease(QWidget(), Qt.Key.Key_Control)


def _table() -> QTableWidget:
    t = QTableWidget(3, 3)
    t.setHorizontalHeaderLabels(["A", "B", "C"])
    for r in range(3):
        for c in range(3):
            t.setItem(r, c, QTableWidgetItem(f"{r}{c}"))
    t.ensurePolished()
    return t


def _clip() -> str:
    return QGuiApplication.clipboard().text()


def test_table_gets_extended_selection_and_block_copy(app):
    t = _table()
    assert t.selectionMode() == QAbstractItemView.SelectionMode.ExtendedSelection
    sel = QItemSelection(t.model().index(0, 0), t.model().index(1, 1))
    t.selectionModel().select(sel, QItemSelectionModel.SelectionFlag.ClearAndSelect)
    t.setFocus()
    QTest.keyClick(t, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    assert _clip() == "00\t01\n10\t11"
    assert "<td>00</td>" in QGuiApplication.clipboard().mimeData().html()


def test_whole_column_copies_headers(app):
    t = _table()
    t.selectColumn(1)
    assert copyable.copy_selection(t)
    assert _clip() == "B\n01\n11\n21"
    t.clearSelection()
    t.selectRow(0)
    copyable.copy_selection(t, True)
    assert _clip() == "A\tB\tC\n00\t01\t02"


def test_opted_out_view_keeps_single_selection_and_copies_row(app):
    t = _table()
    t.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    t.setProperty("_copyable_mode", None)
    t.setProperty(copyable.KEEP_PROPERTY, True)
    assert copyable.apply_to_view(t) == "copy_only"
    assert t.selectionMode() == QAbstractItemView.SelectionMode.SingleSelection
    t.setCurrentCell(2, 0)
    t.selectionModel().clearSelection()
    t.setFocus()
    QTest.keyClick(t, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    assert _clip() == "20\t21\t22"


def test_signal_connection_opts_out(app):
    t = QTableWidget(2, 2)
    t.itemSelectionChanged.connect(lambda: None)
    t.ensurePolished()
    assert t.selectionMode() == QAbstractItemView.SelectionMode.ExtendedSelection
    assert t.property("_copyable_mode") == "copy_only"
    t2 = QTableWidget(2, 2)
    t2.selectionModel().selectionChanged.connect(lambda *_: None)
    t2.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    t2.ensurePolished()
    assert t2.selectionMode() == QAbstractItemView.SelectionMode.SingleSelection
    assert t2.property("_copyable_mode") == "copy_only"


def test_label_becomes_selectable_but_link_label_does_not(app):
    plain = QLabel("hello")
    plain.ensurePolished()
    assert plain.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse
    assert plain.focusPolicy() == Qt.FocusPolicy.ClickFocus
    link = QLabel('<a href="https://x.y">x</a>')
    link.ensurePolished()
    assert not link.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse


def test_status_bar_copy(app):
    win = QMainWindow()
    win.statusBar().showMessage("Run finished")
    assert copyable.copy_status(win.statusBar())
    assert _clip() == "Run finished"
    win.statusBar().clearMessage()
    assert not copyable.copy_status(win.statusBar())


def test_no_filter_leaks_between_tests():
    t = QTableWidget(1, 1)
    t.ensurePolished()
    assert t.property("_copyable_mode") is None
    assert not QApplication.keyboardModifiers() & Qt.KeyboardModifier.ControlModifier
