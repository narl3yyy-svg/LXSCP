"""The local and remote file panels of the commander-style main window."""

from __future__ import annotations

import dataclasses
import json
import os
import time
from typing import Callable, List, Optional

from PyQt6.QtCore import QCoreApplication, QItemSelectionModel, QMimeData, QMimeDatabase, Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QIcon, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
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

# Background listings that are still running, kept alive even if their panel is gone.
_RUNNING: set = set()

# Called with (entries, None) on success or (None, error) on failure.
ListingDone = Callable[[Optional[List[FileEntry]], Optional[BaseException]], None]

MIME_TYPE = "application/x-lxscp-paths"
COLUMNS = ["Name", "Size", "Type", "Changed", "Rights", "Owner", "Compare"]
COMPARE_COLUMN = 6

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


class FileTree(QTreeWidget):
    """Tree widget with drag & drop between the two panels."""

    files_dropped = pyqtSignal(list, str, str)  # paths, source side, target folder
    focused = pyqtSignal()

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

    typed = pyqtSignal(str)  # printable text typed while the list has focus (starts the filter)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self.focused.emit()

    def keyPressEvent(self, event):
        text = event.text()
        modifiers = event.modifiers() & ~Qt.KeyboardModifier.ShiftModifier & ~Qt.KeyboardModifier.KeypadModifier
        if text and text.isprintable() and not text.isspace() and modifiers == Qt.KeyboardModifier.NoModifier:
            self.typed.emit(text)
            return
        super().keyPressEvent(event)

    # -- drag ------------------------------------------------------------------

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

    # -- drop ------------------------------------------------------------------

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
        item = self.itemAt(event.position().toPoint())
        if isinstance(item, EntryItem) and item.entry.is_dir:
            target = item.entry.path
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self.files_dropped.emit(paths, "local" if side == "external" else side, target)


