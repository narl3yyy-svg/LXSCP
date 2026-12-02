"""Dialogs and the background worker used by the main window."""

from __future__ import annotations

import os
import stat
import threading
import time
from typing import Callable, List, Optional

from PyQt6.QtCore import QObject, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from lxscp.core import (
    CANCEL_TRANSFER,
    OVERWRITE,
    OVERWRITE_IF_NEWER,
    RENAME,
    RESUME,
    SKIP_EXISTING,
    Conflict,
    FileEntry,
    format_permissions,
    format_size,
    format_timestamp,
)
from lxscp.sites import Site, SiteStore
from lxscp.sync import BOTH_WAYS, DELETE_LOCAL, DELETE_REMOTE, LEAVE, TO_LOCAL, TO_REMOTE, SyncAction
from lxscp.sshconfig import lookup


class GuiCaller(QObject):
    """Lets background threads run a function on the GUI thread and wait for its result.

    Create it on the GUI thread. Used to ask the user something in the middle of a transfer.
    """

    _call = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._call.connect(self._run, Qt.ConnectionType.QueuedConnection)

    def call(self, fn: Callable[[], object]) -> object:
        if threading.current_thread() is threading.main_thread():
            return fn()
        box: dict = {}
        done = threading.Event()
        self._call.emit((fn, box, done))
        done.wait()
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def _run(self, call) -> None:
        fn, box, done = call
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised in the calling thread
            box["error"] = exc
        finally:
            done.set()


class Worker(QThread):
    """Runs ``fn(worker)`` in a background thread."""

    progress = pyqtSignal(object, object, str)  # done, total, current item
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(object)

    def __init__(self, fn: Callable[["Worker"], object], parent=None):
        super().__init__(parent)
        self._fn = fn
        self.cancel_event = threading.Event()
        self._last_report = 0.0
        self._caller = GuiCaller(self)

    def run(self):
        try:
            result = self._fn(self)
        except BaseException as exc:  # noqa: BLE001 - reported to the GUI
            self.failed.emit(exc)
        else:
            self.succeeded.emit(result)

    def call_in_gui(self, fn: Callable[[], object]) -> object:
        """Run ``fn`` on the GUI thread and wait for its result (e.g. to ask the user something)."""
        return self._caller.call(fn)

    def report(self, done: int, total: int, name: str) -> None:
        now = time.monotonic()
        if done >= total or now - self._last_report >= 0.1:
            self._last_report = now
            self.progress.emit(done, total, name)


class ProgressDialog(QDialog):
    """Modal progress window for transfers and other long operations."""

    def __init__(self, title: str, worker: Worker, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(480)
        self._worker = worker
        self._started = time.monotonic()

        layout = QVBoxLayout(self)
        self.operation_label = QLabel(title + "...")
        self.file_label = QLabel("")
        self.file_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.file_label.setWordWrap(True)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.stats_label = QLabel("")
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.reject)

        layout.addWidget(self.operation_label)
        layout.addWidget(self.file_label)
        layout.addWidget(self.bar)
        layout.addWidget(self.stats_label)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self.cancel_button)
        layout.addLayout(row)

        worker.progress.connect(self._on_progress)
        worker.finished.connect(self.accept)

    def _on_progress(self, done, total, name):
        self.file_label.setText(name)
        if total:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(done * 1000 / total))
            elapsed = max(time.monotonic() - self._started, 0.001)
            speed = done / elapsed
            self.stats_label.setText(f"{format_size(done)} of {format_size(total)}  -  {format_size(int(speed))}/s")

    def reject(self):
        # Closing/Cancel asks the worker to stop; the dialog closes once it has.
        if self._worker.isFinished():
            super().reject()
            return
        self._worker.cancel_event.set()
        self.cancel_button.setEnabled(False)
        self.operation_label.setText("Cancelling...")

    def accept(self):
        super().accept()


