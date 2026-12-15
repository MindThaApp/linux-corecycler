"""Mouse-wheel guard: the wheel scrolls the page, not the box under the pointer.

Number boxes, drop-downs and sliders only take wheel steps once they have been
clicked (have keyboard focus). Until then the wheel scrolls the table or page
around them, so scrolling a page past a box never changes a value by accident.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QAbstractSlider,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QScrollBar,
)

_GUARDED = (QAbstractSpinBox, QComboBox, QAbstractSlider)


class WheelGuard(QObject):
    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 (Qt override)
        if not isinstance(obj, _GUARDED) or isinstance(obj, QScrollBar):
            return False
        if event.type() == QEvent.Type.Polish:
            # Qt focuses wheel-focus widgets on the first wheel tick, before any
            # filter runs; a click or Tab must be the only way in.
            if obj.focusPolicy() == Qt.FocusPolicy.WheelFocus:
                obj.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            return False
        if event.type() != QEvent.Type.Wheel:
            return False
        if obj.hasFocus():
            return False
        # Hand the wheel to the nearest scrolling area (a table or the page).
        parent = obj.parentWidget()
        while parent is not None and not isinstance(parent, QAbstractScrollArea):
            parent = parent.parentWidget()
        if parent is not None:
            QApplication.sendEvent(parent.viewport(), event)
        return True


def install(app: QApplication) -> WheelGuard:
    """Install the guard app-wide; keep the returned object alive."""
    guard = WheelGuard(app)
    app.installEventFilter(guard)
    return guard
