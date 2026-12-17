"""Free placement of the floating monitor widget (flag, style round trip, keep-visible clamp)."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

from corecycler.vendor.corex.ui import overlay as ov

BYPASS = Qt.WindowType.X11BypassWindowManagerHint


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def xcb(monkeypatch):
    monkeypatch.setattr(QGuiApplication, "platformName", staticmethod(lambda: "xcb"))


def test_default_is_on_and_round_trips():
    assert ov.normalize_style({})["free_placement"] is True
    assert ov.normalize_style({"free_placement": False})["free_placement"] is False
    assert ov.normalize_style({"free_placement": "x"})["free_placement"] is True
    s = ov.normalize_style({"free_placement": False})
    assert ov.normalize_style(s) == s


def test_flag_follows_style_key(app, xcb):
    o = ov.Overlay(ov.normalize_style({}))
    assert o.windowFlags() & BYPASS
    o.set_free_placement(False)
    assert not o.windowFlags() & BYPASS
    assert o.art.style["free_placement"] is False
    o.set_free_placement(True)
    assert o.windowFlags() & BYPASS


def test_flag_and_position_survive_while_shown(app, xcb):
    o = ov.Overlay(ov.normalize_style({"free_placement": False}))
    o.move(40, 50)
    o.show()
    o.set_free_placement(True)
    assert o.isVisible() and o.windowFlags() & BYPASS
    assert (o.x(), o.y()) == (40, 50)
    o.close()


def test_no_bypass_off_x11_or_when_off(app):
    o = ov.Overlay(ov.normalize_style({}))  # offscreen platform: not xcb
    assert not o.windowFlags() & BYPASS
    assert ov.Overlay(ov.normalize_style({"free_placement": False})).windowFlags() & BYPASS == Qt.WindowType(0)


def test_clamp_keeps_24px_and_ignores_work_area():
    screen = [QRect(0, 0, 1920, 1080)]
    size = QSize(200, 100)
    assert ov.clamp_visible(QPoint(-50, -30), size, screen) == QPoint(-50, -30)  # over top-left edges
    assert ov.clamp_visible(QPoint(100, 0), size, screen) == QPoint(100, 0)  # over the top bar
    assert ov.clamp_visible(QPoint(-500, 10), size, screen) == QPoint(24 - 200, 10)
    assert ov.clamp_visible(QPoint(5000, 5000), size, screen) == QPoint(1920 - 24, 1080 - 24)
    two = [QRect(0, 0, 1920, 1080), QRect(1920, 0, 1920, 1080)]
    assert ov.clamp_visible(QPoint(2500, 300), size, two) == QPoint(2500, 300)
