"""Select and copy text and tables anywhere in the app.

One app-wide event filter, installed once in main().

Item views (tables, trees, lists) get block selection (drag, Shift+click,
Ctrl+click, header click), Ctrl+C as tab-separated text plus HTML, and a
right-click menu: Copy, Copy with headers, Select all.

A view whose selection drives app behaviour keeps its selection mode and only
gains Ctrl+C and the menu for its current row. Such views must opt out with the
property ``copyable_keep_selection=True``; that is the reliable way. As a
safety net a view also counts as such when its selection mode or behaviour
differs from the Qt default, it has a selection or current-item connection, or
it uses drag and drop. A view whose mode was set explicitly to the default
value cannot be told apart, so it needs the property.

Labels become selectable by mouse and keyboard (Qt's own menu offers Copy).
The status bar gets a right-click "Copy status".
"""

from __future__ import annotations

import html

from PySide6.QtCore import QEvent, QMimeData, QModelIndex, QObject, QPoint, Qt
from PySide6.QtGui import QContextMenuEvent, QGuiApplication, QKeyEvent, QKeySequence
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFileDialog,
    QLabel,
    QListView,
    QListWidget,
    QMenu,
    QStatusBar,
    QTableView,
    QTableWidget,
    QTreeView,
    QTreeWidget,
    QWidget,
)

KEEP_PROPERTY = "copyable_keep_selection"
_MODE_PROPERTY = "_copyable_mode"  # "full" or "copy_only"
_LABEL_PROPERTY = "_copyable_label_done"

_SELECTION_SIGNAL_PREFIXES = ("selectionChanged", "itemSelectionChanged", "current")
_BASES = (
    QTableWidget,
    QTableView,
    QTreeWidget,
    QTreeView,
    QListWidget,
    QListView,
)

_baselines: dict[type, tuple[QAbstractItemView.SelectionMode, int]] = {}


def _selection_receivers(obj: QObject | None) -> int:
    """Count connections on the selection and current-item signals of obj."""
    if obj is None:
        return 0
    meta = obj.metaObject()
    total = 0
    for i in range(meta.methodCount()):
        method = meta.method(i)
        if method.methodType() != method.MethodType.Signal:
            continue
        name = bytes(method.name()).decode()
        if name.startswith(_SELECTION_SIGNAL_PREFIXES):
            total += obj.receivers("2" + bytes(method.methodSignature()).decode())
    return total


def _view_receivers(view: QAbstractItemView) -> int:
    return _selection_receivers(view) + _selection_receivers(view.selectionModel())


def _measure_baselines() -> None:
    """Measure pristine views once, before the filter is installed."""
    from PySide6.QtGui import QStandardItemModel

    for base in _BASES:
        fresh = base()
        if fresh.model() is None:
            fresh.setModel(QStandardItemModel(fresh))
        _baselines[base] = (fresh.selectionMode(), _view_receivers(fresh))
        fresh.deleteLater()


def _baseline(view: QAbstractItemView) -> tuple[QAbstractItemView.SelectionMode, int]:
    """Default selection mode and internal receiver count of a pristine view."""
    if not _baselines:
        _measure_baselines()
    return _baselines[next(b for b in _BASES if isinstance(view, b))]


def _skip_view(view: QAbstractItemView) -> bool:
    if not isinstance(view, _BASES):  # headers and other custom views
        return True
    if view.windowType() == Qt.WindowType.Popup:
        return True
    parent = view.parentWidget()
    if isinstance(view.parent(), QComboBox) or isinstance(parent and parent.parentWidget(), QComboBox):
        return True
    return isinstance(view.window(), QFileDialog)


def _keeps_selection(view: QAbstractItemView) -> bool:
    if view.property(KEEP_PROPERTY):
        return True
    if view.dragDropMode() != QAbstractItemView.DragDropMode.NoDragDrop:
        return True
    default_mode, default_receivers = _baseline(view)
    if view.selectionBehavior() != QAbstractItemView.SelectionBehavior.SelectItems:
        return True  # the app chose row selection on purpose
    mode = view.selectionMode()
    if mode not in (default_mode, QAbstractItemView.SelectionMode.NoSelection):
        return True
    return _view_receivers(view) > default_receivers


