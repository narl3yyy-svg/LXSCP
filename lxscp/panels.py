"""The local and remote file panels of the commander-style main window."""

from __future__ import annotations

import dataclasses
import json
import os
import threading
import time
from typing import Callable, List, Optional

from PyQt6.QtCore import (
    QCoreApplication,
    QEvent,
    QItemSelectionModel,
    QMimeData,
    QMimeDatabase,
    QPoint,
    QSize,
    Qt,
    QTimer,
    QUrl,
    pyqtSignal,
)
from PyQt6.QtGui import QBrush, QColor, QIcon, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMessageBox,
    QStackedWidget,
    QStyle,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lxscp.core import (
    FileEntry,
    RemoteSession,
    format_permissions,
    format_size,
    format_timestamp,
    list_local,
    normalize_remote_path,
    remote_join,
    remote_parent,
)
from lxscp.dialogs import Worker
from lxscp.preview import (
    THUMBNAIL_LIMIT,
    ImageLoader,
    cache_thumbnail,
    cached_thumbnail,
    is_image,
    thumbnail_key,
)

# Background listings that are still running, kept alive even if their panel is gone.
_RUNNING: set = set()

# Called with (entries, None) on success or (None, error) on failure.
ListingDone = Callable[[Optional[List[FileEntry]], Optional[BaseException]], None]

MIME_TYPE = "application/x-lxscp-paths"
COLUMNS = ["Name", "Size", "Type", "Changed", "Rights", "Owner", "Compare"]
COMPARE_COLUMN = 6
DETAILS, ICONS = "details", "icons"
HISTORY_LIMIT = 100  # folders remembered for Back

# Comparison results as seen from one panel: (text, background colour). The text means the
# colour is never the only cue.
_MARKS = {
    "only_here": ("＋ Only here", QColor(70, 130, 255, 70)),
    "newer_here": ("▲ Newer here", QColor(40, 180, 70, 70)),
    "older_here": ("▼ Older here", QColor(240, 160, 0, 80)),
    "size_differs": ("≠ Size differs", QColor(230, 60, 60, 70)),
    "differs_inside": ("… Differs inside", QColor(160, 160, 160, 70)),
    "type_differs": ("≠ File vs folder", QColor(230, 60, 60, 70)),
}


def mark_for(kind: str, side: str) -> str:
    """Translate a sync.compare_trees kind into a mark key from this panel's point of view."""
    here, there = ("local", "remote") if side == "local" else ("remote", "local")
    return {
        f"only_{here}": "only_here",
        f"{here}_newer": "newer_here",
        f"{there}_newer": "older_here",
        "size_differs": "size_differs",
        "differs_inside": "differs_inside",
        "type_differs": "type_differs",
    }.get(kind, "")


class EntryItem(QTreeWidgetItem):
    def __init__(self, entry: FileEntry, is_parent: bool = False):
        self.entry = entry
        self.is_parent = is_parent
        self.has_thumbnail = False
        if is_parent:
            super().__init__(["..", "", "Parent directory", "", "", "", ""])
        else:
            super().__init__([
                entry.name,
                "" if entry.is_dir else format_size(entry.size),
                entry.type_name,
                format_timestamp(entry.mtime),
                format_permissions(entry.mode),
                entry.owner,
                "",
            ])
            self.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def _key(self, column: int):
        e = self.entry
        if column == 1:
            return e.size
        if column == 2:
            return e.type_name.casefold()
        if column == 3:
            return e.mtime
        if column == 4:
            return e.mode & 0o7777
        if column == 5:
            return e.owner.casefold()
        if column == COMPARE_COLUMN:
            return self.text(COMPARE_COLUMN)
        return e.name.casefold()

    def __lt__(self, other: "EntryItem") -> bool:
        tree = self.treeWidget()
        column = tree.sortColumn() if tree else 0
        ascending = tree is None or tree.header().sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
        # ".." always on top, then folders, then files - in either sort order.
        if self.is_parent != other.is_parent:
            return ascending if self.is_parent else not ascending
        if self.entry.is_dir != other.entry.is_dir:
            return ascending if self.entry.is_dir else not ascending
        a, b = self._key(column), other._key(column)
        if a != b:
            return a < b
        return self.entry.name < other.entry.name