class LoginDialog(QDialog):
    """WinSCP-like login dialog with a list of saved sites."""

    NEW_SITE = "New Site"

    def __init__(self, store: SiteStore, parent=None, initial: Optional[dict] = None):
        super().__init__(parent)
        self.setWindowTitle("Login - LXSCP")
        self.resize(720, 400)
        self.store = store

        self.site_list = QListWidget()
        self.site_list.setMinimumWidth(200)
        self.site_list.currentItemChanged.connect(self._on_site_selected)
        self.site_list.itemDoubleClicked.connect(lambda _item: self._login())

        session_box = QGroupBox("Session")
        form = QFormLayout(session_box)
        self.protocol = QComboBox()
        self.protocol.addItem("SFTP")
        self.protocol.setEnabled(False)
        self.host = QLineEdit()
        self.host.setPlaceholderText("server.example.com")
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setValue(22)
        host_row = QHBoxLayout()
        host_row.addWidget(self.host, 1)
        host_row.addWidget(QLabel("Port number:"))
        host_row.addWidget(self.port)
        self.username = QLineEdit()
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setPlaceholderText("SSH password")
        self.save_password = QCheckBox("Save password")
        self.save_password.setToolTip(f"Store the password in the {store.passwords.backend_name}")
        self.save_password.clicked.connect(self._warn_if_no_keyring)
        self.show_password = QCheckBox("Show")
        self.show_password.setToolTip("Show the password and key passphrase")
        self.show_password.toggled.connect(self._toggle_show)
        password_row = QHBoxLayout()
        password_row.addWidget(self.password, 1)
        password_row.addWidget(self.show_password)
        password_row.addWidget(self.save_password)
        self.passphrase = QLineEdit()
        self.passphrase.setEchoMode(QLineEdit.EchoMode.Password)
        self.passphrase.setPlaceholderText("only if the private key is encrypted")
        self.save_passphrase = QCheckBox("Save passphrase")
        self.save_passphrase.setToolTip(f"Store the key passphrase in the {store.passwords.backend_name}")
        self.save_passphrase.clicked.connect(self._warn_if_no_keyring)
        self._warned_no_keyring = False
        passphrase_row = QHBoxLayout()
        passphrase_row.addWidget(self.passphrase, 1)
        passphrase_row.addWidget(self.save_passphrase)
        self.key_file = QLineEdit()
        self.key_file.setPlaceholderText("optional, e.g. ~/.ssh/id_ed25519")
        browse = QPushButton("...")
        browse.setFixedWidth(32)
        browse.clicked.connect(self._browse_key)
        key_row = QHBoxLayout()
        key_row.addWidget(self.key_file, 1)
        key_row.addWidget(browse)
        self.remote_dir = QLineEdit()
        self.remote_dir.setPlaceholderText("home directory")
        self.local_dir = QLineEdit()
        self.local_dir.setPlaceholderText("current directory")

        form.addRow("File protocol:", self.protocol)
        form.addRow("Host name:", host_row)
        form.addRow("User name:", self.username)
        form.addRow("Password:", password_row)
        form.addRow("Private key file:", key_row)
        form.addRow("Key passphrase:", passphrase_row)
        form.addRow("Remote directory:", self.remote_dir)
        form.addRow("Local directory:", self.local_dir)

        self.save_button = QPushButton("Save")
        self.save_button.clicked.connect(self._save)
        self.delete_button = QPushButton("Delete")
        self.delete_button.clicked.connect(self._delete)
        self.import_button = QPushButton("Import from ~/.ssh/config")
        self.import_button.setToolTip("Create a site for every host in your SSH config (wildcards are skipped)")
        self.import_button.clicked.connect(self._import_ssh_config)
        self.login_button = QPushButton("Login")
        self.login_button.setDefault(True)
        self.login_button.clicked.connect(self._login)
        close_button = QPushButton("Close")
        close_button.clicked.connect(self.reject)

        right = QVBoxLayout()
        right.addWidget(session_box)
        right.addStretch(1)
        buttons = QHBoxLayout()
        buttons.addWidget(self.save_button)
        buttons.addWidget(self.delete_button)
        buttons.addWidget(self.import_button)
        buttons.addStretch(1)
        buttons.addWidget(self.login_button)
        buttons.addWidget(close_button)
        right.addLayout(buttons)

        layout = QHBoxLayout(self)
        layout.addWidget(self.site_list)
        layout.addLayout(right, 1)

        if initial:
            self._reload_sites(select=initial.get("site", ""))
            self._fill(initial)
            self.password.setText(initial.get("password", ""))
            self.passphrase.setText(initial.get("passphrase", ""))
            site = self.current_site()
            self.save_password.setChecked(bool(site and site.save_password))
            self.save_passphrase.setChecked(bool(site and site.save_passphrase))
            self.host.setFocus()
        else:
            # Reopen on the site used last time, with its saved password/passphrase.
            self._reload_sites(select=store.last_used())
            self._on_site_selected(self.site_list.currentItem())

    def _warn_if_no_keyring(self, checked: bool) -> None:
        """Ticking a save box without a system keyring: say where the secret will go (once per dialog)."""
        passwords = self.store.passwords
        if not checked or passwords.uses_keyring or self._warned_no_keyring:
            return
        self._warned_no_keyring = True
        self.inform("No keyring available",
                    f"No system keyring (GNOME Keyring, KWallet or Keychain) is available, so saved passwords "
                    f"and passphrases go into {passwords.backend_name} (passwords.json).\n\n"
                    f"Only your user can read that file, but it is not encrypted. Untick the box if you "
                    f"would rather type it each time.")

    def _toggle_show(self, on: bool) -> None:
        mode = QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password
        self.password.setEchoMode(mode)
        self.passphrase.setEchoMode(mode)

    def current_site(self) -> Optional[Site]:
        item = self.site_list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    # -- sites ---------------------------------------------------------------

    def _reload_sites(self, select: str = "") -> None:
        self.site_list.blockSignals(True)
        self.site_list.clear()
        new_item = QListWidgetItem(self.NEW_SITE)
        new_item.setData(Qt.ItemDataRole.UserRole, None)
        self.site_list.addItem(new_item)
        current = new_item
        for site in self.store.load():
            item = QListWidgetItem(site.name)
            item.setData(Qt.ItemDataRole.UserRole, site)
            self.site_list.addItem(item)
            if site.name == select:
                current = item
        self.site_list.setCurrentItem(current)
        self.site_list.blockSignals(False)
        self.delete_button.setEnabled(current is not new_item)

    def _on_site_selected(self, item, _previous=None):
        site = item.data(Qt.ItemDataRole.UserRole) if item else None
        self.delete_button.setEnabled(site is not None)
        self._fill(vars(site) if site else {})
        self.password.setText(self.store.password(site) if site else "")
        self.save_password.setChecked(bool(site and site.save_password))
        self.passphrase.setText(self.store.passphrase(site) if site else "")
        self.save_passphrase.setChecked(bool(site and site.save_passphrase))
        if site is None:
            self.host.setFocus()
        elif self.password.text():
            self.login_button.setFocus()
        else:
            self.password.setFocus()

    def _fill(self, values: dict) -> None:
        self.host.setText(values.get("host", ""))
        self.port.setValue(int(values.get("port", 22) or 22))
        self.username.setText(values.get("username", ""))
        self.key_file.setText(values.get("key_file", ""))
        self.remote_dir.setText(values.get("remote_dir", ""))
        self.local_dir.setText(values.get("local_dir", ""))

    def _browse_key(self):
        start = os.path.expanduser("~/.ssh")
        path, _ = QFileDialog.getOpenFileName(self, "Select private key", start)
        if path:
            self.key_file.setText(path)

    def _save(self):
        if not self.host.text().strip():
            QMessageBox.warning(self, "Save session", "Enter a host name first.")
            return
        site = self.current_site()
        default = site.name if site else (
            f"{self.username.text().strip()}@{self.host.text().strip()}".lstrip("@")
        )
        name, ok = QInputDialog.getText(self, "Save session as site", "Site name:", text=default)
        name = name.strip()
        if not ok or not name:
            return
        p = self.params()
        if self.save_password.isChecked() and not p["password"]:
            QMessageBox.information(self, "Save session", "Enter the password to save it with the site.")
            self.password.setFocus()
            return
        if self.save_passphrase.isChecked() and not p["passphrase"]:
            QMessageBox.information(self, "Save session", "Enter the key passphrase to save it with the site.")
            self.passphrase.setFocus()
            return
        existing = self.store.find(name)
        self.store.upsert(Site(name=name, host=p["host"], port=p["port"], username=p["username"],
                               key_file=p["key_file"], remote_dir=p["remote_dir"], local_dir=p["local_dir"],
                               save_password=self.save_password.isChecked(),
                               save_passphrase=self.save_passphrase.isChecked(),
                               bookmarks=existing.bookmarks if existing else []),
                          password=p["password"], passphrase=p["passphrase"])
        self._reload_sites(select=name)

    def _delete(self):
        item = self.site_list.currentItem()
        site = item.data(Qt.ItemDataRole.UserRole) if item else None
        if site is None:
            return
        if QMessageBox.question(self, "Delete site", f"Delete site '{site.name}'?") == QMessageBox.StandardButton.Yes:
            self.store.delete(site.name)
            self._reload_sites()

    def _import_ssh_config(self):
        added, skipped = self.store.import_ssh_config()
        if added:
            self._reload_sites(select=added[0])
            self._on_site_selected(self.site_list.currentItem())
        text = f"Imported {len(added)} site(s) from ~/.ssh/config."
        if skipped:
            text += f"\nSkipped {len(skipped)} that already exist: {', '.join(skipped)}"
        if not added and not skipped:
            text = "No hosts found in ~/.ssh/config (entries with wildcards are not imported)."
        self.inform("Import from ~/.ssh/config", text)

    def inform(self, title: str, text: str) -> None:
        """Show a message (replaced in tests)."""
        QMessageBox.information(self, title, text)

    # -- result --------------------------------------------------------------

    def _login(self):
        if not self.host.text().strip():
            QMessageBox.warning(self, "Login", "Enter a host name.")
            return
        if not self.username.text().strip() and not lookup(self.host.text().strip()).user:
            QMessageBox.warning(self, "Login", "Enter a user name.")
            return
        site = self.current_site()
        if site is not None:
            # Keep the saved secrets in step with the checkboxes, even without pressing Save.
            p = self.params()
            self.store.update_secrets(site.name, self.save_password.isChecked(), p["password"],
                                      self.save_passphrase.isChecked(), p["passphrase"])
        self.store.set_last_used(site.name if site else "")
        self.accept()

    def params(self) -> dict:
        return {
            "host": self.host.text().strip(),
            "port": self.port.value(),
            "username": self.username.text().strip(),
            "password": self.password.text(),
            "passphrase": self.passphrase.text(),
            "key_file": self.key_file.text().strip(),
            "remote_dir": self.remote_dir.text().strip(),
            "local_dir": self.local_dir.text().strip(),
            "site": self.current_site().name if self.current_site() else "",
        }


