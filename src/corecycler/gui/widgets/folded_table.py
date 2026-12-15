"""A per-core table folded into two side-by-side halves.

Callers keep working with logical rows (row = core position) and logical
columns; the widget maps them onto a half-height grid with the columns
repeated: logical row r sits at visual row ``r % half``, visual column
``(r // half) * columns + col``.
"""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QTableWidget, QTableWidgetItem, QWidget

from corecycler.gui.style import theme


class FoldedTable(QTableWidget):
    """QTableWidget that shows its logical rows in two blocks side by side.

    Tables with at most ``fold_min_rows`` rows stay a single block. Cell
    widgets must be set after the final row count (a relayout moves items,
    not widgets).
    """

    fold_min_rows = 8
    currentLogicalCellChanged = Signal(int, int, int, int)

    def __init__(self, rows: int = 0, columns: int = 0, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._n = 0
        self._lc = 0
        self._fold = 1
        self._labels: list[str] = []
        self._widths: dict[int, int] = {}
        self.verticalHeader().setVisible(False)
        self.currentCellChanged.connect(self._emit_logical_current)
        if columns:
            self.setColumnCount(columns)
        if rows:
            self.setRowCount(rows)

    # -- mapping ---------------------------------------------------------

    def _half(self, n: int | None = None, fold: int | None = None) -> int:
        n = self._n if n is None else n
        fold = self._fold if fold is None else fold
        return max(1, -(-n // fold))

    def visual_pos(self, row: int, col: int) -> tuple[int, int]:
        half = self._half()
        return row % half, (row // half) * self._lc + col

    def logical_pos(self, vrow: int, vcol: int) -> tuple[int, int] | None:
        if self._lc <= 0 or vrow < 0 or vcol < 0:
            return None
        row = (vcol // self._lc) * self._half() + vrow
        return (row, vcol % self._lc) if row < self._n else None

    def _in_range(self, row: int, col: int) -> bool:
        return 0 <= row < self._n and 0 <= col < self._lc

    # -- layout ----------------------------------------------------------

    def _relayout(self, n: int, lc: int) -> None:
        header = self.horizontalHeader()
        widths = {c: QTableWidget.columnWidth(self, c) for c in range(self._lc)}
        if header.stretchLastSection() and self._lc:
            # The stretched width is not a chosen width; do not carry it over.
            last = self._lc - 1
            widths[last] = max(header.sectionSizeHint(last), header.defaultSectionSize())
        widths.update(self._widths)
        kept: dict[tuple[int, int], QTableWidgetItem] = {}
        for r in range(self._n):
            for c in range(self._lc):
                item = QTableWidget.takeItem(self, *self.visual_pos(r, c))
                if item is not None and r < n and c < lc:
                    kept[(r, c)] = item
        self._n, self._lc = n, lc
        self._fold = 2 if n > self.fold_min_rows else 1
        QTableWidget.setRowCount(self, self._half() if n else 0)
        QTableWidget.setColumnCount(self, lc * self._fold)
        self._apply_headers()
        for col, width in widths.items():
            if col < lc:
                for block in range(self._fold):
                    QTableWidget.setColumnWidth(self, block * lc + col, width)
        for (r, c), item in kept.items():
            QTableWidget.setItem(self, *self.visual_pos(r, c), item)
        self.viewport().update()

    def _apply_headers(self) -> None:
        labels = (self._labels + [""] * self._lc)[: self._lc] if self._labels else []
        if labels:
            QTableWidget.setHorizontalHeaderLabels(self, labels * self._fold)

    def setRowCount(self, rows: int) -> None:
        if rows != self._n:
            self._relayout(rows, self._lc)

    def setColumnCount(self, columns: int) -> None:
        if columns != self._lc:
            self._relayout(self._n, columns)

    def insertRow(self, row: int) -> None:
        if row != self._n:
            raise NotImplementedError("FoldedTable only appends rows")
        self.setRowCount(self._n + 1)

    def visual_row_count(self) -> int:
        return QTableWidget.rowCount(self)

    def rowCount(self) -> int:
        return self._n

    def columnCount(self) -> int:
        return self._lc

    def setHorizontalHeaderLabels(self, labels) -> None:
        self._labels = list(labels)
        if not self._lc:
            self.setColumnCount(len(self._labels))
        self._apply_headers()

    def horizontalHeaderItem(self, column: int):
        return QTableWidget.horizontalHeaderItem(self, column) if 0 <= column < self._lc else None

    def setColumnWidth(self, column: int, width: int) -> None:
        self._widths[column] = width
        for block in range(self._fold):
            QTableWidget.setColumnWidth(self, block * self._lc + column, width)

    def columnWidth(self, column: int) -> int:
        return QTableWidget.columnWidth(self, column)

    # -- cells -----------------------------------------------------------

    def setItem(self, row: int, column: int, item: QTableWidgetItem) -> None:
        if self._in_range(row, column):
            QTableWidget.setItem(self, *self.visual_pos(row, column), item)

    def item(self, row: int, column: int) -> QTableWidgetItem | None:
        return QTableWidget.item(self, *self.visual_pos(row, column)) if self._in_range(row, column) else None

    def takeItem(self, row: int, column: int) -> QTableWidgetItem | None:
        return QTableWidget.takeItem(self, *self.visual_pos(row, column)) if self._in_range(row, column) else None

    def setCellWidget(self, row: int, column: int, widget: QWidget) -> None:
        if self._in_range(row, column):
            QTableWidget.setCellWidget(self, *self.visual_pos(row, column), widget)

    def cellWidget(self, row: int, column: int) -> QWidget | None:
        return QTableWidget.cellWidget(self, *self.visual_pos(row, column)) if self._in_range(row, column) else None

    def removeCellWidget(self, row: int, column: int) -> None:
        if self._in_range(row, column):
            QTableWidget.removeCellWidget(self, *self.visual_pos(row, column))

    # -- current cell and selection -------------------------------------

    def _emit_logical_current(self, row: int, col: int, prev_row: int, prev_col: int) -> None:
        cur = self.logical_pos(row, col) or (-1, -1)
        prev = self.logical_pos(prev_row, prev_col) or (-1, -1)
        self.currentLogicalCellChanged.emit(cur[0], cur[1], prev[0], prev[1])

    def currentRow(self) -> int:
        pos = self.logical_pos(QTableWidget.currentRow(self), QTableWidget.currentColumn(self))
        return pos[0] if pos else -1

    def currentColumn(self) -> int:
        pos = self.logical_pos(QTableWidget.currentRow(self), QTableWidget.currentColumn(self))
        return pos[1] if pos else -1

    def selectedLogicalRows(self) -> list[int]:
        rows = set()
        for idx in self.selectedIndexes():
            pos = self.logical_pos(idx.row(), idx.column())
            if pos:
                rows.add(pos[0])
        return sorted(rows)

    # -- separator -------------------------------------------------------

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._fold < 2 or not self._lc:
            return
        x = self.columnViewportPosition(self._lc)
        painter = QPainter(self.viewport())
        painter.setPen(QPen(QColor(theme.BORDER_DIM), 2))
        painter.drawLine(x, 0, x, self.viewport().height())
        painter.end()