class _ListBehaviour:
    """What both views of a panel share: type-to-filter, Space to preview, and drop handling."""

    side: str

    def _special_key(self, event) -> bool:
        text = event.text()
        modifiers = event.modifiers() & ~Qt.KeyboardModifier.ShiftModifier & ~Qt.KeyboardModifier.KeypadModifier
        if modifiers != Qt.KeyboardModifier.NoModifier:
            return False
        if event.key() == Qt.Key.Key_Space:
            self.preview.emit()
            return True
        if text and text.isprintable() and not text.isspace():
            self.typed.emit(text)
            return True
        return False

    @staticmethod
    def decode(mime: QMimeData):
        """Return (source side, paths) for supported drag data, else (None, [])."""
        if mime.hasFormat(MIME_TYPE):
            try:
                payload = json.loads(bytes(mime.data(MIME_TYPE)).decode())
                return payload["side"], list(payload["paths"])
            except (ValueError, KeyError, TypeError):
                return None, []
        if mime.hasUrls():
            urls = mime.urls()
            if urls and all(u.isLocalFile() for u in urls):
                return "external", [u.toLocalFile() for u in urls]
        return None, []

    def _accepts(self, mime: QMimeData) -> bool:
        side, paths = self.decode(mime)
        if not paths or side is None:
            return False
        if side == "external":
            return self.side == "remote"
        return side != self.side

    def dragEnterEvent(self, event):
        if self._accepts(event.mimeData()):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if self._accepts(event.mimeData()):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dropEvent(self, event):
        side, paths = self.decode(event.mimeData())
        if not self._accepts(event.mimeData()):
            event.ignore()
            return
        target = ""
        item = self._item_at(event.position().toPoint())
        if isinstance(item, EntryItem) and item.entry.is_dir and not item.is_parent:
            target = item.entry.path
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self.files_dropped.emit(paths, "local" if side == "external" else side, target)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self.focused.emit()