def apply_to_view(view: QAbstractItemView) -> str | None:
    """Prepare one item view. Returns "full", "copy_only" or None (skipped)."""
    if view.property(_MODE_PROPERTY):
        return str(view.property(_MODE_PROPERTY))
    if _skip_view(view):
        return None
    if _keeps_selection(view):
        mode = "copy_only"
    else:
        mode = "full"
        view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        if isinstance(view, QTableView):
            view.horizontalHeader().setSectionsClickable(True)
            view.verticalHeader().setSectionsClickable(True)
    view.setProperty(_MODE_PROPERTY, mode)
    return mode


# ---- copy -----------------------------------------------------------------


def _path(index: QModelIndex) -> tuple[int, ...]:
    out = []
    while index.isValid():
        out.append(index.row())
        index = index.parent()
    return tuple(reversed(out))


def _cell_text(view: QAbstractItemView, index: QModelIndex) -> str:
    text = index.data(Qt.ItemDataRole.DisplayRole)
    if text in (None, ""):
        widget = view.indexWidget(index)
        if isinstance(widget, QLabel):
            return widget.text()
        text = widget.text() if widget is not None and hasattr(widget, "text") else ""
    return "" if text is None else str(text).replace("\t", " ").replace("\r\n", "\n")


def _col_hidden(view: QAbstractItemView, col: int) -> bool:
    return isinstance(view, QTableView | QTreeView) and view.isColumnHidden(col)


def _header_text(view: QAbstractItemView, col: int) -> str:
    model = view.model()
    text = model.headerData(col, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole)
    return "" if text is None else str(text)


def selection_grid(view: QAbstractItemView, with_headers: bool | None = None) -> list[list[str]]:
    """Cells of the selection (or the current row when the view keeps its selection).

    Headers are the first row when with_headers is True, or when None and every
    copied column is selected from top to bottom.
    """
    model = view.model()
    sel = view.selectionModel()
    if model is None or sel is None:
        return []
    indexes = [i for i in sel.selectedIndexes() if not _col_hidden(view, i.column())]
    whole_columns = False
    if not indexes and view.currentIndex().isValid():
        cur = view.currentIndex()
        parent = cur.parent()
        indexes = [
            model.index(cur.row(), c, parent) for c in range(model.columnCount(parent)) if not _col_hidden(view, c)
        ]
    elif indexes:
        selected_cols = {i.column() for i in sel.selectedColumns()}
        used_cols = {i.column() for i in indexes}
        whole_columns = bool(used_cols) and used_cols <= selected_cols
    if not indexes:
        return []
    rows = sorted({_path(i) for i in indexes})
    cols = sorted({i.column() for i in indexes})
    cells = {(_path(i), i.column()): _cell_text(view, i) for i in indexes}
    grid = [[cells.get((r, c), "") for c in cols] for r in rows]
    if with_headers is None:
        with_headers = whole_columns
    if with_headers:
        grid.insert(0, [_header_text(view, c) for c in cols])
    return grid


def _mime(grid: list[list[str]]) -> QMimeData:
    mime = QMimeData()
    mime.setText("\n".join("\t".join(row) for row in grid))
    body = "".join("<tr>" + "".join(f"<td>{html.escape(c)}</td>" for c in row) + "</tr>" for row in grid)
    mime.setHtml(f"<table>{body}</table>")
    return mime


def copy_selection(view: QAbstractItemView, with_headers: bool | None = None) -> bool:
    grid = selection_grid(view, with_headers)
    if not grid:
        return False
    QGuiApplication.clipboard().setMimeData(_mime(grid))
    return True


def copy_status(bar: QStatusBar) -> bool:
    text = bar.currentMessage()
    if not text:
        return False
    QGuiApplication.clipboard().setText(text)
    return True


# ---- menus ----------------------------------------------------------------


def _view_menu(view: QAbstractItemView, parent: QWidget) -> QMenu:
    menu = QMenu(parent)
    has_data = bool(selection_grid(view))
    menu.addAction("Copy", lambda: copy_selection(view)).setEnabled(has_data)
    menu.addAction("Copy with headers", lambda: copy_selection(view, True)).setEnabled(has_data)
    select_all = menu.addAction("Select all", view.selectAll)
    select_all.setEnabled(
        view.property(_MODE_PROPERTY) == "full" and view.selectionMode() != QAbstractItemView.SelectionMode.NoSelection
    )
    return menu