class FilePanel(QWidget):
    """Base panel: header with path box and buttons, a file list and a footer."""

    activated = pyqtSignal()  # the panel got focus
    file_opened = pyqtSignal(object)  # FileEntry of a double-clicked file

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

        self.tree = FileTree(side)
        self.tree.itemActivated.connect(self._on_item_activated)
        self.tree.itemSelectionChanged.connect(self._update_footer)
        self.tree.focused.connect(self.activated.emit)
        self.path_edit.installEventFilter(self)
        # Backspace like WinSCP; Alt+Up / Ctrl+Up (Cmd+Up on macOS) like file managers and Finder.
        for key in ("Backspace", "Alt+Up", "Ctrl+Up"):
            QShortcut(QKeySequence(key), self.tree,
                      context=Qt.ShortcutContext.WidgetShortcut).activated.connect(self.go_up)

        # Type-to-filter: Ctrl+F, or just start typing in the list. Escape clears it.
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("Filter (Esc to clear)")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.textChanged.connect(self._apply_filter)
        self.filter_edit.setVisible(False)
        self.filter_edit.installEventFilter(self)
        self.tree.typed.connect(self.start_filter)
        QShortcut(QKeySequence("Ctrl+F"), self, context=Qt.ShortcutContext.WidgetWithChildrenShortcut
                  ).activated.connect(lambda: self.start_filter(""))
        self.show_hidden = True

        self.footer = QLabel("")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.addLayout(header)
        layout.addWidget(self.filter_edit)
        layout.addWidget(self.tree, 1)
        layout.addWidget(self.footer)
        self._entries: List[FileEntry] = []  # what is shown (hidden files left out if they are off)
        self._all_entries: List[FileEntry] = []  # everything in the folder
        self._marks: dict = {}  # name -> mark key, for the folder in self._marks_path
        self._marks_path = ""
        self._request = 0  # bumped by every navigation; older listing results are ignored
        self._last_ok = False
        self.loading = False

    def eventFilter(self, obj, event):
        if obj is self.path_edit and event.type() == event.Type.FocusIn:
            self.activated.emit()
        if obj is self.filter_edit and event.type() == event.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self.clear_filter()
                self.tree.setFocus()
                return True
            if event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up, Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.tree.setFocus()
                if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    item = self.tree.currentItem()
                    if item is not None and not item.isHidden():
                        self._on_item_activated(item, 0)
                return True
        return super().eventFilter(obj, event)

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
            if hide:
                item.setSelected(False)
            elif first is None and not item.is_parent:
                first = item
        current = self.tree.currentItem()
        if needle and first is not None and (current is None or current.isHidden()):
            self.tree.setCurrentItem(first, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
        self._update_footer()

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
                 on_error: Optional[Callable[[], None]] = None) -> bool:
        """Show ``path``. ``on_error`` runs if it cannot be listed.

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
            request, path, select or [], show_errors, on_error, entries, error))
        return self._last_ok

    def _on_listed(self, request, path, select, show_errors, on_error, entries, error) -> None:
        if request != self._request:
            return  # the user has gone somewhere else in the meantime
        self.set_loading(False)
        if error is not None:
            self._last_ok = False
            self.path_edit.setText(self.current_path)
            if show_errors:
                QMessageBox.warning(self, "Error", f"Cannot open '{path}':\n{error}")
            if on_error is not None:
                on_error()
            return
        if path != self.current_path:
            self.clear_filter()  # a filter belongs to the folder it was typed in
        self.current_path = path
        self.path_edit.setText(path)
        self._populate(entries, select)
        self.after_listing(request)

    def after_listing(self, request: int) -> None:
        """Hook run once a listing is shown."""

    def set_loading(self, loading: bool) -> None:
        """Show that a listing is in progress without blocking the window."""
        self.loading = loading
        # Disable the list area only: disabling the whole tree would move keyboard focus away.
        self.tree.viewport().setEnabled(not loading)
        if loading:
            self.tree.viewport().setCursor(Qt.CursorShape.BusyCursor)
        else:
            self.tree.viewport().unsetCursor()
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
        self.set_loading(False)
        self.clear_filter()
        self.tree.clear()
        self.current_path = ""
        self.path_edit.clear()
        self._entries = []
        self._all_entries = []
        self.footer.clear()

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
        self.tree.setSortingEnabled(False)
        self.tree.clear()
        if not self.is_root(self.current_path):
            parent_entry = FileEntry("..", self.parent_of(self.current_path), True)
            item = EntryItem(parent_entry, is_parent=True)
            item.setIcon(0, self.style().standardIcon(QStyle.StandardPixmap.SP_FileDialogToParent))
            self.tree.addTopLevelItem(item)
        items = []
        for entry in entries:
            item = EntryItem(entry)
            item.setIcon(0, self._icon_for(entry))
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


class RemotePanel(FilePanel):
    """Remote file list. Listings run in background threads so a slow server never freezes the window."""

    def __init__(self, session: RemoteSession, parent=None):
        super().__init__("remote", "Remote:", parent)
        self.session = session
        self._workers: set = set()
        # Bookmarked folders of the current site; the main window fills the menu when it opens.
        self.bookmark_menu = QMenu(self)
        self.bookmark_button = QToolButton()
        self.bookmark_button.setIcon(QIcon.fromTheme("bookmarks", self.style().standardIcon(
            QStyle.StandardPixmap.SP_DirLinkIcon)))
        self.bookmark_button.setToolTip("Bookmarked folders of this site (Ctrl+B adds the current folder)")
        self.bookmark_button.setAutoRaise(True)
        self.bookmark_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.bookmark_button.setMenu(self.bookmark_menu)
        self.layout().itemAt(0).layout().addWidget(self.bookmark_button)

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

    def shutdown(self, timeout_ms: int = 3000) -> None:
        """Drop pending results and wait (up to ``timeout_ms``) for background listings to end.

        With ``timeout_ms=0`` it only drops them: the threads finish on their own.
        """
        self._request += 1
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
