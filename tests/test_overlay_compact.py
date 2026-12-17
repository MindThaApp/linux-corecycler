"""Compact rows, bar length and custom labels of the floating monitor widget."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication

from corecycler.vendor.corex.ui import overlay as ov
from corecycler.vendor.corex.ui.widgeteditor import PAD, WidgetEditor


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


def _canvas(app):
    o = ov.Overlay(
        ov.normalize_style(
            {
                "layout": "free",
                "snap": False,
                "title": False,
                "items": {
                    "a": {"x": 20, "y": 20},
                    "b": {"x": 200, "y": 20},
                    "c": {"x": 20, "y": 80},
                    "d": {"x": 200, "y": 80},
                },
            }
        )
    )
    o.art.entries = [ov.Entry(k, "Name " + k, "1 C") for k in "abcd"]
    o.relayout()
    ed = WidgetEditor(o)
    return ed.canvas, QPointF


def _ev(canvas, kind, pos, mods=Qt.KeyboardModifier.NoModifier):
    typ = {
        "press": QEvent.Type.MouseButtonPress,
        "move": QEvent.Type.MouseMove,
        "release": QEvent.Type.MouseButtonRelease,
    }[kind]
    btn = Qt.MouseButton.LeftButton
    ev = QMouseEvent(typ, pos, pos, btn, btn if kind != "release" else Qt.MouseButton.NoButton, mods)
    {"press": canvas.mousePressEvent, "move": canvas.mouseMoveEvent, "release": canvas.mouseReleaseEvent}[kind](ev)


def _centre(canvas, key, QPointF):
    return canvas._rects[key].center() + QPointF(PAD, PAD)


def test_shift_click_row_then_column(app):
    c, P = _canvas(app)
    sh = Qt.KeyboardModifier.ShiftModifier
    _ev(c, "press", _centre(c, "a", P), sh)
    _ev(c, "release", _centre(c, "a", P), sh)
    assert sorted(c.chosen) == ["a", "b"]
    _ev(c, "press", _centre(c, "a", P), sh)
    _ev(c, "release", _centre(c, "a", P), sh)
    assert sorted(c.chosen) == ["a", "c"]
    _ev(c, "press", _centre(c, "d", P), sh | Qt.KeyboardModifier.AltModifier)
    _ev(c, "release", _centre(c, "d", P), sh)
    assert sorted(c.chosen) == ["b", "d"]


def test_ctrl_click_toggles_and_esc_clears(app):
    c, P = _canvas(app)
    ct = Qt.KeyboardModifier.ControlModifier
    for k in "ac":
        _ev(c, "press", _centre(c, k, P), ct)
        _ev(c, "release", _centre(c, k, P), ct)
    assert sorted(c.chosen) == ["a", "c"]
    _ev(c, "press", _centre(c, "a", P), ct)
    _ev(c, "release", _centre(c, "a", P), ct)
    assert c.chosen == ["c"]
    c.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
    assert c.chosen == []


def test_rubber_band_diagonal_and_group_drag(app):
    c, P = _canvas(app)
    start = P(PAD + 5, PAD + 5)
    end = c._rects["b"].bottomRight() + P(PAD + 3, PAD + 3)
    _ev(c, "press", start)
    _ev(c, "move", end)
    _ev(c, "release", end)
    assert sorted(c.chosen) == ["a", "b"]  # the box reaches the first row only
    x0 = c.art.opts("a")["x"], c.art.opts("b")["x"]
    p0 = _centre(c, "a", P)
    _ev(c, "press", p0)
    _ev(c, "move", p0 + P(30, 0))
    _ev(c, "release", p0 + P(30, 0))
    da, db = c.art.opts("a")["x"] - x0[0], c.art.opts("b")["x"] - x0[1]
    assert da == db and da > 0  # moved together (edges may stick to guides)
    assert c.art.opts("d")["x"] - c.art.opts("c")["x"] == 180  # unselected items kept their spacing


def test_options_apply_to_whole_selection(app):
    c, P = _canvas(app)
    ed = c.parent()
    while ed is not None and not isinstance(ed, WidgetEditor):
        ed = ed.parent()
    c.set_chosen(["a", "b"])
    ed.show_bar.setChecked(False)
    ed.label_edit.textEdited.emit("Q")
    assert c.art.opts("a")["bar"] is False and c.art.opts("b")["bar"] is False
    assert c.art.opts("a")["label"] == c.art.opts("b")["label"] == "Q"
    assert c.art.opts("c")["label"] == ""


def test_compact_value_uses_own_width(app):
    art = _art(app, compact=True)
    art.entries = [ov.Entry("a", "Name", "1 C"), ov.Entry("b", "Name", "1234567 MHz")]
    wa, wb = art._own_val_w(art.entries[0]), art._own_val_w(art.entries[1])
    assert wa < wb
    r, _ = art.layout()
    h = r["a"].height()
    assert r["a"].width() == pytest.approx(h + 4 + art._own_name_w(art.entries[0]) + 6 + wa)
    assert r["b"].width() - r["a"].width() == pytest.approx(wb - wa)