class PropertiesDialog(QDialog):
    """Shows file details and lets the user change permissions."""

    _BITS = [
        ("Owner", (stat.S_IRUSR, stat.S_IWUSR, stat.S_IXUSR)),
        ("Group", (stat.S_IRGRP, stat.S_IWGRP, stat.S_IXGRP)),
        ("Others", (stat.S_IROTH, stat.S_IWOTH, stat.S_IXOTH)),
    ]

    def __init__(self, entry: FileEntry, location: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"{entry.name} - Properties")
        self.entry = entry
        layout = QVBoxLayout(self)

        info = QFormLayout()
        info.addRow("Name:", QLabel(entry.name))
        info.addRow("Location:", QLabel(location))
        info.addRow("Type:", QLabel(entry.type_name))
        if not entry.is_dir:
            info.addRow("Size:", QLabel(f"{format_size(entry.size)} ({entry.size:,} bytes)"))
        info.addRow("Modified:", QLabel(format_timestamp(entry.mtime)))
        info.addRow("Owner:", QLabel(entry.owner))
        layout.addLayout(info)

        box = QGroupBox("Permissions")
        grid = QGridLayout(box)
        for col, title in enumerate(("Read", "Write", "Execute"), start=1):
            grid.addWidget(QLabel(title), 0, col)
        self.checks = []
        for row, (who, bits) in enumerate(self._BITS, start=1):
            grid.addWidget(QLabel(who), row, 0)
            for col, bit in enumerate(bits, start=1):
                cb = QCheckBox()
                cb.setChecked(bool(entry.mode & bit))
                cb.toggled.connect(self._sync_octal)
                grid.addWidget(cb, row, col)
                self.checks.append((cb, bit))
        self.octal = QLineEdit()
        self.octal.setMaxLength(4)
        self.octal.setFixedWidth(60)
        self.octal.textEdited.connect(self._sync_checks)
        grid.addWidget(QLabel("Octal:"), 4, 0)
        grid.addWidget(self.octal, 4, 1, 1, 2)
        self.rights = QLabel()
        grid.addWidget(self.rights, 4, 3)
        layout.addWidget(box)
        if entry.is_link:
            box.setEnabled(False)
            box.setTitle("Permissions (not editable for links)")

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._sync_octal()

    def mode(self) -> int:
        special = self.entry.mode & 0o7000
        perms = 0
        for cb, bit in self.checks:
            if cb.isChecked():
                perms |= bit
        return special | perms

    def changed(self) -> bool:
        return not self.entry.is_link and self.mode() != (self.entry.mode & 0o7777)

    def _sync_octal(self, *_):
        mode = self.mode()
        self.octal.setText(f"{mode:04o}")
        self.rights.setText(format_permissions(stat.S_IFREG | mode))

    def _sync_checks(self, text: str):
        try:
            value = int(text, 8)
        except ValueError:
            return
        for cb, bit in self.checks:
            cb.blockSignals(True)
            cb.setChecked(bool(value & bit))
            cb.blockSignals(False)
        self.rights.setText(format_permissions(stat.S_IFREG | self.mode()))


