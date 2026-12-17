"""Compact rows, bar length and custom labels of the floating monitor widget."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication

from corecycler.vendor.corex.ui import overlay as ov
from corecycler.vendor.corex.ui.widgeteditor import WidgetEditor


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _art(app, **style):
    art = ov.Art(ov.normalize_style(style))
    art.entries = [
        ov.Entry("a", "CPU package temperature", "65 C"),
        ov.Entry("b", "Fan", "40 %", pct=40.0),
    ]
    return art


def test_style_round_trip():
    assert ov.normalize_style({})["compact"] is False
    assert ov.normalize_style({"compact": True})["compact"] is True
    assert ov.normalize_style({"compact": "yes"})["compact"] is False
    s = ov.normalize_style({"compact": True, "bar_len": "L"})
    assert ov.normalize_style(s) == s
    assert ov.normalize_style({"bar_len": "XL"})["bar_len"] == "M"
    assert ov.normalize_style({"bar_len": 3})["bar_len"] == "M"


def test_label_normalised():
    it = ov.normalize_style({"items": {"a": {"label": "  " + "x" * 40}}})["items"]["a"]
    assert it["label"] == "x" * 24
    assert ov.normalize_style({"items": {"a": {"label": 5}}})["items"]["a"]["label"] == ""


def test_compact_narrows_short_name_row(app):
    off, on = _art(app), _art(app, compact=True)
    off.entries[1].name = on.entries[1].name = "Fan"
    r_off, _ = off.layout()
    r_on, _ = on.layout()
    assert r_on["b"].width() < r_off["b"].width()
    # value starts right after the row's own name
    s = 1.0
    h = r_on["b"].height()
    expect = h + 4 * s + on._own_name_w(on.entries[1]) + 6 * s
    assert expect < h + 4 * s + off._columns()[0] + 12 * s
    assert r_on["b"].width() == pytest.approx(expect + on._columns()[1] + 10 * s + 46 * s)


def test_off_matches_classic_geometry(app):
    art = _art(app)
    name_w, val_w = art._columns()
    r, _ = art.layout()
    h = r["b"].height()
    assert r["b"].width() == pytest.approx(h + 6 + name_w + 12 + val_w + 10 + 46)
    assert r["a"].width() == pytest.approx(h + 6 + name_w + 12 + val_w)


def test_fit_width_follows_widest_row(app):
    art = _art(app, compact=True)
    rects, size = art.layout()
    assert size.width() >= max(r.right() for r in rects.values())


def test_bar_len_and_label(app):
    base = _art(app).layout()[0]["b"].width()
    assert _art(app, bar_len="L").layout()[0]["b"].width() == pytest.approx(base + 24)
    assert _art(app, bar_len="S").layout()[0]["b"].width() == pytest.approx(base - 22)
    art = _art(app, items={"a": {"label": "CPU"}})
    assert art._label(art.entries[0]) == "CPU"
    assert art._label(art.entries[1]) == "Fan"
    assert art._own_name_w(art.entries[0]) < _art(app)._own_name_w(art.entries[0])


def test_editor_controls(app):
    o = ov.Overlay(ov.normalize_style({}))
    o.art.entries = _art(app).entries
    o.relayout()
    ed = WidgetEditor(o)
    ed.compact.setChecked(True)
    assert o.art.style["compact"] is True
    ed.compact.setChecked(False)
    assert o.art.style["compact"] is False
    ed.bar_len.setCurrentIndex(ed.bar_len.findData("L"))
    assert o.art.style["bar_len"] == "L"
    ed.canvas.select("a")
    ed.label_edit.textEdited.emit(" CPU ")
    assert o.art.style["items"]["a"]["label"] == "CPU"
