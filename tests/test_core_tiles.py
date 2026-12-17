"""Core tile grid: values, tooltips, reflow."""

from __future__ import annotations

import sys as _sys

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtWidgets import QApplication

from corecycler.gui.widgets.core_tiles import CoreTileData, CoreTileGrid
from corecycler.tuner.state import TunerPhase

_app = QApplication.instance() or QApplication([])


def _items(n=16):
    return [
        CoreTileData(c, TunerPhase.CONFIRMED, -20 - c, -60, 30, "user edit -5 (untested)" if c == 3 else "")
        for c in range(n)
    ]


def test_values_and_notes():
    g = CoreTileGrid()
    spins = g.set_tiles(_items())
    assert len(spins) == 16 and spins[2].value() == -22
    tiles = g.tiles()
    assert tiles[5].proven_label.text() == "-25" and tiles[5].title.text() == "Core 5"
    assert "untested" in tiles[3].toolTip() and tiles[3].note_marker.isVisibleTo(tiles[3])
    assert not tiles[0].note_marker.isVisibleTo(tiles[0])
    assert tiles[0].note == ""


def test_edit_reads_back():
    g = CoreTileGrid()
    spins = g.set_tiles(_items(4))
    spins[1].setValue(-5)
    assert spins[1].value() == -5 and spins[0].value() == -20


def test_reflow_columns():
    g = CoreTileGrid()
    g.set_tiles(_items())
    g.show()
    g.resize(1300, 300)
    assert g.columns() == 8
    g.resize(700, 300)
    wide = g.columns()
    g.resize(330, 300)
    assert g.columns() < wide and g.columns() == 2
    assert CoreTileGrid.columns_for_width(10, 16) == 1
    assert CoreTileGrid.columns_for_width(5000, 3) == 3
