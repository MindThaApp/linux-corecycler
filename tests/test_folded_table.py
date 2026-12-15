"""FoldedTable: logical rows shown in two side-by-side blocks."""

from __future__ import annotations

import sys as _sys

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtWidgets import QApplication, QSpinBox, QTableWidget, QTableWidgetItem


def _table(rows=16, cols=3):
    QApplication.instance() or QApplication([])
    from corecycler.gui.widgets.folded_table import FoldedTable

    t = FoldedTable()
    t.setColumnCount(cols)
    t.setHorizontalHeaderLabels([f"h{c}" for c in range(cols)])
    t.setRowCount(rows)
    return t


def test_sixteen_rows_fold_to_eight():
    t = _table(16, 3)
    assert t.rowCount() == 16 and t.columnCount() == 3
    assert QTableWidget.rowCount(t) == 8 and QTableWidget.columnCount(t) == 6
    assert t.visual_row_count() == 8


def test_odd_count_uses_ceil():
    t = _table(9, 2)
    assert QTableWidget.rowCount(t) == 5 and QTableWidget.columnCount(t) == 4


def test_small_table_not_folded():
    t = _table(6, 2)
    assert QTableWidget.rowCount(t) == 6 and QTableWidget.columnCount(t) == 2


def test_headers_repeat():
    t = _table(16, 3)
    labels = [QTableWidget.horizontalHeaderItem(t, c).text() for c in range(6)]
    assert labels == ["h0", "h1", "h2"] * 2
    assert t.horizontalHeaderItem(1).text() == "h1"


def test_items_round_trip_and_position():
    t = _table(16, 3)
    for r in range(16):
        for c in range(3):
            t.setItem(r, c, QTableWidgetItem(f"{r}:{c}"))
    assert all(t.item(r, c).text() == f"{r}:{c}" for r in range(16) for c in range(3))
    assert QTableWidget.item(t, 0, 0).text() == "0:0"
    assert QTableWidget.item(t, 0, 3).text() == "8:0"
    assert QTableWidget.item(t, 7, 5).text() == "15:2"
    assert t.takeItem(9, 1).text() == "9:1"
    assert t.item(9, 1) is None


def test_growing_rows_keeps_items():
    t = _table(0, 2)
    for r in range(12):
        t.insertRow(t.rowCount())
        t.setItem(r, 1, QTableWidgetItem(str(r)))
    assert t.rowCount() == 12 and QTableWidget.rowCount(t) == 6
    assert [t.item(r, 1).text() for r in range(12)] == [str(r) for r in range(12)]


def test_shrinking_rows_drops_items():
    t = _table(16, 1)
    for r in range(16):
        t.setItem(r, 0, QTableWidgetItem(str(r)))
    t.setRowCount(4)
    assert t.rowCount() == 4 and QTableWidget.rowCount(t) == 4
    assert [t.item(r, 0).text() for r in range(4)] == ["0", "1", "2", "3"]
    assert t.item(10, 0) is None


def test_cell_widgets():
    t = _table(16, 2)
    spins = {}
    for r in range(16):
        spins[r] = QSpinBox()
        t.setCellWidget(r, 1, spins[r])
    assert all(t.cellWidget(r, 1) is spins[r] for r in range(16))
    assert QTableWidget.cellWidget(t, 0, 3) is spins[8]


def test_column_width_applies_to_both_blocks():
    t = _table(16, 3)
    t.setColumnWidth(1, 77)
    assert QTableWidget.columnWidth(t, 1) == 77 and QTableWidget.columnWidth(t, 4) == 77
    t.setRowCount(4)
    assert QTableWidget.columnWidth(t, 1) == 77


def test_current_cell_signal_is_logical():
    t = _table(16, 3)
    got = []
    t.currentLogicalCellChanged.connect(lambda *a: got.append(a))
    t.setCurrentCell(2, 5)  # visual: block 1, row 2 -> logical core 10, col 2
    assert got[-1][:2] == (10, 2)
    assert t.currentRow() == 10 and t.currentColumn() == 2


def test_selected_logical_rows():
    t = _table(16, 3)
    t.setCurrentCell(1, 4)
    t.item(9, 1)  # no item needed for selection
    t.selectionModel().select(t.model().index(1, 4), t.selectionModel().SelectionFlag.Select)
    t.selectionModel().select(t.model().index(3, 0), t.selectionModel().SelectionFlag.Select)
    assert t.selectedLogicalRows() == [3, 9]


def test_out_of_range_is_ignored():
    t = _table(4, 2)
    t.setItem(9, 0, QTableWidgetItem("x"))
    assert t.item(9, 0) is None


def _topo16():
    from corecycler.engine.topology import CPUTopology, PhysicalCore

    topo = CPUTopology(model_name="Test 16C", family=26, model=0x44, physical_cores=16, ccds=2)
    for cid in range(16):
        topo.cores[cid] = PhysicalCore(core_id=cid, ccd=cid // 8, ccx=None, logical_cpus=(cid, cid + 16))
    return topo


def test_results_table_is_folded():
    from corecycler.engine.scheduler import CoreTestStatus
    from corecycler.gui.results_tab import ResultsTab

    QApplication.instance() or QApplication([])
    tab = ResultsTab()
    tab.init_cores({i: CoreTestStatus(core_id=i, ccd=i // 8, state="pending") for i in range(16)})
    assert QTableWidget.rowCount(tab._table) == 8 and tab._table.rowCount() == 16
    assert tab._table.item(12, 0).text() == "12"


def test_curve_optimizer_table_is_folded():
    from corecycler.gui.smu_tab import SMUTab

    QApplication.instance() or QApplication([])
    tab = SMUTab(_topo16())
    assert QTableWidget.rowCount(tab._table) == 8 and tab._table.rowCount() == 16
    assert tab._table.cellWidget(11, 3) is tab._spinboxes[11]


def test_tuner_tables_are_folded():
    from corecycler.gui.tuner_tab import TunerTab

    QApplication.instance() or QApplication([])
    tab = TunerTab(db=None, topology=_topo16(), smu=None)
    assert QTableWidget.rowCount(tab._per_core_start_table) == 8
    assert tab._per_core_start_table.cellWidget(9, 1) is tab._per_core_start_spins[9]
    for cid in range(16):
        tab._core_table.insertRow(tab._core_table.rowCount())
        tab._core_table.setItem(cid, 0, QTableWidgetItem(str(cid)))
    assert QTableWidget.rowCount(tab._core_table) == 8
    assert tab._find_core_row(13) == 13


def test_history_core_results_table_is_folded():
    from corecycler.gui.history_tab import HistoryTab

    QApplication.instance() or QApplication([])
    tab = HistoryTab(None)
    table = tab._core_results_table
    table.setColumnCount(2)
    table.setRowCount(16)
    assert QTableWidget.rowCount(table) == 8
