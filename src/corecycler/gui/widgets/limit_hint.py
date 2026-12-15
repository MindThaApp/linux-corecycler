"""Red box and "max N W" beside a power box above the board's known ceiling.

Ceilings come from corecycler.power.board_limits (learned from zensmu clamp
reports); a box with no known ceiling stays plain.
"""

from __future__ import annotations

import weakref

from PySide6.QtWidgets import QAbstractSpinBox, QFrame, QHBoxLayout, QLabel, QWidget

from corecycler.gui.style import theme
from corecycler.power import board_limits

_ROWS: weakref.WeakSet[HintRow] = weakref.WeakSet()


class HintRow(QWidget):
    """The spin box with its hint label; use it where the box would go."""

    def __init__(self, spin: QAbstractSpinBox, field: str) -> None:
        super().__init__()
        self.spin = spin
        self.field = field
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        # The red border sits on a frame around the box: a style sheet on the
        # spin box itself replaces its native arrows and breaks them.
        self.frame = QFrame()
        self.frame.setObjectName("limitFrame")
        inner = QHBoxLayout(self.frame)
        inner.setContentsMargins(2, 2, 2, 2)
        inner.addWidget(spin)
        lay.addWidget(self.frame, 1)
        self.hint = QLabel()
        self.hint.setStyleSheet(f"color: {theme.COLOR_FAIL}; font-weight: bold;")
        self.hint.setToolTip("This board caps the limit here; a higher value is clamped to it.")
        self.hint.hide()
        lay.addWidget(self.hint)
        spin.valueChanged.connect(self.update_hint)
        _ROWS.add(self)
        self.update_hint()

    def update_hint(self, *_args) -> None:
        cap = board_limits.over(self.field, self.spin.value())
        if cap is None:
            self.frame.setStyleSheet("")
            self.hint.hide()
            return
        self.frame.setStyleSheet(f"#limitFrame {{ border: 2px solid {theme.COLOR_FAIL}; border-radius: 3px; }}")
        self.hint.setText(f"max {cap} W")
        self.hint.show()


def with_hint(spin: QAbstractSpinBox, field: str) -> HintRow:
    return HintRow(spin, field)


def refresh_all() -> None:
    """Re-check every box, e.g. after a write taught a new ceiling."""
    for row in list(_ROWS):
        row.update_hint()
