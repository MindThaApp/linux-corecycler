"""Typing into number boxes that show a word instead of a number.

A box that reads "Off", "N/A" or "not readable" holds its minimum value and
shows the word. Qt then ignores digits and Backspace, so only the arrows work.
This filter selects the word when the box is entered or a number key is
pressed, so typing a digit replaces it and Backspace empties it. A box left
empty goes back to its special value. Arrow keys and the wheel are untouched.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QLineEdit

_EDIT_KEYS = (Qt.Key.Key_Backspace, Qt.Key.Key_Delete)


def _showing_special(spin: QAbstractSpinBox) -> bool:
    word = spin.specialValueText()
    return bool(word) and spin.lineEdit().text() == word


class SpecialTextFilter(QObject):
    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 (Qt override)
        if not isinstance(obj, QLineEdit):
            return False
        spin = obj.parentWidget()
        if not isinstance(spin, QAbstractSpinBox) or not spin.specialValueText():
            return False
        kind = event.type()
        if kind == QEvent.Type.KeyPress and _showing_special(spin):
            assert isinstance(event, QKeyEvent)
            text = event.text()
            if event.key() in _EDIT_KEYS or (text and text.isdigit()):
                obj.selectAll()
                if event.key() in _EDIT_KEYS:
                    obj.clear()
                    return True
        elif kind == QEvent.Type.FocusOut and not obj.text().strip():
            spin.setValue(spin.minimum())
            if obj.text() != spin.specialValueText():
                obj.setText(spin.specialValueText())
        return False


def install(app: QApplication) -> SpecialTextFilter:
    """Install the filter app-wide; keep the returned object alive."""
    flt = SpecialTextFilter(app)
    app.installEventFilter(flt)
    return flt