class ConflictDialog(QDialog):
    """A file already exists at the target: show both sides and ask what to do."""

    def __init__(self, conflict: Conflict, upload: bool, parent=None):
        super().__init__(parent)
        self.setWindowTitle("File already exists")
        self.conflict = conflict
        self.choice = CANCEL_TRANSFER
        layout = QVBoxLayout(self)
        name = os.path.basename(conflict.target.rstrip("/"))
        intro = QLabel(f"<b>{name}</b> already exists in the target folder.")
        intro.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(intro)

        grid = QGridLayout()
        source_side, target_side = ("local", "remote") if upload else ("remote", "local")
        grid.addWidget(QLabel(""), 0, 0)
        grid.addWidget(QLabel(f"<b>New ({source_side})</b>"), 0, 1)
        grid.addWidget(QLabel(f"<b>Existing ({target_side})</b>"), 0, 2)
        grid.addWidget(QLabel("Size:"), 1, 0)
        grid.addWidget(QLabel(f"{format_size(conflict.source_size)} ({conflict.source_size:,} bytes)"), 1, 1)
        grid.addWidget(QLabel(f"{format_size(conflict.target_size)} ({conflict.target_size:,} bytes)"), 1, 2)
        grid.addWidget(QLabel("Modified:"), 2, 0)
        grid.addWidget(QLabel(format_timestamp(conflict.source_mtime) or "unknown"), 2, 1)
        grid.addWidget(QLabel(format_timestamp(conflict.target_mtime) or "unknown"), 2, 2)
        layout.addLayout(grid)

        self.apply_all = QCheckBox("Apply to all remaining")
        self.buttons = {}
        row = QHBoxLayout()
        for action, text, tip in (
            (OVERWRITE, "Overwrite", "Replace the existing file"),
            (OVERWRITE_IF_NEWER, "Overwrite if newer", "Replace it only if the new file is more recent"),
            (RESUME, "Resume", "Continue a partial copy: append what is missing (judged by size)"),
            (RENAME, "Rename", "Keep both: the new file gets a name like 'name (1).txt'"),
            (SKIP_EXISTING, "Skip", "Leave the existing file alone"),
            (CANCEL_TRANSFER, "Cancel", "Stop this transfer"),
        ):
            button = QPushButton(text)
            button.setToolTip(tip)
            button.clicked.connect(lambda _checked=False, a=action: self._choose(a))
            row.addWidget(button)
            self.buttons[action] = button
        if not conflict.can_resume:
            self.buttons[RESUME].setEnabled(False)
            self.buttons[RESUME].setToolTip("Only possible when the existing file is smaller than the new one")
        self.buttons[OVERWRITE].setDefault(True)
        layout.addWidget(self.apply_all)
        layout.addLayout(row)

    def _choose(self, action: str) -> None:
        self.choice = action
        self.accept()

    def result_choice(self):
        """(action, apply to all remaining)."""
        return self.choice, self.apply_all.isChecked() and self.choice != CANCEL_TRANSFER


