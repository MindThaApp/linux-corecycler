"""Small QPainter charts that replace pyqtgraph (not vendored): a sparkline and a time plot."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QFrame, QSizePolicy, QWidget

from corecycler.vendor.corex.core.model import Kind
from corecycler.vendor.corex.ui import theme


def y_range(series: list[list[float]], kind: str) -> tuple[float, float]:
    """Vertical span of a sparkline: percentages fill 0-100, temperatures hug their data, the rest start at 0."""
    top = max((max(v) for v in series if v), default=0.0)
    if kind in (Kind.LOAD, Kind.FAN_PCT):
        return 0.0, 100.0
    if kind == Kind.TEMP:
        lo = min((min(v) for v in series if v), default=0.0)
        return max(0.0, lo - 5), max(lo + 10, top + 5)
    return 0.0, max(top * 1.15, 1e-9)


class Sparkline(QWidget):
    """The last values of one or two readings as lines; the first is filled underneath."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(70)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._colors: list[str] = []
        self._series: list[list[float]] = []
        self._range = (0.0, 1.0)

    def set_series(self, colors: list[str]) -> None:
        self._colors = list(colors)
        self._series = [[] for _ in colors]
        self.update()

    def update_data(self, series: list[list[float]], kind: str) -> None:
        self._series = [list(v) for v in series]
        self._range = y_range(self._series, kind)
        self._span = max(60, max((len(v) for v in self._series), default=0))
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        lo, hi = self._range
        span = getattr(self, "_span", 60)
        rng = max(hi - lo, 1e-9)
        for i, (values, color) in enumerate(zip(self._series, self._colors)):
            if not values:
                continue
            pts = [QPointF(w * k / max(span - 1, 1), h - 2 - (h - 4) * (v - lo) / rng) for k, v in enumerate(values)]
            path = QPainterPath(pts[0])
            for pt in pts[1:]:
                path.lineTo(pt)
            if i == 0:
                fill = QPainterPath(path)
                fill.lineTo(pts[-1].x(), h)
                fill.lineTo(pts[0].x(), h)
                fill.closeSubpath()
                p.fillPath(fill, theme.qcolor(color, 45))
            p.setPen(QPen(QColor(color), 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.drawPath(path)


def nice_ticks(lo: float, hi: float, count: int = 5) -> list[float]:
    """Round tick values covering [lo, hi]."""
    span = max(hi - lo, 1e-9)
    raw = span / max(count, 1)
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    first = math.ceil(lo / step) * step
    out, v = [], first
    while v <= hi + step * 1e-6:
        out.append(round(v, 10))
        v += step
    return out


class TimePlot(QFrame):
    """Lines over wall-clock time with a grid, axis labels and a legend (the history dialog)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(240)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._lines: list[tuple[list[float], list[float], str, float, str]] = []
        self._unit = ""
        self._x = (0.0, 1.0)

    def clear(self) -> None:
        self._lines = []
        self.update()

    def add_line(self, xs: list[float], ys: list[float], color: str, width: float, name: str) -> None:
        """NaN values break the line (no recording in between)."""
        self._lines.append((xs, ys, color, width, name))
        self.update()

    def set_unit(self, unit: str) -> None:
        self._unit = unit

    def set_x_range(self, lo: float, hi: float) -> None:
        self._x = (lo, hi)
        self.update()

    def _y_span(self) -> tuple[float, float]:
        vals = [y for _, ys, *_ in self._lines for y in ys if not math.isnan(y)]
        if not vals:
            return 0.0, 1.0
        lo, hi = 0.0, max(vals)
        return lo, (hi * 1.08 if hi > 0 else 1.0)

    @staticmethod
    def _x_label(t: float, span: float) -> str:
        fmt = "%H:%M" if span <= 2 * 86400 else "%d %b"
        return time.strftime(fmt, time.localtime(t))

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(theme.PANEL))
        left, right, top, bottom = 56, 14, 12, 26
        plot = QRectF(left, top, max(self.width() - left - right, 10), max(self.height() - top - bottom, 10))
        x0, x1 = self._x
        y0, y1 = self._y_span()
        font = QFont(self.font())
        font.setPointSizeF(max(font.pointSizeF() - 1, 7))
        p.setFont(font)
        grid = QColor(theme.MUTED)
        grid.setAlpha(45)
        for v in nice_ticks(y0, y1):
            y = plot.bottom() - plot.height() * (v - y0) / (y1 - y0)
            p.setPen(grid)
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            p.setPen(QColor(theme.MUTED))
            p.drawText(QRectF(0, y - 9, left - 6, 18), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                       f"{v:g}")
        for t in nice_ticks(x0, x1, 6):
            x = plot.left() + plot.width() * (t - x0) / max(x1 - x0, 1e-9)
            p.setPen(grid)
            p.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            p.setPen(QColor(theme.MUTED))
            p.drawText(QRectF(x - 40, plot.bottom() + 4, 80, 18), Qt.AlignmentFlag.AlignHCenter,
                       self._x_label(t, x1 - x0))
        p.setPen(QColor(theme.BORDER))
        p.drawRect(plot)
        p.save()
        p.setClipRect(plot)
        for xs, ys, color, width, _name in self._lines:
            path, pen_down = QPainterPath(), False
            for x, y in zip(xs, ys):
                if math.isnan(y):
                    pen_down = False
                    continue
                pt = QPointF(plot.left() + plot.width() * (x - x0) / max(x1 - x0, 1e-9),
                             plot.bottom() - plot.height() * (y - y0) / (y1 - y0))
                if pen_down:
                    path.lineTo(pt)
                else:
                    path.moveTo(pt)
                    pen_down = True
            p.setPen(QPen(QColor(color), width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawPath(path)
        p.restore()
        # legend
        ly = plot.top() + 8
        for _xs, _ys, color, width, name in self._lines:
            p.setPen(QPen(QColor(color), max(width, 2)))
            p.drawLine(QPointF(plot.left() + 10, ly + 7), QPointF(plot.left() + 28, ly + 7))
            p.setPen(QColor(theme.MUTED))
            p.drawText(QPointF(plot.left() + 34, ly + 12), name)
            ly += 16
        if self._unit:
            p.setPen(QColor(theme.MUTED))
            p.drawText(QPointF(6, plot.top() + 4), self._unit)