class FileTree(_ListBehaviour, QTreeWidget):
    """The Details view: a sortable list with drag & drop between the two panels."""

    files_dropped = pyqtSignal(list, str, str)  # paths, source side, target folder
    focused = pyqtSignal()
    typed = pyqtSignal(str)  # printable text typed while the list has focus (starts the filter)
    preview = pyqtSignal()  # Space

    def __init__(self, side: str, parent=None):
        super().__init__(parent)
        self.side = side
        self.setHeaderLabels(COLUMNS)
        self.setRootIsDecorated(False)
        self.setUniformRowHeights(True)
        self.setAllColumnsShowFocus(True)
        self.setAlternatingRowColors(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSortingEnabled(True)
        self.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.header().setStretchLastSection(False)
        self.setColumnWidth(0, 240)
        self.setColumnWidth(1, 80)
        self.setColumnWidth(2, 110)
        self.setColumnWidth(3, 140)
        self.setColumnWidth(4, 80)
        self.setColumnWidth(5, 80)
        self.setColumnWidth(COMPARE_COLUMN, 130)
        self.setColumnHidden(COMPARE_COLUMN, True)  # shown while comparison marks are on

    def keyPressEvent(self, event):
        if not self._special_key(event):
            super().keyPressEvent(event)

    def _item_at(self, pos):
        return self.itemAt(pos)

    def mimeTypes(self):
        return [MIME_TYPE, "text/uri-list"]

    def mimeData(self, items):
        paths = [i.entry.path for i in items if isinstance(i, EntryItem) and not i.is_parent]
        data = QMimeData()
        data.setData(MIME_TYPE, json.dumps({"side": self.side, "paths": paths}).encode())
        if self.side == "local":
            data.setUrls([QUrl.fromLocalFile(p) for p in paths])
        return data

    def supportedDropActions(self):
        return Qt.DropAction.CopyAction


class IconView(_ListBehaviour, QListView):
    """The Icons view: the same items, selection and sort order as the panel's FileTree, shown
    as a grid of large icons (image thumbnails)."""

    files_dropped = pyqtSignal(list, str, str)
    focused = pyqtSignal()
    typed = pyqtSignal(str)
    preview = pyqtSignal()
    ICON_SIZE = 96

    def __init__(self, tree: FileTree, parent=None):
        super().__init__(parent)
        self.tree = tree
        self.side = tree.side
        self.setModel(tree.model())
        own = self.selectionModel()
        self.setSelectionModel(tree.selectionModel())  # one selection, whichever view is shown
        own.deleteLater()
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setMovement(QListView.Movement.Static)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setLayoutMode(QListView.LayoutMode.Batched)
        self.setBatchSize(1000)
        self.setUniformItemSizes(True)
        self.setWordWrap(True)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.setIconSize(QSize(self.ICON_SIZE, self.ICON_SIZE))
        self.setGridSize(QSize(self.ICON_SIZE + 32, self.ICON_SIZE + 44))
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

    def keyPressEvent(self, event):
        if not self._special_key(event):
            super().keyPressEvent(event)

    def _item_at(self, pos):
        index = self.indexAt(pos)
        return self.tree.itemFromIndex(index) if index.isValid() else None


class FilePanel(QWidget):
    """Base panel: header with path box and buttons, a file list and a footer."""

    activated = pyqtSignal()  # the panel got focus
    file_opened = pyqtSignal(object)  # FileEntry of a double-clicked file
    preview_requested = pyqtSignal(object)  # FileEntry of an image to preview
    context_menu_requested = pyqtSignal(QPoint)  # global position
    view_mode_changed = pyqtSignal(str)  # DETAILS or ICONS, when the user switches

    def __init__(self, side: str, title: str, parent=None):
        super().__init__(parent)
        self.side = side
        self.current_path = ""
        self._icons = {}
        self._ext_icons: dict = {}  # extension -> icon name
        self._mime_db = QMimeDatabase()

        self.title_label = QLabel(title)
        self.path_edit = QLineEdit()
        self.path_edit.returnPressed.connect(self._on_path_entered)

        def tool(icon_name, fallback, tip, slot):
            button = QToolButton()
            button.setIcon(QIcon.fromTheme(icon_name, self.style().standardIcon(fallback)))
            button.setToolTip(tip)
            button.setAutoRaise(True)
            button.clicked.connect(slot)
            return button

        self.up_button = tool("go-up", QStyle.StandardPixmap.SP_FileDialogToParent, "Parent directory (Backspace)", self.go_up)
        self.home_button = tool("go-home", QStyle.StandardPixmap.SP_DirHomeIcon, "Home directory", self.go_home)
        self.refresh_button = tool("view-refresh", QStyle.StandardPixmap.SP_BrowserReload, "Refresh (Ctrl+R)", self.refresh)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.addWidget(self.title_label)
        header.addWidget(self.path_edit, 1)
        header.addWidget(self.up_button)
        header.addWidget(self.home_button)
        header.addWidget(self.refresh_button)

        # Details (a sortable list) or Icons (a grid with image thumbnails); both show the same
        # items and selection, so everything else works the same in either.
        self.details_button = tool("view-list-details", QStyle.StandardPixmap.SP_FileDialogDetailedView,
                                   "Details view", lambda: self.set_view_mode(DETAILS, by_user=True))
        self.icons_button = tool("view-list-icons", QStyle.StandardPixmap.SP_FileDialogListView,
                                 "Icons view (shows image thumbnails)", lambda: self.set_view_mode(ICONS, by_user=True))
        for button in (self.details_button, self.icons_button):
            button.setCheckable(True)
            header.addWidget(button)
        self.details_button.setChecked(True)
        self.view_mode = DETAILS

        self.tree = FileTree(side)
        self.icon_view = IconView(self.tree)
        self.views = QStackedWidget()
        self.views.addWidget(self.tree)
        self.views.addWidget(self.icon_view)
        self.tree.itemActivated.connect(self._on_item_activated)
        self.icon_view.activated.connect(lambda index: self._on_item_activated(self.tree.itemFromIndex(index), 0))
        self.tree.itemSelectionChanged.connect(self._update_footer)
        for view in (self.tree, self.icon_view):
            view.focused.connect(self.activated.emit)
            view.typed.connect(self.start_filter)
            view.preview.connect(self.preview_focused)
            view.customContextMenuRequested.connect(
                lambda pos, v=view: self.context_menu_requested.emit(v.viewport().mapToGlobal(pos)))
            # Backspace like WinSCP; Alt+Up / Ctrl+Up (Cmd+Up on macOS) like file managers and Finder.
            for key in ("Backspace", "Alt+Up", "Ctrl+Up"):
                QShortcut(QKeySequence(key), view,
                          context=Qt.ShortcutContext.WidgetShortcut).activated.connect(self.go_up)
        self.icon_view.files_dropped.connect(self.tree.files_dropped.emit)
        self.path_edit.installEventFilter(self)

        # Thumbnails are loaded for what is on screen (and a screen above and below it), shortly
        # after scrolling or resizing stops.
        self._loader: Optional[ImageLoader] = None
        self._image_items: dict = {}  # path -> EntryItem, for images in the folder
        self._thumb_failed: set = set()
        self._thumb_timer = QTimer(self)
        self._thumb_timer.setSingleShot(True)
        self._thumb_timer.setInterval(60)
        self._thumb_timer.timeout.connect(self._load_visible_thumbnails)
        self.icon_view.verticalScrollBar().valueChanged.connect(self._thumb_timer.start)
        self.icon_view.viewport().installEventFilter(self)
        self.tree.viewport().installEventFilter(self)
        self._back: List[str] = []  # folders to go back to, most recent last
        self._forward: List[str] = []
        # Alt+Left / Alt+Right; Cmd+[ / Cmd+] on macOS.
        for key, slot in ((QKeySequence.StandardKey.Back, self.go_back),
                          (QKeySequence.StandardKey.Forward, self.go_forward)):
            QShortcut(QKeySequence(key), self, context=Qt.ShortcutContext.WidgetWithChildrenShortcut
                      ).activated.connect(slot)

        # Type-to-filter: Ctrl+F, or just start typing in the list. Escape clears it.
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("Filter (Esc to clear)")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.textChanged.connect(self._apply_filter)
        self.filter_edit.setVisible(False)
        self.filter_edit.installEventFilter(self)
        QShortcut(QKeySequence("Ctrl+F"), self, context=Qt.ShortcutContext.WidgetWithChildrenShortcut
                  ).activated.connect(lambda: self.start_filter(""))
        self.show_hidden = True

        self.footer = QLabel("")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.addLayout(header)
        layout.addWidget(self.filter_edit)
        layout.addWidget(self.views, 1)
        layout.addWidget(self.footer)
        self._entries: List[FileEntry] = []  # what is shown (hidden files left out if they are off)
        self._all_entries: List[FileEntry] = []  # everything in the folder
        self._marks: dict = {}  # name -> mark key, for the folder in self._marks_path
        self._marks_path = ""
        self._request = 0  # bumped by every navigation; older listing results are ignored
        self._last_ok = False
        self.loading = False

    def eventFilter(self, obj, event):
        if obj in (self.tree.viewport(), self.icon_view.viewport(), self.path_edit, self.filter_edit) \
                and self._mouse_history_button(event):
            return True
        if obj is self.icon_view.viewport() and event.type() == QEvent.Type.Resize:
            self._thumb_timer.start()
        if obj is self.path_edit and event.type() == event.Type.FocusIn:
            self.activated.emit()
        if obj is self.filter_edit and event.type() == event.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self.clear_filter()
                self.view().setFocus()
                return True
            if event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up, Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.view().setFocus()
                if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    item = self.tree.currentItem()
                    if item is not None and not item.isHidden():
                        self._on_item_activated(item, 0)
                return True
        return super().eventFilter(obj, event)

    # -- views, thumbnails and previews -------------------------------------------

    def view(self) -> QAbstractItemView:
        """The view being shown (Details or Icons)."""
        return self.icon_view if self.view_mode == ICONS else self.tree

    def set_view_mode(self, mode: str, by_user: bool = False) -> None:
        mode = ICONS if mode == ICONS else DETAILS
        self.details_button.setChecked(mode == DETAILS)
        self.icons_button.setChecked(mode == ICONS)
        if mode == self.view_mode:
            return
        had_focus = self.view().hasFocus()
        self.view_mode = mode
        self.views.setCurrentWidget(self.view())
        current = self.tree.currentIndex()
        if current.isValid():
            self.view().scrollTo(current)
        if had_focus:
            self.view().setFocus()
        self._thumb_timer.start()
        if by_user:
            self.view_mode_changed.emit(mode)

    def read_bytes(self, path: str, limit: int) -> bytes:
        """Read a file into memory, for thumbnails and previews (called from a background thread)."""
        raise NotImplementedError

    def image_loader(self) -> ImageLoader:
        if self._loader is None:
            self._loader = ImageLoader(self.read_bytes, self)
            self._loader.thumbnail_ready.connect(self._on_thumbnail)
            self._loader.thumbnail_failed.connect(self._thumb_failed.add)
        return self._loader

    def _load_visible_thumbnails(self) -> None:
        if self.view_mode != ICONS or self.loading or not self._image_items:
            if self._loader is not None:
                self._loader.want_thumbnails([])
            return
        view = self.icon_view
        shown = view.viewport().rect()
        nearby = shown.adjusted(0, -shown.height(), 0, shown.height())
        wanted = []
        for path, item in self._image_items.items():
            if item.has_thumbnail or item.isHidden() or item.entry.size > THUMBNAIL_LIMIT:
                continue
            key = thumbnail_key(item.entry)
            if key in self._thumb_failed:
                continue
            rect = view.visualRect(self.tree.indexFromItem(item))
            if not rect.intersects(nearby):
                continue
            icon = cached_thumbnail(key)
            if icon is not None:
                item.setIcon(0, icon)
                item.has_thumbnail = True
                continue
            wanted.append((not rect.intersects(shown), rect.y(), rect.x(), key, path))
        wanted.sort(key=lambda w: w[:3])  # what is on screen first, top to bottom
        if wanted or self._loader is not None:
            self.image_loader().want_thumbnails([(key, path) for *_, key, path in wanted])

    def _on_thumbnail(self, key, image) -> None:
        icon = cache_thumbnail(key, image)
        item = self._image_items.get(key[0])
        if item is not None and thumbnail_key(item.entry) == key:
            item.setIcon(0, icon)
            item.has_thumbnail = True

    def preview_entries(self) -> List[FileEntry]:
        """The images of the folder, in the order shown (filtered-out ones left out)."""
        out = []
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if isinstance(item, EntryItem) and not item.is_parent and not item.isHidden() \
                    and item.entry.path in self._image_items:
                out.append(item.entry)
        return out

    def preview_focused(self) -> None:
        entry = self.focused_entry()
        if entry is not None and is_image(entry):
            self.preview_requested.emit(entry)

    def select_name(self, name: str) -> None:
        """Make the entry called ``name`` the current, only selected one (e.g. while previewing)."""
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if isinstance(item, EntryItem) and not item.is_parent and item.entry.name == name:
                self.tree.setCurrentItem(item, 0, QItemSelectionModel.SelectionFlag.ClearAndSelect)
                self.view().scrollTo(self.tree.indexFromItem(item))
                return

    def shutdown(self, timeout_ms: int = 0) -> None:
        """Stop background work for good (the panel is being closed)."""
        self._request += 1
        self._thumb_timer.stop()
        if self._loader is not None:
            self._loader.close()

    # -- filter and hidden files -------------------------------------------------

    def start_filter(self, text: str = "") -> None:
        self.filter_edit.setVisible(True)
        self.filter_edit.setFocus()
        if text:
            self.filter_edit.setText(self.filter_edit.text() + text)

    def clear_filter(self) -> None:
        self.filter_edit.clear()
        self.filter_edit.setVisible(False)

    def _apply_filter(self, *_):
        needle = self.filter_edit.text().casefold()
        first = None
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if not isinstance(item, EntryItem):
                continue
            hide = bool(needle) and (item.is_parent or needle not in item.entry.name.casefold())
            item.setHidden(hide)
            self.icon_view.setRowHidden(i, hide)
            if hide:
                item.setSelected(False)
            elif first is None and not item.is_parent:
                first = item
        current = self.tree.currentItem()
        if needle and first is not None and (current is None or current.isHidden()):
            self.tree.setCurrentItem(first, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
        self._update_footer()
        self._thumb_timer.start()

    def set_show_hidden(self, show: bool) -> None:
        """Show or hide dot files, keeping what is selected."""
        if show == self.show_hidden:
            return
        self.show_hidden = show
        if self.current_path:
            selected, focus = self._current_names()
            self._populate(self._all_entries, selected, focus)

    def set_active(self, active: bool) -> None:
        font = self.title_label.font()
        font.setBold(active)
        self.title_label.setFont(font)

    # -- to be implemented by subclasses ------------------------------------

    def list_entries(self, path: str) -> List[FileEntry]:
        raise NotImplementedError

    def parent_of(self, path: str) -> str:
        raise NotImplementedError

    def home_path(self) -> str:
        raise NotImplementedError

    def resolve(self, text: str) -> str:
        raise NotImplementedError

    def join(self, base: str, name: str) -> str:
        raise NotImplementedError

    def is_root(self, path: str) -> bool:
        return self.parent_of(path) == path

    def is_available(self) -> bool:
        return True

    # -- navigation ------------------------------------------------------------

    def start_listing(self, path: str, done: ListingDone) -> None:
        """List ``path`` and call ``done``. Local listings are synchronous; RemotePanel overrides this."""
        try:
            entries = self.list_entries(path)
        except Exception as exc:  # noqa: BLE001 - shown to the user
            done(None, exc)
            return
        done(entries, None)

    def navigate(self, path: str, select: Optional[List[str]] = None, show_errors: bool = True,
                 on_error: Optional[Callable[[], None]] = None, history: str = "new") -> bool:
        """Show ``path``. ``on_error`` runs if it cannot be listed.

        ``history`` says how the move is remembered: "new" (a normal move, which Back undoes),
        "back" or "forward" (moving through the remembered folders).

        Returns False if the panel is unavailable or a synchronous listing failed; a
        background listing returns True as soon as it has started.
        """
        if not self.is_available():
            return False
        self._request += 1
        request = self._request
        self._last_ok = True
        self.set_loading(True)
        self.start_listing(path, lambda entries, error: self._on_listed(
            request, path, select or [], show_errors, on_error, entries, error, history))
        return self._last_ok

    def _on_listed(self, request, path, select, show_errors, on_error, entries, error, history="new") -> None:
        if request != self._request:
            return  # the user has gone somewhere else in the meantime
        self.set_loading(False)
        if error is not None:
            self._last_ok = False
            self.path_edit.setText(self.current_path)
            if history in ("back", "forward"):
                # The remembered folder is gone: forget it, so Back/Forward skip it next time.
                stack = self._back if history == "back" else self._forward
                if stack and stack[-1] == path:
                    stack.pop()
            if show_errors:
                QMessageBox.warning(self, "Error", f"Cannot open '{path}':\n{error}")
            if on_error is not None:
                on_error()
            return
        if path != self.current_path:
            self.clear_filter()  # a filter belongs to the folder it was typed in
            self._remember(self.current_path, path, history)
        self.current_path = path
        self.path_edit.setText(path)
        self._populate(entries, select)
        self.after_listing(request)

    def after_listing(self, request: int) -> None:
        """Hook run once a listing is shown."""

    # -- back and forward ----------------------------------------------------------

    def _remember(self, old: str, new: str, how: str) -> None:
        if how == "back":
            if self._back and self._back[-1] == new:
                self._back.pop()
            if old:
                self._forward.append(old)
        elif how == "forward":
            if self._forward and self._forward[-1] == new:
                self._forward.pop()
            if old:
                self._back.append(old)
        else:
            if old:
                self._back.append(old)
            self._forward.clear()
        del self._back[:-HISTORY_LIMIT]
        del self._forward[:-HISTORY_LIMIT]

    def can_go_back(self) -> bool:
        return bool(self._back)

    def can_go_forward(self) -> bool:
        return bool(self._forward)

    def go_back(self) -> None:
        """The folder shown before this one (mouse Back button, Alt+Left)."""
        if self._back and self.is_available():
            self._go_through_history(self._back[-1], "back")

    def go_forward(self) -> None:
        """Undo Back (mouse Forward button, Alt+Right)."""
        if self._forward and self.is_available():
            self._go_through_history(self._forward[-1], "forward")

    def _go_through_history(self, path: str, how: str) -> None:
        # Coming back out of a subfolder: put the cursor on the folder we were in.
        here = self.current_path
        select = [os.path.basename(here.rstrip("/").rstrip(os.sep))] if here and self.parent_of(here) == path else []
        self.navigate(path, select, history=how)

    def _mouse_history_button(self, event) -> bool:
        if event.type() != QEvent.Type.MouseButtonPress:
            return False
        if event.button() == Qt.MouseButton.BackButton:
            self.go_back()
            return True
        if event.button() == Qt.MouseButton.ForwardButton:
            self.go_forward()
            return True
        return False

    def mousePressEvent(self, event):
        # Back/Forward pressed over the path bar, buttons or footer.
        if not self._mouse_history_button(event):
            super().mousePressEvent(event)

    def set_loading(self, loading: bool) -> None:
        """Show that a listing is in progress without blocking the window."""
        self.loading = loading
        # Disable the list area only: disabling the whole view would move keyboard focus away.
        for view in (self.tree, self.icon_view):
            view.viewport().setEnabled(not loading)
            if loading:
                view.viewport().setCursor(Qt.CursorShape.BusyCursor)
            else:
                view.viewport().unsetCursor()
        if loading:
            self.footer.setText("Loading…")
        else:
            self._update_footer()

    def refresh(self) -> None:
        if not self.current_path:
            return
        selected = [e.name for e in self.selected_entries()]
        current = self.tree.currentItem()
        if isinstance(current, EntryItem) and not current.is_parent and current.entry.name not in selected:
            selected.append(current.entry.name)
        self.navigate(self.current_path, selected, show_errors=False, on_error=lambda: self._walk_up(self.current_path))

    def _walk_up(self, path: str) -> None:
        """The folder disappeared: try its parents until one can be shown."""
        if self.is_root(path):
            return
        parent = self.parent_of(path)
        self.navigate(parent, show_errors=False, on_error=lambda: self._walk_up(parent))

    def go_up(self) -> None:
        if self.current_path and not self.is_root(self.current_path):
            name = os.path.basename(self.current_path.rstrip("/"))
            self.navigate(self.parent_of(self.current_path), [name])

    def go_home(self) -> None:
        if self.is_available():
            self.navigate(self.home_path())

    def clear(self) -> None:
        self._request += 1  # drop any listing still in flight
        self._back.clear()
        self._forward.clear()
        self.set_loading(False)
        self.clear_filter()
        self._image_items = {}
        self.tree.clear()
        self.current_path = ""
        self.path_edit.clear()
        self._entries = []
        self._all_entries = []
        self.footer.clear()
        if self._loader is not None:
            self._loader.want_thumbnails([])

    def _on_path_entered(self) -> None:
        text = self.path_edit.text().strip()
        if text and self.is_available():
            self.navigate(self.resolve(text))

    def _on_item_activated(self, item: QTreeWidgetItem, _column: int) -> None:
        if not isinstance(item, EntryItem) or self.loading:
            return
        if item.is_parent:
            self.go_up()
        elif item.entry.is_dir:
            self.navigate(item.entry.path)
        elif is_image(item.entry):
            self.preview_requested.emit(item.entry)  # seen without downloading; F4 opens it
        else:
            self.file_opened.emit(item.entry)

    def _icon_for(self, entry: FileEntry) -> QIcon:
        if entry.is_dir:
            key = "folder-link" if entry.is_link else "folder"
            fallback = QStyle.StandardPixmap.SP_DirLinkIcon if entry.is_link else QStyle.StandardPixmap.SP_DirIcon
        else:
            # The icon only depends on the extension: look the MIME type up once per extension,
            # not once per file (this is the slow part of showing a big folder).
            ext = os.path.splitext(entry.name)[1].lower()
            key = self._ext_icons.get(ext)
            if key is None:
                key = self._ext_icons[ext] = self._mime_db.mimeTypeForFile(
                    entry.name, QMimeDatabase.MatchMode.MatchExtension).iconName()
            fallback = QStyle.StandardPixmap.SP_FileLinkIcon if entry.is_link else QStyle.StandardPixmap.SP_FileIcon
            if entry.is_link:
                key += "#link"
        if key not in self._icons:
            self._icons[key] = QIcon.fromTheme(key, self.style().standardIcon(fallback))
        return self._icons[key]

    def _current_names(self) -> tuple:
        """Names of the selected entries and of the focused one, to restore after a repaint."""
        selected = [e.name for e in self.selected_entries()]
        focused = self.focused_entry()
        return selected, focused.name if focused else None

    def _populate(self, entries: List[FileEntry], select: List[str], focus: Optional[str] = None) -> None:
        self._all_entries = entries
        if not self.show_hidden:
            entries = [e for e in entries if not e.name.startswith(".")]
        self._entries = entries
        self._image_items = {}
        self.tree.setSortingEnabled(False)
        self.tree.clear()
        if not self.is_root(self.current_path):
            parent_entry = FileEntry("..", self.parent_of(self.current_path), True)
            item = EntryItem(parent_entry, is_parent=True)
            item.setIcon(0, self.style().standardIcon(QStyle.StandardPixmap.SP_FileDialogToParent))
            self.tree.addTopLevelItem(item)
        items = []
        images = self._image_items
        for entry in entries:
            item = EntryItem(entry)
            icon = None
            if is_image(entry):
                images[entry.path] = item
                icon = cached_thumbnail(thumbnail_key(entry))
                item.has_thumbnail = icon is not None
            item.setIcon(0, icon or self._icon_for(entry))
            items.append(item)
        if self._marks_path != self.current_path:
            self._marks, self._marks_path = {}, ""
        for item in items:
            self._apply_mark(item)
        self.tree.setColumnHidden(COMPARE_COLUMN, not self._marks)
        self.tree.addTopLevelItems(items)
        self.tree.setSortingEnabled(True)

        wanted = set(select)
        first = None
        focused = None
        for item in items:
            if item.entry.name in wanted:
                item.setSelected(True)
                if first is None:
                    first = item
            if focus is not None and item.entry.name == focus:
                focused = item
        current = focused or first or self.tree.topLevelItem(0)
        if current is not None:
            self.tree.setCurrentItem(current, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
            self.tree.scrollToItem(current)
            if self.view_mode == ICONS:
                self.icon_view.scrollTo(self.tree.indexFromItem(current))
        self._apply_filter()

    # -- comparison marks -------------------------------------------------------

    def set_marks(self, path: str, marks: dict) -> None:
        """Mark entries of ``path`` (name -> sync kind). Navigating elsewhere clears the marks."""
        if path and path != self.current_path:
            return  # the user has moved on since the comparison started
        self._marks = {name: mark_for(kind, self.side) for name, kind in marks.items() if mark_for(kind, self.side)}
        self._marks_path = path if self._marks else ""
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if isinstance(item, EntryItem):
                self._apply_mark(item)
        self.tree.setColumnHidden(COMPARE_COLUMN, not self._marks)

    def clear_marks(self) -> None:
        self.set_marks("", {})

    def marks(self) -> dict:
        """name -> mark text currently shown (for tests)."""
        return {name: _MARKS[key][0] for name, key in self._marks.items()}

    def _apply_mark(self, item: "EntryItem") -> None:
        key = None if item.is_parent else self._marks.get(item.entry.name)
        text, colour = _MARKS.get(key, ("", None))
        item.setText(COMPARE_COLUMN, text)
        brush = QBrush(colour) if colour is not None else QBrush()
        for column in range(len(COLUMNS)):
            item.setBackground(column, brush)

    def _update_footer(self) -> None:
        if self.loading:
            return
        selected = self.selected_entries()
        total_size = sum(e.size for e in self._entries if not e.is_dir)
        sel_size = sum(e.size for e in selected if not e.is_dir)
        text = f"{format_size(sel_size)} of {format_size(total_size)} in {len(selected)} of {len(self._entries)}"
        if self.filter_edit.text():
            shown = sum(1 for i in range(self.tree.topLevelItemCount())
                        if not self.tree.topLevelItem(i).isHidden() and not getattr(self.tree.topLevelItem(i), "is_parent", False))
            text += f"  (filter: {shown} shown)"
        hidden = len(self._all_entries) - len(self._entries)
        if hidden:
            text += f"  ({hidden} hidden)"
        self.footer.setText(text)

    # -- selection -------------------------------------------------------------

    def selected_entries(self) -> List[FileEntry]:
        return [i.entry for i in self.tree.selectedItems()
                if isinstance(i, EntryItem) and not i.is_parent and not i.isHidden()]

    def focused_entry(self) -> Optional[FileEntry]:
        item = self.tree.currentItem()
        if isinstance(item, EntryItem) and not item.is_parent and not item.isHidden():
            return item.entry
        return None

    def target_entries(self) -> List[FileEntry]:
        """Selected entries, or the focused one if nothing is selected (like WinSCP)."""
        selected = self.selected_entries()
        if selected:
            return selected
        entry = self.focused_entry()
        return [entry] if entry else []

    def entry_names(self) -> set:
        """Every name in the folder, including hidden and filtered-out ones."""
        return {e.name for e in self._all_entries}


class LocalPanel(FilePanel):
    def __init__(self, parent=None):
        super().__init__("local", "Local:", parent)

    def list_entries(self, path):
        return list_local(path)

    def parent_of(self, path):
        return os.path.dirname(path.rstrip(os.sep)) or os.sep

    def home_path(self):
        return os.path.expanduser("~")

    def resolve(self, text):
        text = os.path.expanduser(text)
        if not os.path.isabs(text):
            text = os.path.join(self.current_path or self.home_path(), text)
        return os.path.abspath(text)

    def join(self, base, name):
        return os.path.join(base, name)

    def read_bytes(self, path, limit):
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if size > limit:
                raise ValueError(f"The file is too big to preview ({format_size(size)}).")
            data = fh.read(limit + 1)
        if len(data) > limit:
            raise ValueError("The file is too big to preview.")
        return data


class RemotePanel(FilePanel):
    """Remote file list. Listings run in background threads so a slow server never freezes the window."""

    def __init__(self, session: RemoteSession, parent=None):
        super().__init__("remote", "Remote:", parent)
        self.session = session
        self._workers: set = set()
        # Thumbnails and previews use their own SFTP channel, so they never hold up browsing.
        self._image_channel: Optional[RemoteSession] = None
        self._image_channel_lock = threading.Lock()

    def is_available(self):
        return self.session.is_connected()

    def list_entries(self, path):
        return self.session.list_dir(path)

    def _start_worker(self, fn, on_success, on_failure) -> Worker:
        # No Qt parent: if the panel (its tab) is closed while this runs, Qt must not destroy a
        # running thread. _RUNNING keeps it alive until it has finished; late results are ignored.
        worker = Worker(fn)
        worker.succeeded.connect(on_success)
        worker.failed.connect(on_failure)
        self._workers.add(worker)
        _RUNNING.add(worker)

        def finished():
            self._workers.discard(worker)
            _RUNNING.discard(worker)
            worker.deleteLater()

        worker.finished.connect(finished)
        worker.start()
        return worker

    def start_listing(self, path, done):
        # Symlinks are resolved after the first paint (see after_listing), not one by one up front.
        self._start_worker(lambda _w: self.session.list_dir(path, resolve_links=False),
                           lambda entries: done(entries, None),
                           lambda error: done(None, error))

    def after_listing(self, request):
        pending = [dataclasses.replace(e) for e in self._all_entries if e.link_pending]
        if not pending:
            return

        def resolved(changed):
            if request != self._request:
                return
            by_name = {e.name: e for e in changed}
            entries = [by_name.get(e.name, e) for e in self._all_entries]
            selected, focus = self._current_names()
            self._populate(entries, selected, focus)

        self._start_worker(lambda _w: self.session.resolve_links(pending), resolved, lambda _error: None)

    def wait_idle(self, timeout: float = 10.0) -> None:
        """Process events until no background work is left (used by tests and on shutdown)."""
        deadline = time.monotonic() + timeout
        while (self._workers or self.loading) and time.monotonic() < deadline:
            QCoreApplication.processEvents()
            time.sleep(0.002)
        QCoreApplication.processEvents()

    def read_bytes(self, path, limit):
        with self._image_channel_lock:
            channel = self._image_channel
            if channel is None or channel.client is not self.session.client or not channel.is_connected():
                if channel is not None:
                    channel.disconnect()
                channel = self._image_channel = self.session.open_channel()
        return channel.read_bytes(path, limit)

    def _close_image_channel(self) -> None:
        with self._image_channel_lock:
            if self._image_channel is not None:
                self._image_channel.disconnect()
                self._image_channel = None

    def clear(self) -> None:
        super().clear()
        self._close_image_channel()

    def shutdown(self, timeout_ms: int = 3000) -> None:
        """Drop pending results and wait (up to ``timeout_ms``) for background listings to end.

        With ``timeout_ms=0`` it only drops them: the threads finish on their own.
        """
        super().shutdown()
        self._close_image_channel()
        if not timeout_ms:
            return
        for worker in list(self._workers):
            worker.wait(timeout_ms)

    def _on_item_activated(self, item, column):
        if isinstance(item, EntryItem) and not item.is_parent and item.entry.link_pending and not self.loading:
            # Not resolved yet: try it as a folder, and open it as a file if that fails.
            entry = item.entry
            self.navigate(entry.path, show_errors=False, on_error=lambda: self.file_opened.emit(entry))
            return
        super()._on_item_activated(item, column)

    def parent_of(self, path):
        return remote_parent(path)

    def home_path(self):
        return self.session.home

    def resolve(self, text):
        if not text.startswith("/"):
            text = remote_join(self.current_path or self.session.home, text)
        return normalize_remote_path(text)

    def join(self, base, name):
        return remote_join(base, name)