class SyncDialog(QDialog):
    """Choose how to synchronize the two panels' folders, preview the result, then run it.

    ``planner(direction, recursive, delete_extra, done)`` computes the plan in the background
    and calls ``done(actions, error)`` on the GUI thread.
    """

    def __init__(self, local_dir: str, remote_dir: str, planner, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Synchronize")
        self.resize(680, 480)
        self.planner = planner
        self.actions: Optional[list] = None
        self._request = 0
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"Local:  {local_dir}\nRemote:  {remote_dir}"))

        box = QGroupBox("Direction")
        directions = QVBoxLayout(box)
        self.to_remote = QRadioButton("Local → remote (upload what is new or changed locally)")
        self.to_local = QRadioButton("Remote → local (download what is new or changed on the server)")
        self.both = QRadioButton("Both ways (the newer copy wins; nothing is deleted)")
        self.to_remote.setChecked(True)
        for button in (self.to_remote, self.to_local, self.both):
            directions.addWidget(button)
            button.toggled.connect(self._options_changed)
        layout.addWidget(box)

        self.recursive = QCheckBox("Include subfolders")
        self.recursive.setChecked(True)
        self.recursive.toggled.connect(self._options_changed)
        self.delete_extra = QCheckBox("Delete files on the target that are not in the source")
        self.delete_extra.toggled.connect(self._options_changed)
        self.delete_warning = QLabel("<b>Warning:</b> files only on the target will be deleted. "
                                     "Deletes on the server cannot be undone.")
        self.delete_warning.setStyleSheet("color: #c62828;")
        self.delete_warning.setVisible(False)
        layout.addWidget(self.recursive)
        layout.addWidget(self.delete_extra)
        layout.addWidget(self.delete_warning)

        self.preview = QListWidget()
        self.summary = QLabel("Press Preview to see what will happen.")
        layout.addWidget(self.preview, 1)
        layout.addWidget(self.summary)

        self.preview_button = QPushButton("Preview")
        self.preview_button.clicked.connect(self.compute_preview)
        self.run_button = QPushButton("Synchronize")
        self.run_button.setEnabled(False)
        self.run_button.clicked.connect(self.accept)
        close = QPushButton("Cancel")
        close.clicked.connect(self.reject)
        row = QHBoxLayout()
        row.addWidget(self.preview_button)
        row.addStretch(1)
        row.addWidget(self.run_button)
        row.addWidget(close)
        layout.addLayout(row)

    def direction(self) -> str:
        if self.to_local.isChecked():
            return TO_LOCAL
        return BOTH_WAYS if self.both.isChecked() else TO_REMOTE

    def _options_changed(self, *_):
        self.delete_extra.setEnabled(self.direction() != BOTH_WAYS)
        self.delete_warning.setVisible(self.delete_extra.isChecked() and self.delete_extra.isEnabled())
        self.actions = None
        self._request += 1
        self.preview.clear()
        self.run_button.setEnabled(False)
        self.summary.setText("Press Preview to see what will happen.")

    def compute_preview(self) -> None:
        self._request += 1
        request = self._request
        self.preview.clear()
        self.run_button.setEnabled(False)
        self.preview_button.setEnabled(False)
        self.summary.setText("Comparing folders…")
        delete = self.delete_extra.isChecked() and self.delete_extra.isEnabled()
        self.planner(self.direction(), self.recursive.isChecked(), delete,
                     lambda actions, error: self._show_preview(request, actions, error))

    def _show_preview(self, request: int, actions, error) -> None:
        if request != self._request:
            return
        self.preview_button.setEnabled(True)
        if error is not None:
            self.summary.setText(f"Could not compare the folders: {error}")
            return
        self.actions = actions
        for action in actions:
            item = QListWidgetItem(action.describe())
            if action.op in (DELETE_LOCAL, DELETE_REMOTE):
                item.setForeground(Qt.GlobalColor.red)
            elif action.op == LEAVE:
                item.setForeground(Qt.GlobalColor.gray)
            self.preview.addItem(item)
        work = [a for a in actions if a.op != LEAVE]
        deletes = sum(1 for a in actions if a.op in (DELETE_LOCAL, DELETE_REMOTE))
        if not work:
            self.summary.setText("Nothing to do: the folders are in sync.")
        else:
            text = f"{len(work)} change(s)"
            if deletes:
                text += f", including {deletes} delete(s)"
            self.summary.setText(text + ".")
        self.run_button.setEnabled(bool(work))

    def planned(self) -> List[SyncAction]:
        return [a for a in (self.actions or []) if a.op != LEAVE]


def run_worker_modal(parent: QWidget, title: str, fn: Callable[[Worker], object]):
    """Run ``fn`` in a Worker while showing a modal ProgressDialog.

    Returns ``(result, error)``; exactly one of them is meaningful.
    """
    worker = Worker(fn, parent)
    outcome = {"result": None, "error": None}
    worker.succeeded.connect(lambda r: outcome.__setitem__("result", r))
    worker.failed.connect(lambda e: outcome.__setitem__("error", e))
    dialog = ProgressDialog(title, worker, parent)
    # Start after the dialog's event loop is running so `finished` can't be missed.
    QTimer.singleShot(0, worker.start)
    dialog.exec()
    worker.wait()
    dialog.deleteLater()
    worker.deleteLater()
    return outcome["result"], outcome["error"]
