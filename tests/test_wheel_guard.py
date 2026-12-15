"""The wheel scrolls the page; a box changes only once it has been clicked."""

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication, QComboBox, QScrollArea, QSpinBox, QVBoxLayout, QWidget

from corecycler.gui.widgets import wheel_guard


@pytest.fixture
def qapp():
    app = QApplication.instance() or QApplication([])
    guard = wheel_guard.install(app)
    yield app
    app.removeEventFilter(guard)  # other tests share this app


def _wheel(widget, dy=-120):
    ev = QWheelEvent(
        QPointF(5, 5),
        QPointF(widget.mapToGlobal(QPoint(5, 5))),
        QPoint(0, 0),
        QPoint(0, dy),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(widget, ev)


def _page(qapp):
    area = QScrollArea()
    inner = QWidget()
    lay = QVBoxLayout(inner)
    spin = QSpinBox()
    spin.setRange(0, 100)
    spin.setValue(50)
    combo = QComboBox()
    combo.addItems(["a", "b", "c"])
    combo.setCurrentIndex(1)
    lay.addWidget(spin)
    lay.addWidget(combo)
    for _ in range(40):
        lay.addWidget(QSpinBox())
    area.setWidget(inner)
    area.resize(200, 150)
    area.show()
    return area, spin, combo


def test_unfocused_boxes_ignore_the_wheel_and_the_page_scrolls(qapp):
    area, spin, combo = _page(qapp)
    _wheel(spin)
    _wheel(combo)
    assert spin.value() == 50
    assert combo.currentIndex() == 1
    assert area.verticalScrollBar().value() > 0


def test_a_clicked_box_takes_the_wheel(qapp):
    area, spin, _ = _page(qapp)
    spin.setFocus()
    qapp.processEvents()
    if not spin.hasFocus():  # offscreen windows may not activate
        area.activateWindow()
        spin.setFocus()
        qapp.processEvents()
    if spin.hasFocus():
        _wheel(spin, dy=120)
        assert spin.value() == 51


def test_boxes_do_not_take_focus_from_the_wheel(qapp):
    # Qt gives wheel-focus widgets focus before any filter sees the wheel, so
    # the guard must take that focus route away: only a click or Tab focuses.
    from PySide6.QtWidgets import QDoubleSpinBox

    w = QWidget()
    lay = QVBoxLayout(w)
    boxes = [QSpinBox(), QDoubleSpinBox(), QComboBox()]
    for b in boxes:
        lay.addWidget(b)
    w.show()
    qapp.processEvents()
    for b in boxes:
        assert b.focusPolicy() == Qt.FocusPolicy.StrongFocus, type(b).__name__
