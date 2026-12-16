"""Number boxes that show a word (Off, N/A) take typed digits and Backspace."""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDoubleSpinBox, QSpinBox

from corecycler.gui.widgets import special_text

QApplication.instance() or QApplication([])


@pytest.fixture
def flt():
    f = special_text.install(QApplication.instance())
    yield f
    QApplication.instance().removeEventFilter(f)


def _box(cls=QSpinBox):
    b = cls()
    b.setRange(0, 500)
    b.setSpecialValueText("not readable")
    b.setValue(0)
    b.show()
    b.activateWindow()
    b.setFocus()
    QApplication.processEvents()
    return b


@pytest.mark.parametrize("cls", [QSpinBox, QDoubleSpinBox])
def test_typing_digits_replaces_the_special_text(flt, cls):
    b = _box(cls)
    assert b.lineEdit().text() == "not readable"
    QTest.keyClicks(b.lineEdit(), "120")
    QTest.keyClick(b.lineEdit(), Qt.Key.Key_Tab)
    assert b.value() == 120


def test_backspace_empties_and_focus_loss_restores_the_special_value(flt):
    b = _box()
    QTest.keyClick(b.lineEdit(), Qt.Key.Key_Backspace)
    assert b.lineEdit().text() == ""
    b.clearFocus()
    QApplication.processEvents()
    assert b.value() == 0
    assert b.lineEdit().text() == "not readable"


def test_arrows_still_step(flt):
    b = _box()
    QTest.keyClick(b.lineEdit(), Qt.Key.Key_Up)
    assert b.value() == 1
