"""LXSCP main window and application entry point."""

from __future__ import annotations

import argparse
import os
import posixpath
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from typing import Callable, Dict, List, Optional, Tuple

import paramiko
from PyQt6.QtCore import QCoreApplication, QFile, QFileSystemWatcher, QSettings, Qt, QTimer, QUrl
from PyQt6.QtGui import QAction, QDesktopServices, QIcon, QKeySequence
from PyQt6.QtWidgets import (
    QApplication,
    QDockWidget,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QSplitter,
    QStackedWidget,
    QStyle,
    QTabWidget,
    QToolBar,
)

from lxscp import __version__
from lxscp.core import (
    ABORT,
    CANCEL_TRANSFER,
    Conflict,
    RETRY,
    SKIP,
    SKIP_ALL,
    FileEntry,
    RemoteSession,
    TransferAborted,
    TransferCancelled,
    TransferResult,
    UnknownHostKey,
    delete_local,
    error_text,
    parse_sftp_url,
    remote_parent,
    trust_host_key,
)
from lxscp.dialogs import ConflictDialog, GuiCaller, LoginDialog, PropertiesDialog, SyncDialog, Worker, run_worker_modal
from lxscp.panels import DETAILS, ICONS, FilePanel, LocalPanel, RemotePanel
from lxscp.preview import ImagePreview, is_image
from lxscp.queue_panel import QueueSignals, TransferPanel
from lxscp.sites import SiteStore
from lxscp.sshconfig import lookup as ssh_lookup
from lxscp.terminal import sftp_url, ssh_command, terminal_argv
from lxscp import sync
from lxscp.transfers import (
    CANCELLED,
    DELETE,
    DONE,
    DOWNLOAD,
    FAILED,
    UPLOAD,
    JobContext,
    TransferJob,
    TransferQueue,
)

APP_NAME = "LXSCP"
ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")


def move_to_trash(path: str) -> bool:
    """Move a local file or folder to the desktop trash. Returns False if there is no trash for it."""
    ok, _trashed = QFile.moveToTrash(path)
    return bool(ok)


_TITLES = {UPLOAD: "Uploading", DOWNLOAD: "Downloading", DELETE: "Deleting"}

# Answers of ask_edit_conflict().
OVERWRITE, RELOAD, CANCEL = "overwrite", "reload", "cancel"


def app_icon() -> QIcon:
    icon = QIcon()
    for size in (16, 32, 48, 64, 128, 256):
        path = os.path.join(ICON_DIR, f"lxscp-{size}.png")
        if os.path.exists(path):
            icon.addFile(path)
    return QIcon.fromTheme("lxscp", icon)


def _call(ref: "weakref.ref", fn) -> None:
    """Call ``fn(obj)`` if the weakly referenced ``obj`` still exists."""
    obj = ref()
    if obj is not None:
        fn(obj)


class SessionTab:
    """One tab: a connection with its own panels, transfer queue and transfer channel.

    Each tab has its own local panel too: sites carry their own local folder, and Compare /
    Synchronize then always pair the two folders the user sees side by side.
    """

    def __init__(self, window: "MainWindow", session: RemoteSession, local_dir: str):
        self.window = window
        self.session = session
        self.local = LocalPanel()
        self.remote = RemotePanel(session)
        self.active_panel: FilePanel = self.local
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.addWidget(self.local)
        self.splitter.addWidget(self.remote)
        self.splitter.setChildrenCollapsible(False)
        self.site = ""  # saved site name of the current connection

        # The window's QueueSignals carries this tab's queue events to the GUI thread. Nothing
        # Qt-owned is created per tab outside the tab's own widgets, so closing a tab frees it all.
        # Callbacks reach this tab through a weak reference, so they never keep a closed tab alive
        # (Qt drops connections and deleted widgets only later, from its event loop).
        me = weakref.ref(self)
        signals = window.queue_signals
        self.queue = TransferQueue(on_change=lambda job: signals.changed.emit(me(), job),
                                   on_error=window._ask_job_error,
                                   on_finished=signals.finished.emit,
                                   on_removed=lambda job: signals.removed.emit(me(), job))
        self.transfer_panel = TransferPanel(self.queue)
        self.transfer_session: Optional[RemoteSession] = None
        self.transfer_lock = threading.Lock()

        # Keep remote folder up to date: {"local", "remote", "snapshot"} while active.
        self.keep_up: Optional[dict] = None
        self.keep_watcher = QFileSystemWatcher(self.splitter)
        self.keep_timer = QTimer(self.splitter)
        self.keep_timer.setSingleShot(True)
        self.keep_timer.setInterval(1000)
        # Finished transfers ask for a refresh; a burst of them is folded into one listing.
        self.refresh_timer = QTimer(self.splitter)
        self.refresh_timer.setSingleShot(True)
        self.refresh_timer.setInterval(150)

        for panel in (self.local, self.remote):
            panel.set_show_hidden(window.show_hidden)
            panel.set_view_mode(window.view_mode(panel.side))
            panel.activated.connect(lambda p=panel: window._set_active(p))
            panel.file_opened.connect(lambda entry, p=panel: window._open_file(p, entry))
            panel.preview_requested.connect(lambda entry, p=panel: window.preview_image(p, entry))
            panel.view_mode_changed.connect(lambda mode, p=panel: window._remember_view_mode(p, mode))
            panel.context_menu_requested.connect(lambda pos, p=panel: window._context_menu(p, pos))
        self.remote.tree.files_dropped.connect(window._on_drop_remote)
        self.local.tree.files_dropped.connect(window._on_drop_local)
        self.keep_watcher.directoryChanged.connect(lambda _p: _call(me, SessionTab._on_keep_up_change))
        self.keep_watcher.fileChanged.connect(lambda _p: _call(me, SessionTab._on_keep_up_change))
        self.keep_timer.timeout.connect(lambda: _call(me, window._upload_keep_up_changes))
        self.refresh_timer.timeout.connect(lambda: _call(me, SessionTab._refresh_now))
        self.local.navigate(local_dir)

    def _on_keep_up_change(self) -> None:
        if self.keep_up:
            self.keep_timer.start()  # debounce: wait until saving has settled

    def schedule_refresh(self) -> None:
        self.refresh_timer.start()

    def _refresh_now(self) -> None:
        self.local.refresh()
        if self.session.is_connected():
            self.remote.refresh()

    def dispose(self) -> None:
        """Let go of everything once the tab is closed: no thread or listener outlives it."""
        self.refresh_timer.stop()
        self.keep_timer.stop()
        # Drop the callbacks that point back at this tab: Qt deletes the closed tab's widgets
        # (and with them these objects) only later, and until then they would keep it alive.
        for signal in (self.keep_watcher.directoryChanged, self.keep_watcher.fileChanged,
                       self.keep_timer.timeout, self.refresh_timer.timeout):
            try:
                signal.disconnect()
            except TypeError:
                pass  # nothing connected
        self.queue.close(timeout=0)  # cancels; its thread ends after the current step
        self.queue.on_change = self.queue.on_finished = self.queue.on_removed = None
        self.local.shutdown()  # stops thumbnail loading
        self.remote.shutdown(timeout_ms=0)  # late listings are ignored, never touch the widgets

    def transfer_channel(self) -> RemoteSession:
        """The SFTP channel transfers use (a second one on the same connection). Called from the queue thread."""
        with self.transfer_lock:
            channel = self.transfer_session
            if channel is None or channel.client is not self.session.client or not channel.is_connected():
                if channel is not None:
                    channel.disconnect()
                channel = self.transfer_session = self.session.open_channel()
            return channel

    def close_transfer_channel(self) -> None:
        with self.transfer_lock:
            if self.transfer_session is not None:
                self.transfer_session.disconnect()
                self.transfer_session = None

    def title(self) -> str:
        if not self.session.is_connected():
            return "New session"
        prefix = "⟳ " if self.keep_up else ""
        return f"{prefix}{self.session.username}@{self.session.host}"


