"""Responsive grid of compact per-core tiles (no inner scrolling)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QSize
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QLayout, QSpinBox, QVBoxLayout, QWidget

from corecycler.gui.style import phase_label, theme

if TYPE_CHECKING:
    from corecycler.tuner.state import TunerPhase

TILE_MIN_WIDTH = 140
_MAX_COLUMNS = 8


@dataclass(frozen=True)
class CoreTileData:
    core: int
    phase: TunerPhase
    proven: int
    lo: int
    hi: int
    note: str = ""


class CoreTile(QFrame):
    """One core: big label, proven value, phase chip and a Resume from spin box."""

    def __init__(self, data: CoreTileData) -> None:
        super().__init__()
        self.core = data.core
        self.setObjectName("coreTile")
        self.setStyleSheet(
            f"QFrame#coreTile {{ background: {theme.BG_PANEL}; border: 1px solid {theme.BORDER_DIM};"
            " border-radius: 6px; }"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 5, 8, 5)
        lay.setSpacing(4)

        top = QHBoxLayout()
        self.title = QLabel(f"Core {data.core}")
        font = self.title.font()
        font.setBold(True)
        self.title.setFont(font)
        top.addWidget(self.title)
        self.note_marker = QLabel("ⓘ")
        self.note_marker.setStyleSheet(f"color: {theme.COLOR_WARN};")
        self.note_marker.setVisible(bool(data.note))
        top.addWidget(self.note_marker)
        top.addStretch()
        color = theme.PHASE_COLORS[data.phase]
        self.chip = QLabel(phase_label(data.phase))
        self.chip.setStyleSheet(
            f"color: {color}; border: 1px solid {color}; border-radius: 8px; padding: 0px 7px; font-size: 11px;"
        )
        top.addWidget(self.chip)
        lay.addLayout(top)

        row = QHBoxLayout()
        self.proven_label = QLabel(str(data.proven))
        pf = self.proven_label.font()
        pf.setPointSizeF(pf.pointSizeF() * 1.3)
        pf.setBold(True)
        self.proven_label.setFont(pf)
        self.proven_label.setToolTip("Proven value")
        row.addWidget(self.proven_label)
        row.addStretch()
        self.spin = QSpinBox()
        self.spin.setRange(data.lo, data.hi)
        self.spin.setValue(max(data.lo, min(data.hi, data.proven)))
        self.spin.setToolTip(f"Resume from: core {data.core} continues from this value (proven {data.proven}).")
        row.addWidget(self.spin, 1)
        lay.addLayout(row)

        self.setToolTip(data.note if data.note else f"Core {data.core}")
        self.note = data.note


class CoreTileGrid(QWidget):
    """Tiles reflowed to the available width; sizes to content."""

    def __init__(self) -> None:
        super().__init__()
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(8)
        self._grid.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._tiles: list[CoreTile] = []
        self._columns = 0

    def set_tiles(self, items: list[CoreTileData]) -> dict[int, QSpinBox]:
        for t in self._tiles:
            self._grid.removeWidget(t)
            t.setParent(None)
            t.deleteLater()
        self._tiles = [CoreTile(d) for d in items]
        self._columns = 0
        self._reflow(self.width())
        return {t.core: t.spin for t in self._tiles}

    def tiles(self) -> list[CoreTile]:
        return list(self._tiles)

    def columns(self) -> int:
        return self._columns

    @staticmethod
    def columns_for_width(width: int, count: int) -> int:
        cols = max(1, min(_MAX_COLUMNS, (width + 8) // (TILE_MIN_WIDTH + 8)))
        return max(1, min(cols, count)) if count else 1

    def _reflow(self, width: int) -> None:
        cols = self.columns_for_width(width, len(self._tiles))
        if cols == self._columns and self._grid.count() == len(self._tiles):
            return
        self._columns = cols
        for t in self._tiles:
            self._grid.removeWidget(t)
        for i, t in enumerate(self._tiles):
            self._grid.addWidget(t, i // cols, i % cols)
        for c in range(cols):
            self._grid.setColumnStretch(c, 1)
        rows = -(-len(self._tiles) // cols) if self._tiles else 0
        tile_h = max((t.sizeHint().height() for t in self._tiles), default=0)
        self.setMinimumHeight(rows * tile_h + max(0, rows - 1) * self._grid.spacing())
        self.updateGeometry()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._reflow(event.size().width())

    def sizeHint(self) -> QSize:
        return self._grid.sizeHint()

    def minimumSizeHint(self) -> QSize:
        return QSize(TILE_MIN_WIDTH, self._grid.minimumSize().height())