def _owning_view(obj: QObject) -> QAbstractItemView | None:
    parent = obj.parent()
    if isinstance(obj, QWidget) and isinstance(parent, QAbstractItemView) and obj is parent.viewport():
        return parent
    return obj if isinstance(obj, QAbstractItemView) else None


def _selectable_label(label: QLabel) -> bool:
    if label.property(_LABEL_PROPERTY) is not None:
        return False
    if label.textInteractionFlags() not in (
        Qt.TextInteractionFlag.NoTextInteraction,
        Qt.TextInteractionFlag.LinksAccessibleByMouse,  # Qt's default for text
    ):
        return False
    # An empty label counts: status labels start empty and get their message later.
    if not label.pixmap().isNull() or label.movie() is not None:
        return False
    if label.buddy() is not None or label.openExternalLinks() or "<a " in label.text().lower():
        return False
    if type(label).mousePressEvent is not QLabel.mousePressEvent:
        return False
    if label.contextMenuPolicy() not in (
        Qt.ContextMenuPolicy.DefaultContextMenu,
        Qt.ContextMenuPolicy.NoContextMenu,
    ):
        return False
    window = label.window()
    if isinstance(window, QMenu) or type(window).__module__.endswith(".overlay"):
        return False
    parent = label.parentWidget()
    while parent is not None:
        if isinstance(parent, QAbstractItemView | QAbstractButton | QMenu):
            return False
        if type(parent).__module__.endswith(".overlay"):
            return False
        parent = parent.parentWidget()
    return True


def make_label_selectable(label: QLabel) -> bool:
    ok = _selectable_label(label)
    label.setProperty(_LABEL_PROPERTY, ok)
    if not ok:
        return False
    label.setTextInteractionFlags(
        Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
    )
    label.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
    if label.contextMenuPolicy() == Qt.ContextMenuPolicy.NoContextMenu:
        label.setContextMenuPolicy(Qt.ContextMenuPolicy.DefaultContextMenu)
    return True


# ---- the filter -----------------------------------------------------------


class CopyableFilter(QObject):
    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 (Qt override)
        try:
            kind = event.type()
        except (SystemError, ValueError):  # event type outside Qt's enum
            return False
        if kind in (QEvent.Type.Polish, QEvent.Type.Show):
            if isinstance(obj, QAbstractItemView):
                apply_to_view(obj)
            elif isinstance(obj, QLabel) and obj.property(_LABEL_PROPERTY) is None:
                make_label_selectable(obj)
            return False
        if kind == QEvent.Type.KeyPress:
            if isinstance(obj, QAbstractItemView) and obj.property(_MODE_PROPERTY):
                assert isinstance(event, QKeyEvent)
                if event.matches(QKeySequence.StandardKey.Copy):
                    return copy_selection(obj)
            return False
        if kind == QEvent.Type.ContextMenu:
            assert isinstance(event, QContextMenuEvent)
            if isinstance(obj, QStatusBar):
                return self._status_menu(obj, event.globalPos())
            view = _owning_view(obj)
            if (
                view is not None
                and view.property(_MODE_PROPERTY)
                and view.contextMenuPolicy() == Qt.ContextMenuPolicy.DefaultContextMenu
            ):
                return self._show_view_menu(view, event)
        return False

    def _show_view_menu(self, view: QAbstractItemView, event: QContextMenuEvent) -> bool:
        index = view.indexAt(view.viewport().mapFromGlobal(event.globalPos()))
        sel = view.selectionModel()
        if (
            view.property(_MODE_PROPERTY) == "full"
            and index.isValid()
            and sel is not None
            and not sel.isSelected(index)
        ):
            view.setCurrentIndex(index)
        _view_menu(view, view).exec(event.globalPos())
        return True

    def _status_menu(self, bar: QStatusBar, pos: QPoint) -> bool:
        menu = QMenu(bar)
        menu.addAction("Copy status", lambda: copy_status(bar)).setEnabled(bool(bar.currentMessage()))
        menu.exec(pos)
        return True


def install(app: QApplication) -> CopyableFilter:
    """Install the filter app-wide; keep the returned object alive."""
    _measure_baselines()
    flt = CopyableFilter(app)
    app.installEventFilter(flt)
    return flt