class MainWindow(QMainWindow):
    def __init__(self, session: Optional[RemoteSession] = None, site_store: Optional[SiteStore] = None):
        super().__init__()
        self.site_store = site_store or SiteStore()
        self.settings = QSettings("lxscp", "lxscp")
        self.busy = False
        self.last_login: Optional[dict] = None
        self.show_hidden = self.settings.value("show_hidden", True, type=bool)
        self._preview: Optional[ImagePreview] = None

        # Transfers run in background queues (one per tab) on their own SFTP channel; only connecting is modal.
        self._closing = False
        self._ready = False
        self.gui = GuiCaller(self)
        self.queue_signals = QueueSignals(self)
        self.queue_signals.changed.connect(self._on_job_changed)
        self.queue_signals.removed.connect(self._on_job_removed)
        self._edit_jobs: Dict[str, TransferJob] = {}
        self.transfer_stack = QStackedWidget()
        self.transfer_dock = QDockWidget("Transfers", self)
        self.transfer_dock.setObjectName("transfers_dock")
        self.transfer_dock.setWidget(self.transfer_stack)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.transfer_dock)

        self.tab_widget = QTabWidget()
        self.tab_widget.setDocumentMode(True)
        self.tab_widget.setTabsClosable(True)
        self.tab_widget.setMovable(True)
        self.tab_widget.setTabBarAutoHide(True)  # looks like before until a second session is opened
        self.tab_widget.tabCloseRequested.connect(lambda index: self.close_tab(index))
        self.tab_widget.currentChanged.connect(self._on_tab_changed)
        self.setCentralWidget(self.tab_widget)
        self.tabs: List[SessionTab] = []

        start_dir = self.settings.value("local_dir", "", type=str)
        if not start_dir or not os.path.isdir(start_dir):
            start_dir = os.path.expanduser("~")
        self._session_factory = (lambda: RemoteSession(known_hosts_path=session.known_hosts_path,
                                                       ssh_config_path=session.ssh_config_path)) if session else RemoteSession
        self.add_tab(session or RemoteSession(), start_dir)

        self._create_actions()
        self._create_menus()
        self._create_toolbar()
        self.connection_label = QLabel("Not connected")
        self.transfer_progress = QProgressBar()
        self.transfer_progress.setRange(0, 1000)
        self.transfer_progress.setMaximumWidth(220)
        self.transfer_progress.setVisible(False)
        self.keep_up_label = QLabel()
        self.keep_up_label.setStyleSheet("QLabel { background: #fff3cd; color: #664d03; padding: 1px 6px; "
                                         "border-radius: 3px; }")
        self.keep_up_label.setVisible(False)
        self.statusBar().addPermanentWidget(self.keep_up_label)
        self.statusBar().addPermanentWidget(self.transfer_progress)
        self.statusBar().addPermanentWidget(self.connection_label)

        # Remote files opened for editing: local temp path -> remote path.
        self.edited: Dict[str, str] = {}
        self.edit_mtimes: Dict[str, float] = {}
        # Remote (mtime, size) of each edited file when we last downloaded or uploaded it.
        self.edit_remote_state: Dict[str, Tuple[float, int]] = {}
        self.edit_owner: Dict[str, SessionTab] = {}  # which tab's server an edited file belongs to
        self.edit_dirs: List[str] = []
        self.watcher = QFileSystemWatcher(self)
        self.watcher.fileChanged.connect(self._on_edited_file_changed)
        self._pending_uploads: set = set()
        self._edit_timer = QTimer(self)
        self._edit_timer.setSingleShot(True)
        self._edit_timer.setInterval(700)
        self._edit_timer.timeout.connect(self._upload_edited_files)
        self._workers: set = set()  # background comparisons

        self.resize(1280, 760)
        geometry = self.settings.value("geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)
        state = self.settings.value("window_state")
        if state is not None:
            self.restoreState(state)
        else:
            self.resizeDocks([self.transfer_dock], [170], Qt.Orientation.Vertical)
        self.setWindowIcon(app_icon())
        self._ready = True
        self._set_active(self.local)
        self._update_state()

    # ------------------------------------------------------------------ tabs

    @property
    def tab(self) -> SessionTab:
        """The current tab."""
        return self.tabs[self.tab_widget.currentIndex()] if self.tab_widget.count() else self.tabs[0]

    # The current tab's parts, under the names the rest of the window uses.
    session = property(lambda self: self.tab.session)
    local = property(lambda self: self.tab.local)
    remote = property(lambda self: self.tab.remote)
    queue = property(lambda self: self.tab.queue)
    transfer_panel = property(lambda self: self.tab.transfer_panel)
    _transfer_session = property(lambda self: self.tab.transfer_session)

    @property
    def active_panel(self) -> FilePanel:
        return self.tab.active_panel

    @active_panel.setter
    def active_panel(self, panel: FilePanel) -> None:
        self.tab.active_panel = panel

    def _transfer_channel(self) -> RemoteSession:
        return self.tab.transfer_channel()

    def add_tab(self, session: Optional[RemoteSession] = None, local_dir: str = "") -> SessionTab:
        """Open a new (not yet connected) tab and make it current."""
        local_dir = local_dir or (self.local.current_path if self.tabs else "") or os.path.expanduser("~")
        tab = SessionTab(self, session or self._session_factory(), local_dir)
        self.tabs.append(tab)
        self.transfer_stack.addWidget(tab.transfer_panel)
        index = self.tab_widget.addTab(tab.splitter, tab.title())
        self.tab_widget.setCurrentIndex(index)
        return tab

    def close_tab(self, index: Optional[int] = None, ask: bool = True) -> bool:
        """Close a tab (disconnecting it). The last tab is only disconnected, never removed."""
        index = self.tab_widget.currentIndex() if index is None else index
        tab = self._tab_at(index)
        active = tab.queue.active_jobs()
        if ask and active and not self.confirm("Close tab",
                                               f"{len(active)} transfer(s) are still queued or running in "
                                               f"this tab.\n\nClose it and cancel them?"):
            return False
        self._shutdown_tab(tab)
        if len(self.tabs) == 1:
            tab.remote.clear()
            self._update_state()
            return True
        self.tab_widget.removeTab(self.tab_widget.indexOf(tab.splitter))
        self.transfer_stack.removeWidget(tab.transfer_panel)
        self.tabs.remove(tab)
        tab.dispose()
        self._forget_edits(tab)
        tab.splitter.deleteLater()
        tab.transfer_panel.deleteLater()
        self._on_tab_changed()
        return True

    def _forget_edits(self, tab: SessionTab) -> None:
        """Stop watching files opened for editing from a closed tab (their server is gone)."""
        for path in [p for p, owner in self.edit_owner.items() if owner is tab]:
            self.watcher.removePath(path)
            for table in (self.edited, self.edit_mtimes, self.edit_remote_state, self.edit_owner, self._edit_jobs):
                table.pop(path, None)
            self._pending_uploads.discard(path)

    def _tab_at(self, index: int) -> SessionTab:
        widget = self.tab_widget.widget(index)
        return next(t for t in self.tabs if t.splitter is widget)

    def _tab_of(self, panel: FilePanel) -> SessionTab:
        return next((t for t in self.tabs if panel in (t.local, t.remote)), self.tab)

    def _shutdown_tab(self, tab: SessionTab, timeout: float = 0.0) -> None:
        self._stop_keep_up(tab)
        tab.queue.cancel_all()
        tab.close_transfer_channel()
        tab.session.disconnect()
        if self._preview is not None and self._preview.panel in (tab.local, tab.remote):
            self._preview.close()
        if timeout:
            tab.queue.close(timeout=timeout)
            tab.local.shutdown()
            tab.remote.shutdown()

    def _on_tab_changed(self, *_):
        if not self._ready or not self.tabs or self.tab_widget.count() != len(self.tabs):
            return  # still being built or torn down
        # Keep self.tabs in the visual order (tabs can be dragged).
        order = [self.tab_widget.widget(i) for i in range(self.tab_widget.count())]
        self.tabs.sort(key=lambda t: order.index(t.splitter))
        self.transfer_stack.setCurrentWidget(self.tab.transfer_panel)
        self._set_active(self.tab.active_panel)
        self._update_state()

    # ------------------------------------------------------------------ UI setup

    def _action(self, text, slot, shortcut=None, icon=None, fallback=None, tip=None) -> QAction:
        action = QAction(text, self)
        if icon or fallback:
            std = self.style().standardIcon(fallback) if fallback else QIcon()
            action.setIcon(QIcon.fromTheme(icon, std) if icon else std)
        if shortcut:
            if isinstance(shortcut, (list, tuple)):
                action.setShortcuts([QKeySequence(s) for s in shortcut])
            else:
                action.setShortcut(QKeySequence(shortcut))
        if tip:
            action.setToolTip(tip)
        action.triggered.connect(slot)
        self.addAction(action)
        return action

    def _create_actions(self):
        SP = QStyle.StandardPixmap
        self.act_login = self._action("&New Session...", self.show_login, "Ctrl+N", "network-server", SP.SP_ComputerIcon,
                                      "Open a new session (Ctrl+N)")
        self.act_disconnect = self._action("&Disconnect", self.disconnect_session, "Shift+Ctrl+D", "network-offline",
                                           SP.SP_DialogCloseButton, "Disconnect")
        self.act_quit = self._action("&Quit", self.close, "Ctrl+Q", "application-exit")
        self.act_copy = self._action("&Copy to Other Panel", lambda: self.transfer_active(), "F5", "edit-copy",
                                     SP.SP_ArrowForward,
                                     "Copy the selected files to the other panel's folder (F5)")
        self.act_copy_to = self._action("Copy &To...", lambda: self.transfer_active(ask_target=True), "Shift+F5",
                                        "edit-copy", None, "Copy the selected files to a folder you type (Shift+F5)")
        self.act_f5_asks = self._action("F5 Asks for the &Target Folder", self._set_f5_asks)
        self.act_f5_asks.setCheckable(True)
        self.act_f5_asks.setChecked(self.settings.value("f5_asks_target", False, type=bool))
        self.act_f5_asks.setToolTip("Restore the old behaviour: F5 asks where to copy, like Shift+F5")
        self.act_upload = self._action("&Upload", self.upload_selected, None, "go-up", SP.SP_ArrowUp,
                                       "Upload selected local files")
        self.act_download = self._action("Do&wnload", self.download_selected, None, "go-down", SP.SP_ArrowDown,
                                         "Download selected remote files")
        self.act_edit = self._action("&Edit / Open", self.edit_focused, "F4", "document-edit", SP.SP_FileIcon,
                                     "Open the file; remote files are uploaded back when saved (F4)")
        self.act_rename = self._action("&Rename", self.rename_focused, "F2", "edit-rename", None, "Rename (F2)")
        self.act_delete = self._action("&Delete", self.delete_selected, ["F8", "Delete", "Ctrl+Backspace"], "edit-delete", SP.SP_TrashIcon,
                                       "Delete (F8); local files go to the trash")
        self.act_delete_permanently = self._action("Delete &Permanently", self.delete_permanently,
                                                   ["Shift+Delete", "Shift+F8"], "edit-delete-shred", None,
                                                   "Delete without using the trash (Shift+Delete)")
        self.act_mkdir = self._action("&New Folder...", self.create_folder, "F7", "folder-new", SP.SP_FileDialogNewFolder,
                                      "Create a folder (F7)")
        self.act_props = self._action("&Properties", self.show_properties, ["F9", "Ctrl+I"], "document-properties",
                                      SP.SP_FileDialogInfoView, "Properties and permissions (F9)")
        self.act_refresh = self._action("&Refresh", self.refresh_active, "Ctrl+R", "view-refresh", SP.SP_BrowserReload,
                                        "Refresh (Ctrl+R)")
        self.act_about = self._action("&About LXSCP", self.show_about, None, "help-about")
        self.act_compare = self._action("&Compare Directories", self.compare_directories, "Ctrl+=", "view-split-left-right",
                                        None, "Mark the differences between the two folders (Ctrl+=)")
        self.act_compare_recursive = self._action("Compare &Subfolders Too", self._set_compare_recursive)
        self.act_compare_recursive.setCheckable(True)
        self.act_compare_recursive.setChecked(self.settings.value("compare_recursive", False, type=bool))
        self.act_sync = self._action("S&ynchronize...", self.synchronize, "Ctrl+S", "folder-sync", None,
                                     "Make one folder match the other (Ctrl+S)")
        self.act_keep_up = self._action("&Keep Remote Folder Up to Date", self.toggle_keep_up_to_date, "Ctrl+U",
                                        None, None, "Upload local changes automatically while this is on (Ctrl+U)")
        self.act_keep_up.setCheckable(True)
        self.act_new_tab = self._action("New &Tab", self.new_tab, "Ctrl+T", "tab-new", None,
                                        "Open another session in a new tab (Ctrl+T)")
        self.act_close_tab = self._action("&Close Tab", lambda: self.close_tab(), "Ctrl+W", "tab-close")
        # Cmd+H hides the app on macOS, so use Finder's Cmd+Shift+. there.
        self.act_show_hidden = self._action("Show &Hidden Files", self.toggle_hidden,
                                            "Ctrl+Shift+." if sys.platform == "darwin" else "Ctrl+H")
        self.act_show_hidden.setCheckable(True)
        self.act_show_hidden.setChecked(self.show_hidden)
        self.act_preview = self._action("&Preview Image", self.preview_focused, "F3", "image-x-generic", None,
                                        "Show the image without downloading it (F3, Space or double-click)")
        self.act_view_details = self._action("&Details", lambda: self.set_view_mode(DETAILS), "Ctrl+1",
                                             "view-list-details")
        self.act_view_icons = self._action("&Icons (Image Thumbnails)", lambda: self.set_view_mode(ICONS), "Ctrl+2",
                                           "view-list-icons")
        for action in (self.act_view_details, self.act_view_icons):
            action.setCheckable(True)
        self.act_copy_path = self._action("Copy &Path", self.copy_path, None, "edit-copy")
        self.act_copy_url = self._action("Copy sftp:// &URL", self.copy_url, None, "edit-copy")
        self.act_open_folder = self._action("Open Containing &Folder", self.open_containing_folder, None, "folder-open")
        self.act_terminal = self._action("Open SSH &Terminal Here", self.open_terminal, "Ctrl+P", "utilities-terminal",
                                         None, "Open a terminal with an SSH session in this remote folder (Ctrl+P)")

    def _create_menus(self):
        bar = self.menuBar()
        m = bar.addMenu("&Session")
        m.addActions([self.act_login, self.act_new_tab, self.act_disconnect, self.act_close_tab])
        m.addSeparator()
        m.addAction(self.act_terminal)
        m.addSeparator()
        m.addAction(self.act_quit)
        m = bar.addMenu("&Files")
        m.addActions([self.act_preview, self.act_edit, self.act_copy, self.act_copy_to, self.act_upload,
                      self.act_download])
        m.addSeparator()
        m.addActions([self.act_rename, self.act_delete, self.act_delete_permanently, self.act_mkdir, self.act_props])
        m = bar.addMenu("&Commands")
        m.addActions([self.act_compare, self.act_compare_recursive])
        m.addSeparator()
        m.addActions([self.act_sync, self.act_keep_up])
        m = bar.addMenu("&View")
        m.addActions([self.act_view_details, self.act_view_icons])
        m.aboutToShow.connect(self._update_view_actions)
        m.addSeparator()
        m.addAction(self.act_refresh)
        m.addAction(self.act_show_hidden)
        m.addSeparator()
        m.addAction(self.act_f5_asks)
        m.addAction(self.transfer_dock.toggleViewAction())
        m = bar.addMenu("&Help")
        m.addAction(self.act_about)

    def _create_toolbar(self):
        tb = QToolBar("Main")
        tb.setObjectName("main_toolbar")
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        tb.addActions([self.act_login, self.act_disconnect])
        tb.addSeparator()
        tb.addActions([self.act_upload, self.act_download])
        tb.addSeparator()
        tb.addActions([self.act_edit, self.act_rename, self.act_delete, self.act_mkdir, self.act_props])
        tb.addSeparator()
        tb.addAction(self.act_refresh)
        self.addToolBar(tb)

    def _context_menu(self, panel: FilePanel, pos):
        """``pos`` is a global position."""
        self._set_active(panel)
        menu = QMenu(self)
        focused = panel.focused_entry()
        if focused is not None and is_image(focused):
            menu.addAction(self.act_preview)
        if panel is self.local:
            menu.addActions([self.act_edit, self.act_upload])
        else:
            menu.addActions([self.act_edit, self.act_download])
        menu.addSeparator()
        menu.addActions([self.act_rename, self.act_delete])
        if panel is self.local:
            menu.addAction(self.act_delete_permanently)
        menu.addActions([self.act_mkdir, self.act_props])
        menu.addSeparator()
        menu.addAction(self.act_copy_path)
        if panel is self.local:
            menu.addAction(self.act_open_folder)
        else:
            menu.addActions([self.act_copy_url, self.act_terminal])
        menu.addSeparator()
        view = menu.addMenu("&View")
        self._update_view_actions()
        view.addActions([self.act_view_details, self.act_view_icons])
        menu.addAction(self.act_refresh)
        menu.exec(pos)

    # ------------------------------------------------------------------ state

    def _set_active(self, panel: FilePanel):
        tab = self._tab_of(panel)
        tab.active_panel = panel
        tab.local.set_active(panel is tab.local)
        tab.remote.set_active(panel is tab.remote)

    def _update_state(self):
        if not self._ready:
            return
        for index in range(self.tab_widget.count()):
            tab = self._tab_at(index)
            self.tab_widget.setTabText(index, tab.title())
            self.tab_widget.setTabToolTip(index, tab.keep_up and f"Keeping {tab.keep_up['remote']} up to date" or "")
        keep_up = self.tab.keep_up
        self.act_keep_up.setChecked(bool(keep_up))
        self.keep_up_label.setVisible(bool(keep_up))
        if keep_up:
            self.keep_up_label.setText(f"⟳ Keeping {keep_up['remote']} up to date")
            self.keep_up_label.setToolTip(f"Local changes in {keep_up['local']} are uploaded to {keep_up['remote']}. "
                                          f"Commands > Keep Remote Folder Up to Date turns it off.")
        connected = self.session.is_connected()
        for action in (self.act_disconnect, self.act_upload, self.act_download, self.act_copy, self.act_copy_to,
                       self.act_compare, self.act_sync, self.act_keep_up, self.act_copy_url, self.act_terminal):
            action.setEnabled(connected)
        self.remote.setEnabled(connected)
        if connected:
            who = f"{self.session.username}@{self.session.host}"
            if self.session.port != 22:
                who += f":{self.session.port}"
            via = f"  via {', '.join(self.session.jump_hosts)}" if self.session.jump_hosts else ""
            self.connection_label.setText(f"SFTP  {who}{via}")
            self.setWindowTitle(f"{who} - {APP_NAME}")
        else:
            self.connection_label.setText("Not connected")
            self.setWindowTitle(APP_NAME)

    def _ensure_connected(self) -> bool:
        if self.session.is_connected():
            return True
        if self.session.sftp is not None:  # the connection dropped
            self.disconnect_session()
            QMessageBox.warning(self, APP_NAME, "The connection to the server was lost.")
        else:
            QMessageBox.information(self, APP_NAME, "Not connected. Use Session > New Session to connect.")
        return False

    # Small wrappers so dialogs can be replaced in tests.
    def confirm(self, title: str, text: str) -> bool:
        return QMessageBox.question(self, title, text) == QMessageBox.StandardButton.Yes

    def ask_text(self, title: str, label: str, text: str = "") -> Optional[str]:
        value, ok = QInputDialog.getText(self, title, label, text=text)
        return value if ok else None

    def ask_password(self, title: str, label: str) -> Optional[str]:
        value, ok = QInputDialog.getText(self, title, label, QLineEdit.EchoMode.Password)
        return value if ok else None

    def show_error(self, title: str, text: str) -> None:
        QMessageBox.critical(self, title, text)

    def ask_choice(self, title: str, text: str, choices: List[Tuple[str, str]], icon=QMessageBox.Icon.Question) -> str:
        """Ask with custom buttons; ``choices`` are (answer, button text). The last one is the Escape answer."""
        box = QMessageBox(icon, title, text, parent=self)
        buttons = {}
        for answer, label in choices:
            buttons[box.addButton(label, QMessageBox.ButtonRole.ActionRole)] = answer
        escape = next(b for b, a in buttons.items() if a == choices[-1][0])
        box.setEscapeButton(escape)
        box.setDefaultButton(next(iter(buttons)))
        box.exec()
        return buttons.get(box.clickedButton(), choices[-1][0])

    def ask_transfer_error(self, title: str, path: str, message: str) -> str:
        """A file in a batch failed: RETRY, SKIP, SKIP_ALL or ABORT."""
        return self.ask_choice(f"{title} - error", f"Could not copy '{path}':\n\n{message}",
                               [(RETRY, "Retry"), (SKIP, "Skip"), (SKIP_ALL, "Skip all"), (ABORT, "Abort")],
                               QMessageBox.Icon.Warning)

    def ask_conflict(self, conflict: Conflict, upload: bool) -> Tuple[str, bool]:
        """A file exists at the target: (action, apply to all remaining). Closing the dialog cancels."""
        dialog = ConflictDialog(conflict, upload, self)
        if not dialog.exec():
            return CANCEL_TRANSFER, False
        return dialog.result_choice()

    def _conflict_handler(self, upload: bool):
        """on_conflict callback for a transfer running in the queue thread: asks on the GUI thread."""
        return lambda conflict: self.gui.call(lambda: self.ask_conflict(conflict, upload))

    def ask_edit_conflict(self, remote_path: str, deleted: bool) -> str:
        """The remote copy of an edited file changed meanwhile: OVERWRITE, RELOAD or CANCEL."""
        if deleted:
            return self.ask_choice("File deleted on the server",
                                   f"'{remote_path}' was deleted on the server while you were editing it.\n\n"
                                   f"Upload your version anyway?",
                                   [(OVERWRITE, "Upload mine"), (CANCEL, "Cancel")], QMessageBox.Icon.Warning)
        return self.ask_choice("File changed on the server",
                               f"'{remote_path}' was changed on the server after you opened it.\n\n"
                               f"Overwrite it with your version, or download their version and reopen it "
                               f"(your changes are then lost)?",
                               [(OVERWRITE, "Overwrite"), (RELOAD, "Download theirs and reopen"), (CANCEL, "Cancel")],
                               QMessageBox.Icon.Warning)

    # ------------------------------------------------------------------ session

    def show_login(self, initial: Optional[dict] = None):
        if self.busy:
            return
        if initial is None and self.last_login and not self.last_login.get("site"):
            # Reopen an unsaved session with what was typed last time (kept in memory only).
            initial = self.last_login
        dialog = LoginDialog(self.site_store, self, initial=initial)
        if dialog.exec():
            self.last_login = dialog.params()
            self.open_session(self.last_login)

    def open_session(self, params: dict) -> bool:
        """Connect in the current tab, or in a new tab if this one is already connected."""
        new_tab = None
        if self.session.is_connected():
            new_tab = self.add_tab()
        ok = self.connect_to(params)
        if not ok and new_tab is not None and new_tab in self.tabs and len(self.tabs) > 1:
            self.close_tab(self.tab_widget.indexOf(new_tab.splitter), ask=False)
        return ok

    def new_tab(self) -> None:
        """Ctrl+T: an empty tab, then the login dialog."""
        if self.busy:
            return
        self.add_tab()
        self._update_state()
        self.show_login()

    def connect_to(self, params: dict) -> bool:
        if self.busy:
            return False
        if not self.disconnect_session():
            return False
        params = dict(params)
        original = dict(params)
        who = f"{params.get('username') or ssh_lookup(params['host']).user}@{params['host']}"
        password_prompts = 0
        while True:
            self.busy = True

            # Port 22 is the login dialog's default, so let ~/.ssh/config choose then.
            port = params.get("port") or 22
            port = None if port == 22 else port

            def work(worker):
                self.session.connect(params["host"], port, params.get("username", ""),
                                     params.get("password") or None, params.get("key_file") or None,
                                     params.get("passphrase") or None)
                if worker.cancel_event.is_set():
                    self.session.disconnect()
                    raise TransferCancelled()

            _result, error = run_worker_modal(self, f"Connecting to {params['host']}", work)
            self.busy = False
            if isinstance(error, UnknownHostKey):
                text = (
                    f"The server's host key was not found in the cache. You have no guarantee that the server "
                    f"is the computer you think it is.\n\n"
                    f"Server:  {error.hostname}\nKey type:  {error.key_type}\nFingerprint:  {error.fingerprint}\n\n"
                    f"If you trust this host, press Yes to add the key to the cache and carry on connecting."
                )
                if not self.confirm("Warning - Unknown host key", text):
                    return False
                trust_host_key(error.hostname, error.key, self.session.known_hosts_path)
                continue
            if isinstance(error, paramiko.BadHostKeyException):
                self.show_error(
                    "WARNING - POTENTIAL SECURITY BREACH",
                    f"The server's host key does not match the one cached for {error.hostname}.\n"
                    f"This could mean someone is intercepting the connection, or the server was reinstalled.\n\n"
                    f"Expected: {error.expected_key.get_name()}\nReceived: {error.key.get_name()}\n\n"
                    f"The connection was refused. If the change is legitimate, remove the old key from "
                    f"~/.ssh/known_hosts or {self.session.known_hosts_path}.",
                )
                return False
            if isinstance(error, TransferCancelled):
                self.statusBar().showMessage("Connection cancelled", 5000)
                return False
            if isinstance(error, paramiko.PasswordRequiredException):
                passphrase = self.ask_password("Key passphrase", f"Passphrase for key '{params.get('key_file')}':")
                if passphrase is None:
                    return False
                params["passphrase"] = passphrase
                continue
            if _is_auth_failure(error) and password_prompts < 3:
                password_prompts += 1
                note = "Access denied.\n\n" if params.get("password") else ""
                password = self.ask_password("Password", f"{note}Password for {who}:")
                if password is None:
                    return False
                params["password"] = password
                continue
            if _is_auth_failure(error):
                self.show_error("Authentication failed", f"Access denied for user '{params.get('username')}'.\n\n{error}")
                return False
            if error is not None:
                self.show_error("Connection failed", f"Could not connect to {params['host']}:\n{error}")
                return False
            break

        self.tab.site = params.get("site") or ""
        self._update_state()
        if params.get("site") and (params.get("password") != original.get("password")
                                   or params.get("passphrase") != original.get("passphrase")):
            self._remember_prompted_secrets(params)
        self.last_login = params
        remote_dir = params.get("remote_dir") or self.session.home
        self.remote.navigate(remote_dir, on_error=lambda: self.remote.navigate(self.session.home))
        local_dir = os.path.expanduser(params.get("local_dir") or "")
        if local_dir and os.path.isdir(local_dir):
            self.local.navigate(local_dir)
        self.statusBar().showMessage(f"Connected to {self.session.host}", 5000)
        return True

    def _remember_prompted_secrets(self, params: dict) -> None:
        """Update a saved site's stored password/passphrase with ones typed at a prompt."""
        site = next((s for s in self.site_store.load() if s.name == params["site"]), None)
        if site is None or not (site.save_password or site.save_passphrase):
            return
        self.site_store.update_secrets(
            site.name,
            site.save_password, params.get("password") or self.site_store.password(site),
            site.save_passphrase, params.get("passphrase") or self.site_store.passphrase(site),
        )

    def disconnect_session(self) -> bool:
        """Disconnect the current tab, after asking if transfers are still queued (they are cancelled)."""
        if self.busy:
            return False
        tab = self.tab
        active = tab.queue.active_jobs()
        if active and not self.confirm("Disconnect",
                                       f"{len(active)} transfer(s) are still queued or running.\n\n"
                                       f"Disconnect and cancel them?"):
            return False
        self._shutdown_tab(tab)
        tab.site = ""
        tab.remote.clear()
        self._update_state()
        return True

    # ------------------------------------------------------------------ transfer queue

    def _ask_job_error(self, job: TransferJob, path: str, error: BaseException) -> str:
        """Per-file error in a queued transfer: ask on the GUI thread (Retry/Skip/Skip all/Abort)."""
        if job.cancel_event.is_set() or self._closing:
            return ABORT  # cancelled (or its tab closed): nobody to ask
        title = _TITLES.get(job.kind, "Transfer")
        return self.gui.call(lambda: self.ask_transfer_error(title, path, error_text(error)))

    def _enqueue(self, kind: str, sources: List[str], destination: str, run, front: bool = False,
                 after: Optional[Callable[[TransferJob], None]] = None, label: str = "",
                 tab: Optional[SessionTab] = None) -> TransferJob:
        """Queue a transfer in ``tab`` (the current one by default).

        ``run(job, ctx)`` gets the tab's transfer channel through closures; ``after`` runs on
        the GUI thread once the job has finished (in any way).
        """
        tab = tab or self.tab

        def finished(job: TransferJob) -> None:
            if self._closing or tab not in self.tabs:
                return
            self._report_job(job, tab)
            if after is not None:
                after(job)

        job = TransferJob(kind, list(sources), destination, run, on_finished=finished, label=label)
        return tab.queue.add(job, front=front)

    def _report_job(self, job: TransferJob, tab: SessionTab) -> None:
        title = _TITLES.get(job.kind, "Transfer")
        what = self._describe(job.sources)
        if job.status == CANCELLED:
            copied = job.result.copied if isinstance(job.result, TransferResult) else 0
            self.statusBar().showMessage(f"{title} {what}: cancelled after {copied} file(s)", 5000)
        elif job.status == FAILED:
            if isinstance(job.error, TransferAborted):
                self.show_error(f"{title} stopped", f"{job.error.result.summary()}\n\nStopped at: {job.error}")
            else:
                self.show_error(f"{title} failed", error_text(job.error))
        elif isinstance(job.result, TransferResult) and job.result.skipped:
            self.show_error(f"{title} finished with errors", job.result.summary())
        elif isinstance(job.result, TransferResult):
            left = f", {len(job.result.left_alone)} left as they were" if job.result.left_alone else ""
            self.statusBar().showMessage(
                f"{title} {what} to {job.destination}: {job.result.copied} file(s) copied{left}", 5000)
        tab.schedule_refresh()

    def _on_job_removed(self, tab: SessionTab, job: TransferJob) -> None:
        if tab in self.tabs:
            tab.transfer_panel.remove_job(job)

    def _on_job_changed(self, tab: SessionTab, job: TransferJob) -> None:
        if self._closing or tab not in self.tabs:
            return
        tab.transfer_panel.update_job(job)
        done = total = count = 0
        for t in self.tabs:  # the status bar shows all tabs together
            d, tt, c = t.queue.overall_progress()
            done, total, count = done + d, total + tt, count + c
        if count:
            self.transfer_progress.setVisible(True)
            self.transfer_progress.setValue(int(done * 1000 / total) if total else 0)
            self.transfer_progress.setFormat(f"{count} transfer(s)  %p%")
        else:
            self.transfer_progress.setVisible(False)

    def wait_for_transfers(self, timeout: float = 30.0) -> bool:
        """Process events until the queue is idle and its results are shown (tests and scripts)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            QCoreApplication.processEvents()
            if all(t.queue.is_idle() for t in self.tabs):
                for _ in range(5):  # deliver the queued "finished" notifications
                    QCoreApplication.processEvents()
                    time.sleep(0.005)
                if all(t.queue.is_idle() for t in self.tabs):
                    for t in self.tabs:
                        if t.refresh_timer.isActive():  # don't wait out the refresh delay
                            t.refresh_timer.stop()
                            t._refresh_now()
                        t.remote.wait_idle()
                    return True
            time.sleep(0.005)
        return False

    # ------------------------------------------------------------------ transfers

    def _set_f5_asks(self, checked: bool) -> None:
        self.settings.setValue("f5_asks_target", checked)

    def transfer_active(self, ask_target: Optional[bool] = None):
        """F5: copy to the other panel's folder straight away (unless the preference says to ask).

        Shift+F5 always asks for the target folder.
        """
        if ask_target is None:
            ask_target = self.act_f5_asks.isChecked()
        if self.active_panel is self.local:
            self.upload_selected(ask_target)
        else:
            self.download_selected(ask_target)

    def upload_selected(self, ask_target: bool = True):
        paths = [e.path for e in self.local.target_entries()]
        if paths:
            self.upload(paths, self.remote.current_path, ask_target=ask_target)

    def download_selected(self, ask_target: bool = True):
        paths = [e.path for e in self.remote.target_entries()]
        if paths:
            self.download(paths, self.local.current_path, ask_target=ask_target)

    def _on_drop_remote(self, paths, source_side, target):
        if source_side == "local":
            self.upload(paths, target or self.remote.current_path, ask_target=False)

    def _on_drop_local(self, paths, source_side, target):
        if source_side == "remote":
            self.download(paths, target or self.local.current_path, ask_target=False)

    def _describe(self, paths) -> str:
        if len(paths) == 1:
            return f"'{os.path.basename(paths[0].rstrip('/'))}'"
        return f"{len(paths)} items"

    def upload(self, paths: List[str], remote_dir: str, ask_target: bool = True) -> bool:
        """Queue an upload. Returns True if it was queued."""
        if self.busy or not paths or not self._ensure_connected():
            return False
        if ask_target:
            remote_dir = self.ask_text("Upload", f"Upload {self._describe(paths)} to remote directory:", remote_dir)
            if not remote_dir:
                return False
            remote_dir = self.remote.resolve(remote_dir.strip())

        tab = self.tab

        def run(job: TransferJob, ctx: JobContext):
            channel = tab.transfer_channel()
            try:
                channel.stat(remote_dir)
            except Exception as exc:  # noqa: BLE001
                raise OSError(f"Cannot open remote directory '{remote_dir}':\n{error_text(exc)}") from exc
            # Folders are merged; each existing file is asked about (ConflictDialog).
            return channel.upload(paths, remote_dir, ctx.progress, ctx.cancel_event,
                                  on_error=ctx.error_callback, on_conflict=self._conflict_handler(True))

        self._enqueue(UPLOAD, paths, remote_dir, run)
        return True

    def download(self, paths: List[str], local_dir: str, ask_target: bool = True) -> bool:
        """Queue a download. Returns True if it was queued."""
        if self.busy or not paths or not self._ensure_connected():
            return False
        if ask_target:
            local_dir = self.ask_text("Download", f"Download {self._describe(paths)} to local directory:", local_dir)
            if not local_dir:
                return False
            local_dir = self.local.resolve(local_dir.strip())
        if not os.path.isdir(local_dir):
            self.show_error("Download failed", f"Local directory '{local_dir}' does not exist.")
            return False

        tab = self.tab

        def run(job: TransferJob, ctx: JobContext):
            return tab.transfer_channel().download(paths, local_dir, ctx.progress, ctx.cancel_event,
                                                      on_error=ctx.error_callback,
                                                      on_conflict=self._conflict_handler(False))

        self._enqueue(DOWNLOAD, paths, local_dir, run)
        return True

    # ------------------------------------------------------------------ conveniences

    def toggle_hidden(self, checked: bool) -> None:
        """Ctrl+H: show or hide dot files in every panel (remembered)."""
        self.show_hidden = checked
        self.settings.setValue("show_hidden", checked)
        for tab in self.tabs:
            tab.local.set_show_hidden(checked)
            tab.remote.set_show_hidden(checked)

    def view_mode(self, side: str) -> str:
        """The view (Details or Icons) last chosen for the local or the remote panel."""
        return self.settings.value(f"view_mode/{side}", DETAILS, type=str)

    def _remember_view_mode(self, panel: FilePanel, mode: str) -> None:
        self.settings.setValue(f"view_mode/{panel.side}", mode)
        self._update_view_actions()

    def set_view_mode(self, mode: str) -> None:
        """Ctrl+1 / Ctrl+2: Details or Icons for the active panel (remembered for that side)."""
        self.active_panel.set_view_mode(mode, by_user=True)
        self.active_panel.view().setFocus()

    def _update_view_actions(self) -> None:
        mode = self.active_panel.view_mode
        self.act_view_details.setChecked(mode == DETAILS)
        self.act_view_icons.setChecked(mode == ICONS)

    def preview_focused(self) -> None:
        panel = self.active_panel
        entry = panel.focused_entry()
        if entry is None or not is_image(entry):
            self.statusBar().showMessage("Select an image to preview it", 4000)
            return
        self.preview_image(panel, entry)

    def preview_image(self, panel: FilePanel, entry: FileEntry) -> None:
        """Show an image (and let the user page through the folder's others) without downloading it."""
        if panel.side == "remote" and not self._ensure_connected():
            return
        entries = panel.preview_entries()
        index = next((i for i, e in enumerate(entries) if e.path == entry.path), None)
        if index is None:
            entries, index = [entry], 0
        if self._preview is None:
            self._preview = ImagePreview(self)
        self._preview.show_entries(panel, entries, index)

    def _paths_for_copy(self, panel: FilePanel) -> List[str]:
        entries = panel.target_entries()
        return [e.path for e in entries] if entries else ([panel.current_path] if panel.current_path else [])

    def copy_path(self) -> None:
        paths = self._paths_for_copy(self.active_panel)
        if paths:
            QApplication.clipboard().setText("\n".join(paths))
            self.statusBar().showMessage("Copied " + ("the path" if len(paths) == 1 else f"{len(paths)} paths"), 3000)

    def copy_url(self) -> None:
        if self.active_panel is not self.remote or not self.session.is_connected():
            return
        s = self.session
        urls = [sftp_url(s.username, s.hostname or s.host, s.port, p) for p in self._paths_for_copy(self.remote)]
        if urls:
            QApplication.clipboard().setText("\n".join(urls))
            self.statusBar().showMessage("Copied the sftp:// URL", 3000)

    def open_containing_folder(self) -> None:
        if self.active_panel is self.local and self.local.current_path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.local.current_path))

    def open_terminal(self) -> None:
        """Start the user's terminal with ``ssh`` into the current (or focused) remote folder."""
        if not self._ensure_connected():
            return
        entry = self.remote.focused_entry() if self.active_panel is self.remote else None
        path = entry.path if entry is not None and entry.is_dir else (self.remote.current_path or self.session.home)
        s = self.session
        command = ssh_command(s.username, s.host, s.port, path, s.jump_hosts)
        try:
            self.launch(terminal_argv(command))
        except (OSError, ValueError) as exc:
            self.show_error("Open SSH terminal", f"Could not start a terminal:\n{exc}")

    def launch(self, argv: List[str]) -> None:
        """Start a program in the background (replaced in tests)."""
        subprocess.Popen(argv, start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ------------------------------------------------------------------ compare and synchronize

    def _in_background(self, fn, done: Callable[[object, Optional[BaseException]], None]) -> None:
        """Run fn() in a worker thread; done(result, error) runs on the GUI thread."""
        worker = Worker(lambda _w: fn(), self)
        worker.succeeded.connect(lambda result: done(result, None))
        worker.failed.connect(lambda error: done(None, error))
        self._workers.add(worker)
        worker.finished.connect(lambda: (self._workers.discard(worker), worker.deleteLater()))
        worker.start()

    def wait_for_background(self, timeout: float = 30.0) -> None:
        """Process events until background comparisons have finished (tests)."""
        deadline = time.monotonic() + timeout
        while self._workers and time.monotonic() < deadline:
            QCoreApplication.processEvents()
            time.sleep(0.005)
        QCoreApplication.processEvents()

    def _set_compare_recursive(self, checked: bool) -> None:
        self.settings.setValue("compare_recursive", checked)

    def compare_directories(self) -> None:
        """Mark what differs between the two panels' folders (in the background)."""
        if not self._ensure_connected() or not self.remote.current_path:
            return
        tab = self.tab
        local_dir, remote_dir = tab.local.current_path, tab.remote.current_path
        recursive = self.act_compare_recursive.isChecked()
        self.statusBar().showMessage("Comparing folders…")

        def compare():
            return sync.compare_trees(sync.walk_local(local_dir, recursive),
                                      sync.walk_remote(tab.session, remote_dir, recursive))

        def done(differences, error):
            if error is not None:
                self.show_error("Compare directories", f"Could not compare the folders:\n{error_text(error)}")
                return
            if tab not in self.tabs:
                return
            marks = sync.top_level_marks(differences)
            tab.local.set_marks(local_dir, marks)
            tab.remote.set_marks(remote_dir, marks)
            count = sum(1 for d in differences if d.kind not in (sync.SAME, sync.DIFFERS_INSIDE))
            self.statusBar().showMessage(
                "The folders are the same" if not count else f"{count} difference(s) found", 8000)

        self._in_background(compare, done)

    def plan_synchronization(self, local_dir: str, remote_dir: str, direction: str, recursive: bool,
                             delete_extra: bool, session: Optional[RemoteSession] = None) -> List[sync.SyncAction]:
        """Work out what a synchronization would do (blocking: call it off the GUI thread)."""
        differences = sync.compare_trees(sync.walk_local(local_dir, recursive),
                                         sync.walk_remote(session or self.session, remote_dir, recursive))
        return sync.plan_sync(differences, local_dir, remote_dir, direction, delete_extra)

    def ask_sync(self, local_dir: str, remote_dir: str) -> Optional[List[sync.SyncAction]]:
        """Show the Synchronize dialog; returns the actions to run, or None."""
        session = self.session

        def planner(direction, recursive, delete_extra, done):
            self._in_background(lambda: self.plan_synchronization(
                local_dir, remote_dir, direction, recursive, delete_extra, session), done)

        dialog = SyncDialog(local_dir, remote_dir, planner, self)
        return dialog.planned() if dialog.exec() else None

    def synchronize(self) -> None:
        if not self._ensure_connected() or not self.remote.current_path:
            return
        actions = self.ask_sync(self.local.current_path, self.remote.current_path)
        if actions:
            self.run_sync(actions)

    def run_sync(self, actions: List[sync.SyncAction]) -> bool:
        """Queue the planned actions: copies first, then deletes (after a loud confirmation)."""
        deletes = [a for a in actions if a.op in (sync.DELETE_LOCAL, sync.DELETE_REMOTE)]
        if deletes:
            shown = "\n".join(a.describe() for a in deletes[:15]) + ("\n..." if len(deletes) > 15 else "")
            remote = any(a.op == sync.DELETE_REMOTE for a in deletes)
            if not self.confirm("Delete files?",
                                f"Synchronizing will DELETE {len(deletes)} item(s) that are not in the source:\n\n"
                                f"{shown}\n\n" + ("Deletes on the server are permanent and cannot be undone. "
                                                    if remote else "Local items go to the trash. ") +
                                "Continue?"):
                return False
        tab = self.tab
        for folder, sources in sync.group_by_folder(actions, sync.UPLOAD).items():
            def run(job, ctx, folder=folder, sources=sources):
                channel = tab.transfer_channel()
                _ensure_remote_dirs(channel, folder)
                return channel.upload(sources, folder, ctx.progress, ctx.cancel_event, on_error=ctx.error_callback)
            self._enqueue(UPLOAD, sources, folder, run)
        for folder, sources in sync.group_by_folder(actions, sync.DOWNLOAD).items():
            def run(job, ctx, folder=folder, sources=sources):
                os.makedirs(folder, exist_ok=True)
                return tab.transfer_channel().download(sources, folder, ctx.progress, ctx.cancel_event,
                                                       on_error=ctx.error_callback)
            self._enqueue(DOWNLOAD, sources, folder, run)
        for folder, paths in sync.group_by_folder(actions, sync.DELETE_REMOTE).items():
            self._enqueue(DELETE, paths, folder,
                          lambda job, ctx, paths=paths: tab.transfer_channel().delete(paths, ctx.cancel_event))
        for folder, paths in sync.group_by_folder(actions, sync.DELETE_LOCAL).items():
            self._enqueue(DELETE, paths, folder, lambda job, ctx, paths=paths: _trash_all(paths),
                          label=f"{len(paths)} local item(s) in {folder} (to the trash)")
        return True

    # -- keep remote folder up to date

    def toggle_keep_up_to_date(self, checked: bool) -> None:
        tab = self.tab
        if not checked:
            self._stop_keep_up(tab)
            return
        local_dir, remote_dir = tab.local.current_path, tab.remote.current_path
        if not self._ensure_connected() or not remote_dir or not self.confirm(
                "Keep remote folder up to date",
                f"While this is on, files you change or add in\n{local_dir}\nare uploaded to\n{remote_dir}\n"
                f"automatically. Deleting files locally does not delete them on the server.\n\nTurn it on?"):
            self.act_keep_up.setChecked(False)
            return
        tab.keep_up = {"local": local_dir, "remote": remote_dir, "snapshot": sync.snapshot_local(local_dir)}
        self._watch_keep_up_tree(tab)
        self._update_state()

    def _watch_keep_up_tree(self, tab: SessionTab, limit: int = 20000) -> None:
        state = tab.keep_up
        paths = [state["local"]] + [os.path.join(state["local"], *rel.split("/")) for rel in state["snapshot"]]
        watched = set(tab.keep_watcher.files()) | set(tab.keep_watcher.directories())
        new = [p for p in paths[:limit] if p not in watched]
        if new:
            tab.keep_watcher.addPaths(new)

    def _stop_keep_up(self, tab: Optional[SessionTab] = None) -> None:
        tab = tab or self.tab
        tab.keep_up = None
        tab.keep_timer.stop()
        watched = tab.keep_watcher.files() + tab.keep_watcher.directories()
        if watched:
            tab.keep_watcher.removePaths(watched)
        self._update_state()

    def _upload_keep_up_changes(self, tab: SessionTab) -> None:
        state = tab.keep_up
        if state is None or tab not in self.tabs or not tab.session.is_connected():
            return
        after = sync.snapshot_local(state["local"])
        changed = sync.changed_since(state["snapshot"], after)
        state["snapshot"] = after
        self._watch_keep_up_tree(tab)
        groups: Dict[str, List[str]] = {}
        for rel in changed:
            parent = posixpath.dirname(rel)
            remote_folder = posixpath.join(state["remote"], parent) if parent else state["remote"]
            groups.setdefault(remote_folder, []).append(os.path.join(state["local"], *rel.split("/")))
        for folder, sources in groups.items():
            def run(job, ctx, folder=folder, sources=sources):
                channel = tab.transfer_channel()
                _ensure_remote_dirs(channel, folder)
                return channel.upload(sources, folder, ctx.progress, ctx.cancel_event, on_error=ctx.error_callback)
            self._enqueue(UPLOAD, sources, folder, run, tab=tab)

    # ------------------------------------------------------------------ file commands

    def refresh_active(self):
        self.local.refresh()
        if self.session.is_connected():
            self.remote.refresh()

    def _remote_ok(self, panel: FilePanel) -> bool:
        return panel is self.local or (not self.busy and self._ensure_connected())

    def create_folder(self):
        panel = self.active_panel
        if not panel.current_path or not self._remote_ok(panel):
            return
        name = self.ask_text("Create folder", "New folder name:", "New folder")
        if not name or not name.strip():
            return
        name = name.strip()
        if "/" in name or name in (".", ".."):
            self.show_error("Create folder", "Invalid folder name.")
            return
        path = panel.join(panel.current_path, name)
        try:
            if panel is self.local:
                os.mkdir(path)
            else:
                self.session.mkdir(path)
        except Exception as exc:  # noqa: BLE001
            self.show_error("Create folder", f"Cannot create folder '{name}':\n{exc}")
            return
        panel.navigate(panel.current_path, [name])

    def rename_focused(self):
        panel = self.active_panel
        entry = panel.focused_entry()
        if entry is None or not self._remote_ok(panel):
            return
        new_name = self.ask_text("Rename", f"Rename '{entry.name}' to:", entry.name)
        if not new_name or new_name.strip() == entry.name:
            return
        new_name = new_name.strip()
        if "/" in new_name or new_name in (".", ".."):
            self.show_error("Rename", "Invalid name.")
            return
        if new_name in panel.entry_names():
            self.show_error("Rename", f"'{new_name}' already exists.")
            return
        new_path = panel.join(panel.current_path, new_name)
        try:
            if panel is self.local:
                os.rename(entry.path, new_path)
            else:
                self.session.rename(entry.path, new_path)
        except Exception as exc:  # noqa: BLE001
            self.show_error("Rename", f"Cannot rename '{entry.name}':\n{exc}")
            return
        panel.navigate(panel.current_path, [new_name])

    def delete_selected(self):
        """Delete: local items go to the trash, remote ones are deleted permanently."""
        self._delete(permanent=False)

    def delete_permanently(self):
        """Shift+Delete: delete without using the trash."""
        self._delete(permanent=True)

    def _delete(self, permanent: bool):
        panel = self.active_panel
        entries = panel.target_entries()
        if not entries or not self._remote_ok(panel):
            return
        what = f"'{entries[0].name}'" if len(entries) == 1 else f"{len(entries)} items"
        paths = [e.path for e in entries]
        if panel is not self.local:
            if not self.confirm("Confirm delete",
                                f"Permanently delete {what} from the remote server?\n\n"
                                f"This cannot be undone: the server has no trash. "
                                f"Folders are deleted with all their contents."):
                return
            tab = self.tab
            self._enqueue(DELETE, paths, self.remote.current_path,
                          lambda job, ctx: tab.transfer_channel().delete(paths, ctx.cancel_event))
            return
        if permanent:
            if not self.confirm("Confirm delete", f"Permanently delete {what} from the local side?\n"
                                                  f"Folders are deleted with all their contents."):
                return
            failed = paths
        else:
            if not self.confirm("Confirm delete", f"Move {what} to the trash?"):
                return
            failed = [p for p in paths if not move_to_trash(p)]
            if failed:
                names = "\n".join(os.path.basename(p) for p in failed[:10]) + ("\n..." if len(failed) > 10 else "")
                if not self.confirm("Cannot move to trash",
                                    f"These items could not be moved to the trash (this file system may not "
                                    f"have one):\n\n{names}\n\nDelete them permanently instead? "
                                    f"This cannot be undone."):
                    panel.refresh()
                    return
        try:
            delete_local(failed)
        except Exception as exc:  # noqa: BLE001
            self.show_error("Delete", str(exc))
        panel.refresh()

    def show_properties(self):
        panel = self.active_panel
        entry = panel.focused_entry()
        if entry is None or not self._remote_ok(panel):
            return
        dialog = PropertiesDialog(entry, panel.current_path, self)
        if not dialog.exec() or not dialog.changed():
            return
        try:
            if panel is self.local:
                os.chmod(entry.path, dialog.mode())
            else:
                self.session.chmod(entry.path, dialog.mode())
        except Exception as exc:  # noqa: BLE001
            self.show_error("Properties", f"Cannot change permissions:\n{exc}")
        panel.refresh()

    def show_about(self):
        QMessageBox.about(
            self, f"About {APP_NAME}",
            f"<b>{APP_NAME} {__version__}</b><br>A WinSCP-style SFTP client for Linux and macOS.<br><br>"
            f"<a href='https://github.com/narl3yyy-svg/LXSCP'>github.com/narl3yyy-svg/LXSCP</a><br>"
            f"&copy; narl3yyy-svg - MIT License",
        )

    # ------------------------------------------------------------------ open / edit

    def edit_focused(self):
        panel = self.active_panel
        entry = panel.focused_entry()
        if entry is None:
            return
        if entry.is_dir:
            panel.navigate(entry.path)
        else:
            self._open_file(panel, entry)

    def _open_file(self, panel: FilePanel, entry: FileEntry):
        if panel is self.local:
            QDesktopServices.openUrl(QUrl.fromLocalFile(entry.path))
            return
        if self.busy or not self._ensure_connected():
            return
        tmp_dir = tempfile.mkdtemp(prefix="lxscp-edit-")
        self.edit_dirs.append(tmp_dir)
        tab = self.tab

        def run(job, ctx):
            channel = tab.transfer_channel()
            channel.download([entry.path], tmp_dir, ctx.progress, ctx.cancel_event)
            return channel.stat(entry.path)

        def opened(job):
            if job.status != DONE:
                return
            local_path = os.path.join(tmp_dir, entry.name)
            self.edited[local_path] = entry.path
            self.edit_owner[local_path] = tab
            self.edit_mtimes[local_path] = os.path.getmtime(local_path)
            self.edit_remote_state[local_path] = (job.result.mtime, job.result.size)
            self.watcher.addPath(local_path)
            QDesktopServices.openUrl(QUrl.fromLocalFile(local_path))
            self.statusBar().showMessage(
                f"Editing {entry.name}: changes are uploaded to {entry.path} when you save", 8000)

        # Opening a file is something the user waits for: put it before other transfers.
        self._enqueue(DOWNLOAD, [entry.path], tmp_dir, run, front=True, after=opened,
                      label=f"{entry.name} (opening for editing)", tab=tab)

    def _on_edited_file_changed(self, path: str):
        self._pending_uploads.add(path)
        self._edit_timer.start()

    def _upload_edited_files(self):
        if self.busy:  # connecting: try again afterwards
            self._edit_timer.start()
            return
        pending, self._pending_uploads = self._pending_uploads, set()
        for local_path in pending:
            remote_path = self.edited.get(local_path)
            if remote_path is None:
                continue
            # Many editors replace the file on save, which drops the watch.
            if os.path.exists(local_path) and local_path not in self.watcher.files():
                self.watcher.addPath(local_path)
            if not os.path.exists(local_path):
                continue
            job = self._edit_jobs.get(local_path)
            if job is not None and not job.finished:
                # Still uploading the previous save: look again once that is done.
                self._pending_uploads.add(local_path)
                self._edit_timer.start()
                continue
            mtime = os.path.getmtime(local_path)
            if mtime == self.edit_mtimes.get(local_path):
                continue
            tab = self.edit_owner.get(local_path)
            if tab is None or tab not in self.tabs or not tab.session.is_connected():
                self.statusBar().showMessage(f"Not connected - cannot upload {os.path.basename(local_path)}", 8000)
                continue
            self._save_edited_file(tab, local_path, remote_path, mtime)

    def _save_edited_file(self, tab: SessionTab, local_path: str, remote_path: str, mtime: float) -> None:
        """Queue (at the front) the upload of an edited file, checking nobody changed the remote copy meanwhile."""
        target_dir = remote_parent(remote_path)
        known = self.edit_remote_state.get(local_path)

        def run(job, ctx):
            channel = tab.transfer_channel()
            try:
                current = channel.stat(remote_path)
            except FileNotFoundError:
                current = None
            if current is None or (known is not None and (current.mtime, current.size) != known):
                choice = self.gui.call(lambda: self.ask_edit_conflict(remote_path, deleted=current is None))
                if choice == CANCEL:
                    return CANCEL, None
                if choice == RELOAD:
                    channel.download([remote_path], os.path.dirname(local_path), ctx.progress, ctx.cancel_event)
                    return RELOAD, channel.stat(remote_path)
            # The upload goes to a temporary file first and replaces the original only when complete.
            channel.upload([local_path], target_dir, ctx.progress, ctx.cancel_event)
            return OVERWRITE, channel.stat(remote_path)

        def saved(job):
            if job.status != DONE:
                return
            action, remote = job.result
            if action == CANCEL:
                self.statusBar().showMessage(f"Not uploaded: {remote_path} changed on the server", 8000)
                return
            self.edit_remote_state[local_path] = (remote.mtime, remote.size)
            if action == RELOAD:
                self.edit_mtimes[local_path] = os.path.getmtime(local_path)
                if local_path not in self.watcher.files():
                    self.watcher.addPath(local_path)
                QDesktopServices.openUrl(QUrl.fromLocalFile(local_path))
                self.statusBar().showMessage(f"Reopened the server's version of {remote_path}", 8000)
                return
            self.edit_mtimes[local_path] = mtime
            self.statusBar().showMessage(f"Uploaded {remote_path}", 5000)

        self._edit_jobs[local_path] = self._enqueue(
            UPLOAD, [local_path], target_dir, run, front=True, after=saved,
            label=f"{posixpath.basename(remote_path)} (saving edited file)", tab=tab)

    # ------------------------------------------------------------------ shutdown

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
            return
        active = [job for tab in self.tabs for job in tab.queue.active_jobs()]
        if active and not self.confirm("Transfers in progress",
                                       f"{len(active)} transfer(s) are still queued or running.\n\n"
                                       f"Quit anyway? They will be cancelled."):
            event.ignore()
            return
        self._closing = True
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("window_state", self.saveState())
        if self.local.current_path:
            self.settings.setValue("local_dir", self.local.current_path)
        for tab in self.tabs:
            self._shutdown_tab(tab, timeout=5.0)
        for worker in list(self._workers):
            worker.wait(3000)
        for path in self.edit_dirs:
            shutil.rmtree(path, ignore_errors=True)
        super().closeEvent(event)


def _ensure_remote_dirs(channel: RemoteSession, path: str) -> None:
    """Create ``path`` and any missing parents on the server (like mkdir -p)."""
    missing = []
    while path not in ("", "/"):
        try:
            channel.stat(path)
            break
        except FileNotFoundError:
            missing.append(path)
            path = remote_parent(path)
    for folder in reversed(missing):
        channel.mkdir(folder)


def _trash_all(paths: List[str]) -> None:
    failed = [p for p in paths if not move_to_trash(p)]
    if failed:
        raise OSError("Could not move to the trash: " + ", ".join(failed))


def _is_auth_failure(error) -> bool:
    if isinstance(error, paramiko.AuthenticationException):
        return True
    # Raised when no password was given and no key/agent was usable.
    return type(error) is paramiko.SSHException and "authentication methods" in str(error)


def login_params_from_url(url: str) -> dict:
    """Login dialog values for ``sftp://...``, filling user and port from ~/.ssh/config aliases."""
    params = parse_sftp_url(url)
    found = ssh_lookup(params["host"])
    if not params["username"]:
        params["username"] = found.user
    if params["port"] == 22 and found.port:
        params["port"] = found.port
    return params


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    parser = argparse.ArgumentParser(prog="lxscp", description="WinSCP-style SFTP client for Linux and macOS")
    parser.add_argument("url", nargs="?", help="optional session URL, e.g. sftp://user@host:22/path")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args, qt_args = parser.parse_known_args(argv[1:])

    app = QApplication([argv[0]] + qt_args)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setDesktopFileName("lxscp")
    app.setWindowIcon(app_icon())

    window = MainWindow()
    window.show()

    initial = None
    if args.url:
        try:
            initial = login_params_from_url(args.url)
        except ValueError as exc:
            QMessageBox.warning(window, APP_NAME, str(exc))
    QTimer.singleShot(0, lambda: window.show_login(initial))
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
