"""Red box and "max N W" beside a power box above the board's known ceiling,
and the same for an Fmax box below the firmware's Fmax floor.

Ceilings come from corecycler.power.board_limits (learned from zensmu clamp
reports), the floor from corecycler.power.fmax_floor; a box with nothing
known stays plain.
"""

from __future__ import annotations

import weakref

from PySide6.QtWidgets import QAbstractSpinBox, QFrame, QHBoxLayout, QLabel, QWidget

from corecycler.gui.style import theme
from corecycler.power import board_limits, fmax_floor

_ROWS: weakref.WeakSet[HintRow] = weakref.WeakSet()


class HintRow(QWidget):
    """The spin box with its hint label; use it where the box would go."""

    TIP = "This board caps the limit here; a higher value is clamped to it."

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
        self.hint.setToolTip(self.TIP)
        self.hint.hide()
        lay.addWidget(self.hint)
        spin.valueChanged.connect(self.update_hint)
        _ROWS.add(self)
        self.update_hint()

    def text(self) -> str | None:
        cap = board_limits.over(self.field, self.spin.value())
        return None if cap is None else f"max {cap} W"

    def update_hint(self, *_args) -> None:
        text = self.text()
        if text is None:
            self.frame.setStyleSheet("")
            self.hint.hide()
            return
        self.frame.setStyleSheet(f"#limitFrame {{ border: 2px solid {theme.COLOR_FAIL}; border-radius: 3px; }}")
        self.hint.setText(text)
        self.hint.show()


class FmaxHintRow(HintRow):
    """An Fmax box: below the firmware floor the SMU takes the floor, and the
    app holds the requested clock with a Linux clock limit on every CPU."""

    TIP = (
        "The firmware does not take an Fmax below this floor. A lower value sets Fmax to the floor and "
        "caps every CPU to the requested clock through Linux (scaling_max_freq); the cap is undone when "
        "Fmax is raised to the floor or above, on reset, and after a reboot."
    )

    def __init__(self, spin: QAbstractSpinBox, linux_limit: bool = True) -> None:
        self.linux_limit = linux_limit
        super().__init__(spin, fmax_floor.FLOOR_KEY)

    def text(self) -> str | None:
        value = self.spin.value()
        if not value:
            return None
        if self.linux_limit:
            return fmax_floor.hint(value)
        floor = fmax_floor.floor_mhz()
        if floor is None or value >= floor:
            return None
        return f"Firmware floor {floor} MHz; runs at {floor}"


def with_hint(spin: QAbstractSpinBox, field: str) -> HintRow:
    return HintRow(spin, field)


def with_fmax_hint(spin: QAbstractSpinBox, linux_limit: bool = True) -> FmaxHintRow:
    """``linux_limit`` False: the box only sets the SMU Fmax (no Linux limit)."""
    return FmaxHintRow(spin, linux_limit)


def refresh_all() -> None:
    """Re-check every box, e.g. after a write taught a new ceiling."""
    for row in list(_ROWS):
        row.update_hint()
