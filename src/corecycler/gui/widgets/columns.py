"""Table columns the user can resize: drag an edge, double-click it to fit."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import QHeaderView

if TYPE_CHECKING:
    from PySide6.QtWidgets import QTableWidget


def resizable_columns(table: QTableWidget, widths: dict[int, int] | None = None) -> None:
    """Every column Interactive, the last one filling the rest of the row."""
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    header.setStretchLastSection(True)
    for col, width in (widths or {}).items():
        table.setColumnWidth(col, width)


def valid_widths(saved: object, count: int) -> list[int] | None:
    """Saved widths for a table with ``count`` columns, or None when unusable."""
    if not isinstance(saved, list) or len(saved) != count:
        return None
    if not all(isinstance(w, int) and not isinstance(w, bool) and 10 <= w <= 4000 for w in saved):
        return None
    return saved
