"""Typing into the profile editor's number boxes with the app-wide filters installed as main() does."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from corecycler.gui.profiles_panel import ProfilesPanel
from corecycler.gui.widgets import copyable, special_text

QApplication.instance() or QApplication([])


@pytest.fixture
def filters():
    app = QApplication.instance()
    a, b = special_text.install(app), copyable.install(app)
    yield
    app.removeEventFilter(a)
    app.removeEventFilter(b)


@pytest.fixture
def panel(filters):
    zen = MagicMock()
    zen.telemetry.return_value = None
    ig = MagicMock()
    ig.read.return_value = MagicMock(range_max=2900, od_max=2900)
    base = Path(tempfile.mkdtemp(prefix="zw-apu-"))
    p = ProfilesPanel(
        zen,
        ig,
        base=base,
        snapshot_rows=lambda: [],
        is_tuning=lambda: False,
        async_io=False,
        directory=base / "profiles",
    )
    p.resize(900, 800)
    p.show()
    QApplication.processEvents()
    p._duplicate_stock()  # an editable profile
    QApplication.processEvents()
    return p


def _type(p, text):
    sp = p._spins["apu_slow"]
    sp.set_opt(None)
    sp.setFocus()
    QApplication.processEvents()
    assert sp.lineEdit().text() == "Not set"
    QTest.keyClicks(sp.lineEdit(), text)
    QApplication.processEvents()
    return sp


def test_typing_into_apu_slow_not_set(panel):
    sp = _type(panel, "25")
    assert sp.value() == 25 and sp.lineEdit().text() == "25 W"
    sp.clearFocus()
    QApplication.processEvents()
    assert panel._dirty and sp.opt() == 25


def test_typing_after_a_collapsed_section_is_expanded_and_after_selecting_a_profile(panel, monkeypatch):
    monkeypatch.setattr("corecycler.gui.profiles_panel._confirm_unsaved", lambda *_a: "discard")
    for sec in panel._sections.values():
        sec.toggle.setChecked(True)
        sec.toggle.setChecked(False)
        sec.toggle.setChecked(True)
    for i in range(panel._list.count()):
        panel._list.setCurrentIndex(i)
        QApplication.processEvents()
        if panel._is_stock():
            continue
        assert _type(panel, "40").value() == 40


def test_stock_is_read_only_and_says_so(panel):
    panel._list.setCurrentIndex(0)
    assert panel._is_stock() and not panel._spins["apu_slow"].isEnabled()
    assert "read-only" in panel._editor_box.title()
    sp = _type_disabled(panel)
    assert sp.opt() is None or sp.opt() == panel._spins["apu_slow"].opt()
    panel._list.setCurrentIndex(1)
    assert "read-only" not in panel._editor_box.title()


def _type_disabled(p):
    sp = p._spins["apu_slow"]
    before = sp.value()
    QTest.keyClicks(sp.lineEdit(), "25", Qt.KeyboardModifier.NoModifier)
    assert sp.value() == before
    return sp
