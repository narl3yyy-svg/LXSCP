import os
import time

import pytest
from PyQt6.QtCore import QItemSelectionModel, QMimeData, Qt, QUrl
from PyQt6.QtGui import QKeySequence
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from lxscp import __version__
from lxscp.app import MainWindow, main
from lxscp.core import RemoteSession
from lxscp.panels import EntryItem, FileTree
from lxscp.sites import Site, SiteStore
from sftp_server import PASSWORD, USERNAME


@pytest.fixture
def window(qapp, tmp_path, local_root, monkeypatch):
    session = RemoteSession(known_hosts_path=str(tmp_path / "kh"))
    win = MainWindow(session=session, site_store=SiteStore(str(tmp_path / "sites.json")))
    win.answers = []  # answers for confirm(); default "yes"
    win.texts = []    # answers for ask_text(); default: accept the proposed text
    win.errors = []
    win.passwords = []  # answers for ask_password(); default: cancel
    win.password_prompts = []
    win.conflicts = []  # answers for ask_conflict(); default: overwrite
    win.conflicts_seen = []

    def ask_conflict(conflict, upload):
        win.conflicts_seen.append(conflict)
        return win.conflicts.pop(0) if win.conflicts else ("overwrite", False)

    monkeypatch.setattr(win, "ask_conflict", ask_conflict)
    monkeypatch.setattr(win, "confirm", lambda title, text: win.answers.pop(0) if win.answers else True)
    monkeypatch.setattr(win, "ask_text", lambda title, label, text="": win.texts.pop(0) if win.texts else text)
    monkeypatch.setattr(win, "show_error", lambda title, text: win.errors.append((title, text)))

    def ask_password(title, label):
        win.password_prompts.append(label)
        return win.passwords.pop(0) if win.passwords else None

    monkeypatch.setattr(win, "ask_password", ask_password)
    win.local.navigate(str(local_root))
    win.show()
    yield win
    win.busy = False
    win.close()


def settle(panel):
    """Wait for a remote panel's background listing to arrive."""
    if hasattr(panel, "wait_idle"):
        panel.wait_idle()


def names(panel):
    settle(panel)
    out = []
    for i in range(panel.tree.topLevelItemCount()):
        out.append(panel.tree.topLevelItem(i).text(0))
    return out


def select(panel, *wanted):
    settle(panel)
    panel.tree.clearSelection()
    for i in range(panel.tree.topLevelItemCount()):
        item = panel.tree.topLevelItem(i)
        if item.text(0) in wanted:
            panel.tree.setCurrentItem(item, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
            item.setSelected(True)


def connect(win, server):
    ok = win.connect_to({"host": "127.0.0.1", "port": server.port, "username": USERNAME, "password": PASSWORD})
    settle(win.remote)
    return ok


def test_startup_not_connected(window):
    assert window.windowTitle() == "LXSCP"
    assert not window.act_upload.isEnabled()
    assert not window.remote.isEnabled()
    assert window.connection_label.text() == "Not connected"


def test_local_panel_listing_and_sorting(window, local_root):
    (local_root / "zeta").mkdir()
    (local_root / "Alpha.txt").write_text("a")
    (local_root / "beta.txt").write_text("bb")
    window.local.refresh()
    assert names(window.local) == ["..", "zeta", "Alpha.txt", "beta.txt"]
    window.local.tree.sortByColumn(0, Qt.SortOrder.DescendingOrder)
    assert names(window.local) == ["..", "zeta", "beta.txt", "Alpha.txt"]  # ".." and folders stay on top
    window.local.tree.sortByColumn(1, Qt.SortOrder.DescendingOrder)
    assert names(window.local)[2:] == ["beta.txt", "Alpha.txt"]
    window.local.navigate(str(local_root / "zeta"))
    window.local.go_up()
    assert window.local.current_path == str(local_root)
    assert window.local.focused_entry().name == "zeta"


def test_connect_accepts_host_key_once(window, sftp_server):
    window.answers = [False]
    assert not connect(window, sftp_server)  # user rejected the unknown key
    assert not window.session.is_connected()

    assert connect(window, sftp_server)  # accepted: key is cached
    assert window.session.is_connected()
    assert window.remote.current_path == "/"
    assert "tester@127.0.0.1" in window.windowTitle()
    window.disconnect_session()
    window.answers = [False]  # would refuse if asked again
    assert connect(window, sftp_server)
    assert window.answers == [False]  # no prompt this time


def test_wrong_password_prompts_again(window, sftp_server):
    window.answers = [True]
    window.passwords = [PASSWORD]
    assert window.connect_to({"host": "127.0.0.1", "port": sftp_server.port,
                              "username": USERNAME, "password": "nope"})
    assert len(window.password_prompts) == 1
    assert "Access denied" in window.password_prompts[0] and "tester@127.0.0.1" in window.password_prompts[0]


def test_missing_password_is_asked_for(window, sftp_server):
    window.answers = [True]
    window.passwords = [PASSWORD]
    assert window.connect_to({"host": "127.0.0.1", "port": sftp_server.port, "username": USERNAME})
    assert window.password_prompts == ["Password for tester@127.0.0.1:"]


def test_cancelled_password_prompt(window, sftp_server):
    window.answers = [True]
    assert not window.connect_to({"host": "127.0.0.1", "port": sftp_server.port, "username": USERNAME})
    assert len(window.password_prompts) == 1 and not window.errors
    assert not window.session.is_connected()


def test_gives_up_after_three_wrong_passwords(window, sftp_server):
    window.answers = [True]
    window.passwords = ["a", "b", "c"]
    assert not window.connect_to({"host": "127.0.0.1", "port": sftp_server.port,
                                  "username": USERNAME, "password": "nope"})
    assert len(window.password_prompts) == 3
    assert window.errors and window.errors[-1][0] == "Authentication failed"


def test_upload_download_rename_delete(window, sftp_server, local_root, remote_root):
    (local_root / "docs").mkdir()
    (local_root / "docs" / "a.txt").write_text("A")
    (local_root / "notes.txt").write_text("notes")
    window.local.refresh()
    assert connect(window, sftp_server)

    # Upload (F5 from the local panel)
    select(window.local, "docs", "notes.txt")
    window._set_active(window.local)
    window.transfer_active()
    window.wait_for_transfers()
    assert (remote_root / "docs" / "a.txt").read_text() == "A"
    assert (remote_root / "notes.txt").read_text() == "notes"
    assert names(window.remote) == ["docs", "notes.txt"]  # remote root has no ".."

    # Upload again -> the file exists; answer "skip" -> nothing happens
    (local_root / "notes.txt").write_text("changed")
    select(window.local, "notes.txt")
    window.conflicts = [("skip", False)]
    window.upload_selected()
    window.wait_for_transfers()
    assert (remote_root / "notes.txt").read_text() == "notes"

    # Create folder, rename, download
    window._set_active(window.remote)
    window.texts = ["backup"]
    window.create_folder()
    assert (remote_root / "backup").is_dir()
    settle(window.remote)
    assert window.remote.focused_entry().name == "backup"
    select(window.remote, "notes.txt")
    window.texts = ["renamed.txt"]
    window.rename_focused()
    assert (remote_root / "renamed.txt").exists() and not (remote_root / "notes.txt").exists()

    (local_root / "notes.txt").unlink()
    window.local.refresh()
    select(window.remote, "renamed.txt", "docs")
    window.transfer_active()
    window.wait_for_transfers()
    assert (local_root / "renamed.txt").read_text() == "notes"
    assert (local_root / "docs" / "a.txt").read_text() == "A"
    assert "renamed.txt" in names(window.local)

    # Delete on the remote side (confirm "yes")
    select(window.remote, "docs", "renamed.txt", "backup")
    window.delete_selected()
    window.wait_for_transfers()
    assert os.listdir(remote_root) == []
    assert names(window.remote) == []

    # Delete on the local side, refused then accepted
    window._set_active(window.local)
    select(window.local, "renamed.txt")
    window.answers = [False]
    window.delete_selected()
    assert (local_root / "renamed.txt").exists()
    window.delete_selected()
    assert not (local_root / "renamed.txt").exists()
    assert not window.errors


def test_remote_navigation_by_path_and_double_click(window, sftp_server, remote_root):
    (remote_root / "a" / "b").mkdir(parents=True)
    assert connect(window, sftp_server)
    window.remote.path_edit.setText("a/b")
    window.remote._on_path_entered()
    settle(window.remote)
    assert window.remote.current_path == "/a/b"
    item = window.remote.tree.topLevelItem(0)
    assert item.text(0) == ".."
    window.remote._on_item_activated(item, 0)
    settle(window.remote)
    assert window.remote.current_path == "/a"
    select(window.remote, "b")
    window.remote._on_item_activated(window.remote.tree.currentItem(), 0)
    settle(window.remote)
    assert window.remote.current_path == "/a/b"


def test_drag_and_drop_mime(window, sftp_server, local_root, remote_root):
    (local_root / "drag.txt").write_text("dragged")
    window.local.refresh()
    assert connect(window, sftp_server)
    items = [i for i in (window.local.tree.topLevelItem(n) for n in range(window.local.tree.topLevelItemCount()))
             if i.text(0) == "drag.txt"]
    mime = window.local.tree.mimeData(items)
    assert window.remote.tree._accepts(mime)
    assert not window.local.tree._accepts(mime)  # can't drop onto the same side
    side, paths = FileTree.decode(mime)
    window.remote.tree.files_dropped.emit(paths, side, "")
    window.wait_for_transfers()
    assert (remote_root / "drag.txt").read_text() == "dragged"

    external = QMimeData()
    external.setUrls([QUrl.fromLocalFile(str(local_root / "drag.txt"))])
    assert window.remote.tree._accepts(external)
    assert not window.local.tree._accepts(external)


def test_properties_chmod(window, sftp_server, remote_root, monkeypatch):
    from lxscp import app as app_module

    (remote_root / "script.sh").write_text("#!/bin/sh\n")
    os.chmod(remote_root / "script.sh", 0o644)
    assert connect(window, sftp_server)
    select(window.remote, "script.sh")
    window._set_active(window.remote)

    class FakeDialog:
        def __init__(self, entry, location, parent):
            assert entry.name == "script.sh" and location == "/"
        def exec(self):
            return True
        def changed(self):
            return True
        def mode(self):
            return 0o755

    monkeypatch.setattr(app_module, "PropertiesDialog", FakeDialog)
    window.show_properties()
    settle(window.remote)
    assert os.stat(remote_root / "script.sh").st_mode & 0o777 == 0o755
    assert window.remote.focused_entry().mode & 0o777 == 0o755


def test_properties_dialog_octal_sync(qapp):
    from lxscp.core import FileEntry
    from lxscp.dialogs import PropertiesDialog

    d = PropertiesDialog(FileEntry("f", "/f", False, mode=0o100644), "/")
    assert d.octal.text() == "0644" and not d.changed()
    d._sync_checks("0750")
    assert d.mode() == 0o750 and d.changed()


def test_edit_remote_file_uploads_on_save(window, sftp_server, remote_root, monkeypatch):
    from lxscp import app as app_module

    opened = []
    monkeypatch.setattr(app_module.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()))
    (remote_root / "config.ini").write_text("a=1\n")
    assert connect(window, sftp_server)
    select(window.remote, "config.ini")
    window._set_active(window.remote)
    window.edit_focused()
    window.wait_for_transfers()
    assert len(opened) == 1 and open(opened[0]).read() == "a=1\n"

    with open(opened[0], "w") as fh:
        fh.write("a=2\n")
    os.utime(opened[0], (2_000_000_000, 2_000_000_000))
    window._on_edited_file_changed(opened[0])
    window._upload_edited_files()
    window.wait_for_transfers()
    assert (remote_root / "config.ini").read_text() == "a=2\n"
    tmp_dir = os.path.dirname(opened[0])
    window.close()
    assert not os.path.exists(tmp_dir)  # temp copies are cleaned up


def test_login_dialog_initial_values(qapp, tmp_path):
    from lxscp.dialogs import LoginDialog

    store = SiteStore(str(tmp_path / "s.json"))
    d = LoginDialog(store, initial={"host": "example.com", "port": 2222, "username": "bob", "password": "pw"})
    p = d.params()
    assert (p["host"], p["port"], p["username"], p["password"]) == ("example.com", 2222, "bob", "pw")
    assert d.site_list.count() == 1  # only "New Site"


@pytest.mark.parametrize("save_password", [True, False])
def test_login_dialog_save_password(qapp, tmp_path, monkeypatch, save_password):
    from lxscp import dialogs
    from lxscp.dialogs import LoginDialog

    store = SiteStore(str(tmp_path / "s.json"))
    d = LoginDialog(store)
    d.host.setText("example.com")
    d.username.setText("bob")
    d.password.setText("hunter2")
    d.save_password.setChecked(save_password)
    monkeypatch.setattr(dialogs.QInputDialog, "getText", staticmethod(lambda *a, **k: ("My server", True)))
    d._save()
    assert "hunter2" not in open(store.path).read()  # never in sites.json

    # Re-open the dialog and pick the saved site, as a user would.
    d2 = LoginDialog(store)
    d2.site_list.setCurrentRow(1)
    assert d2.host.text() == "example.com" and d2.username.text() == "bob"
    assert d2.save_password.isChecked() is save_password
    assert d2.password.text() == ("hunter2" if save_password else "")

    d2.password.setText("")
    d2.show_password.setChecked(True)
    assert d2.password.echoMode() == dialogs.QLineEdit.EchoMode.Normal


def test_connect_with_saved_site_password(window, sftp_server):
    from lxscp.dialogs import LoginDialog
    from lxscp.sites import Site

    window.site_store.upsert(Site("srv", "127.0.0.1", sftp_server.port, USERNAME, save_password=True),
                             password=PASSWORD)
    d = LoginDialog(window.site_store, window)
    d.site_list.setCurrentRow(1)
    window.answers = [True]
    assert window.connect_to(d.params())
    assert window.password_prompts == []


def test_main_version(capsys):
    with pytest.raises(SystemExit) as info:
        main(["lxscp", "--version"])
    assert info.value.code == 0
    assert f"lxscp {__version__}" in capsys.readouterr().out


def test_login_dialog_saves_passphrase_and_reopens_last_site(qapp, tmp_path, monkeypatch):
    from lxscp import dialogs
    from lxscp.dialogs import LoginDialog

    store = SiteStore(str(tmp_path / "s.json"))
    store.upsert(Site("other", "other.example.com"))
    d = LoginDialog(store)
    assert d.current_site() is None  # first run: "New Site"
    d.host.setText("example.com")
    d.username.setText("bob")
    d.key_file.setText("~/.ssh/id_ed25519")
    d.passphrase.setText("my key phrase")
    d.save_passphrase.setChecked(True)
    monkeypatch.setattr(dialogs.QInputDialog, "getText", staticmethod(lambda *a, **k: ("keyed", True)))
    d._save()
    d._login()
    assert d.result() == dialogs.QDialog.DialogCode.Accepted
    assert d.params()["site"] == "keyed"

    # Disconnect and log in again: the dialog opens on the same site, passphrase filled in.
    d2 = LoginDialog(store)
    assert d2.current_site().name == "keyed"
    assert d2.passphrase.text() == "my key phrase" and d2.save_passphrase.isChecked()
    assert d2.key_file.text() == "~/.ssh/id_ed25519"
    assert d2.params()["passphrase"] == "my key phrase"
    d2.show_password.setChecked(True)
    assert d2.passphrase.echoMode() == dialogs.QLineEdit.EchoMode.Normal


def test_login_ticking_save_without_pressing_save(qapp, tmp_path):
    from lxscp.dialogs import LoginDialog

    store = SiteStore(str(tmp_path / "s.json"))
    store.upsert(Site("srv", "example.com", username="bob"))
    d = LoginDialog(store)
    d.site_list.setCurrentRow(1)
    d.password.setText("pw")
    d.save_password.setChecked(True)
    d.passphrase.setText("phrase")
    d.save_passphrase.setChecked(True)
    d._login()
    d2 = LoginDialog(store)
    assert (d2.password.text(), d2.passphrase.text()) == ("pw", "phrase")


def test_unsaved_session_is_remembered_after_disconnect(window, sftp_server, monkeypatch):
    from lxscp import app as app_module

    seen = []

    class FakeLogin:
        def __init__(self, store, parent, initial=None):
            seen.append(initial)

        def exec(self):
            return True

        def params(self):
            return {"host": "127.0.0.1", "port": sftp_server.port, "username": USERNAME,
                    "password": PASSWORD, "passphrase": "kp", "site": ""}

    monkeypatch.setattr(app_module, "LoginDialog", FakeLogin)
    window.answers = [True]
    window.show_login()
    assert window.session.is_connected() and seen == [None]
    window.disconnect_session()
    window.show_login()
    assert seen[1]["password"] == PASSWORD and seen[1]["passphrase"] == "kp"


def test_prompted_password_updates_saved_site(window, sftp_server):
    window.site_store.upsert(Site("srv", "127.0.0.1", sftp_server.port, USERNAME, save_password=True),
                             password="old-wrong")
    window.answers = [True]
    window.passwords = [PASSWORD]
    assert window.connect_to({"host": "127.0.0.1", "port": sftp_server.port, "username": USERNAME,
                              "password": "old-wrong", "site": "srv"})
    site = window.site_store.load()[0]
    assert window.site_store.password(site) == PASSWORD


# -- Phase 1: data safety ------------------------------------------------------------------


def _open_for_edit(window, sftp_server, remote_root, monkeypatch, opened):
    from lxscp import app as app_module

    monkeypatch.setattr(app_module.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()))
    (remote_root / "config.ini").write_text("a=1\n")
    os.utime(remote_root / "config.ini", (1_500_000_000, 1_500_000_000))
    assert connect(window, sftp_server)
    select(window.remote, "config.ini")
    window._set_active(window.remote)
    window.edit_focused()
    window.wait_for_transfers()
    assert len(opened) == 1
    return opened[0]


def _save_local(path, text):
    with open(path, "w") as fh:
        fh.write(text)
    os.utime(path, (2_000_000_000, 2_000_000_000))


def _change_remote(remote_root):
    (remote_root / "config.ini").write_text("theirs=1\n")
    os.utime(remote_root / "config.ini", (1_700_000_000, 1_700_000_000))


@pytest.mark.parametrize("answer", ["overwrite", "reload", "cancel"])
def test_edit_conflict_prompt(window, sftp_server, remote_root, monkeypatch, answer):
    opened = []
    local = _open_for_edit(window, sftp_server, remote_root, monkeypatch, opened)
    _change_remote(remote_root)
    asked = []
    monkeypatch.setattr(window, "ask_edit_conflict", lambda path, deleted: asked.append((path, deleted)) or answer)
    _save_local(local, "mine=1\n")
    window._on_edited_file_changed(local)
    window._upload_edited_files()
    window.wait_for_transfers()
    assert asked == [("/config.ini", False)]
    remote_text = (remote_root / "config.ini").read_text()
    if answer == "overwrite":
        assert remote_text == "mine=1\n"
    elif answer == "reload":
        assert remote_text == "theirs=1\n" and open(local).read() == "theirs=1\n"
        assert len(opened) == 2  # reopened in the editor
    else:
        assert remote_text == "theirs=1\n" and open(local).read() == "mine=1\n"
    assert [p for p in os.listdir(remote_root) if "lxscp" in p] == []


def test_edit_without_conflict_does_not_ask_and_tracks_state(window, sftp_server, remote_root, monkeypatch):
    opened = []
    local = _open_for_edit(window, sftp_server, remote_root, monkeypatch, opened)
    monkeypatch.setattr(window, "ask_edit_conflict", lambda *a: pytest.fail("should not ask"))
    for text, stamp in (("a=2\n", 2_000_000_000), ("a=33\n", 2_000_000_100)):
        with open(local, "w") as fh:
            fh.write(text)
        os.utime(local, (stamp, stamp))
        window._on_edited_file_changed(local)
        window._upload_edited_files()
        window.wait_for_transfers()
        assert (remote_root / "config.ini").read_text() == text  # second save: state was updated


def test_edit_remote_deleted_asks(window, sftp_server, remote_root, monkeypatch):
    opened = []
    local = _open_for_edit(window, sftp_server, remote_root, monkeypatch, opened)
    (remote_root / "config.ini").unlink()
    asked = []
    monkeypatch.setattr(window, "ask_edit_conflict", lambda path, deleted: asked.append(deleted) or "overwrite")
    _save_local(local, "back\n")
    window._on_edited_file_changed(local)
    window._upload_edited_files()
    window.wait_for_transfers()
    assert asked == [True] and (remote_root / "config.ini").read_text() == "back\n"


def test_local_delete_goes_to_trash(window, local_root, fake_trash):
    (local_root / "old.txt").write_text("x")
    (local_root / "dir").mkdir()
    window.local.refresh()
    window._set_active(window.local)
    select(window.local, "old.txt", "dir")
    window.delete_selected()
    assert sorted(os.path.basename(p) for p in fake_trash) == ["dir", "old.txt"]
    assert not (local_root / "old.txt").exists()


def test_shift_delete_is_permanent(window, local_root, fake_trash):
    (local_root / "gone.txt").write_text("x")
    window.local.refresh()
    window._set_active(window.local)
    select(window.local, "gone.txt")
    seen = []
    window.confirm = lambda title, text: seen.append(text) or True
    assert QKeySequence("Shift+Delete") in window.act_delete_permanently.shortcuts()
    assert QKeySequence("Shift+F8") in window.act_delete_permanently.shortcuts()
    window.act_delete_permanently.trigger()
    assert not (local_root / "gone.txt").exists() and fake_trash == []
    assert "Permanently delete" in seen[0]


def test_trash_failure_offers_permanent_delete(window, local_root, monkeypatch):
    from PyQt6.QtCore import QFile

    monkeypatch.setattr(QFile, "moveToTrash", staticmethod(lambda path: (False, "")))
    (local_root / "f.txt").write_text("x")
    window.local.refresh()
    window._set_active(window.local)
    select(window.local, "f.txt")
    window.answers = [True, False]  # yes, trash it; no, don't delete permanently
    window.delete_selected()
    assert (local_root / "f.txt").exists()
    window.answers = [True, True]
    window.delete_selected()
    assert not (local_root / "f.txt").exists()


def test_remote_delete_says_permanent(window, sftp_server, remote_root):
    (remote_root / "f.txt").write_text("x")
    assert connect(window, sftp_server)
    window._set_active(window.remote)
    select(window.remote, "f.txt")
    seen = []
    window.confirm = lambda title, text: seen.append(text) or True
    window.delete_selected()
    window.wait_for_transfers()
    assert "Permanently" in seen[0] and "cannot be undone" in seen[0]
    assert not (remote_root / "f.txt").exists()


def test_batch_upload_skip_shows_summary(window, sftp_server, local_root, remote_root, monkeypatch):
    for name in ("a.txt", "b.txt", "c.txt"):
        (local_root / name).write_text(name)
    (remote_root / "b.txt").mkdir()  # makes b.txt fail
    window.local.refresh()
    assert connect(window, sftp_server)
    asked = []
    monkeypatch.setattr(window, "ask_transfer_error", lambda title, path, msg: asked.append(path) or "skip")
    assert window.upload([str(local_root / n) for n in ("a.txt", "b.txt", "c.txt")], "/", ask_target=False)
    window.wait_for_transfers()
    assert asked == [str(local_root / "b.txt")]
    assert (remote_root / "c.txt").read_text() == "c.txt"  # carried on after the failure
    title, text = window.errors[-1]
    assert title == "Uploading finished with errors" and "2 copied, 1 skipped" in text and "b.txt" in text


def test_remote_listing_is_asynchronous_and_ignores_stale_results(window, sftp_server, remote_root):
    (remote_root / "a").mkdir()
    (remote_root / "b").mkdir()
    (remote_root / "b" / "inside.txt").write_text("x")
    assert connect(window, sftp_server)
    window.remote.navigate("/a")
    assert window.remote.loading and window.remote.footer.text() == "Loading…"
    window.remote.navigate("/b")
    settle(window.remote)
    assert window.remote.current_path == "/b" and names(window.remote) == ["..", "inside.txt"]
    assert not window.remote.loading


def test_remote_symlinks_are_resolved_after_first_paint(window, sftp_server, remote_root):
    (remote_root / "real").mkdir()
    os.symlink(remote_root / "real", remote_root / "link")
    assert connect(window, sftp_server)
    entries = {e.name: e for e in window.remote._entries}
    assert entries["link"].is_dir and not entries["link"].link_pending
    assert names(window.remote) == ["link", "real"]  # sorted as a folder once resolved


# -- Phase 3: background transfer queue ----------------------------------------------------


def _blocking_job(window, gate, started):
    """Queue a job that holds the transfer channel until ``gate`` is set."""
    from lxscp.core import TransferResult
    from lxscp.transfers import UPLOAD

    def run(job, ctx):
        window._transfer_channel()
        started.set()
        while not gate.is_set():
            ctx.progress(1, 2, "x")
            time.sleep(0.01)
        return TransferResult(copied=1, total=1)

    return window._enqueue(UPLOAD, ["/blocker"], "/", run)


def _wait(event, window):
    deadline = time.monotonic() + 5
    while not event.is_set() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    assert event.is_set()


def test_browsing_while_a_transfer_runs(window, sftp_server, remote_root):
    import threading

    (remote_root / "elsewhere").mkdir()
    (remote_root / "elsewhere" / "x.txt").write_text("x")
    assert connect(window, sftp_server)
    gate, started = threading.Event(), threading.Event()
    job = _blocking_job(window, gate, started)
    _wait(started, window)
    # The transfer has its own SFTP channel, so the panel can still list folders.
    assert window._transfer_session.sftp is not window.session.sftp
    window.remote.navigate("/elsewhere")
    settle(window.remote)
    assert window.remote.current_path == "/elsewhere" and names(window.remote) == ["..", "x.txt"]
    assert window.transfer_progress.isVisible()
    gate.set()
    window.wait_for_transfers()
    assert job.status == "Done" and not window.transfer_progress.isVisible()


def test_queue_panel_rows_and_clear(window, sftp_server, local_root, remote_root):
    (local_root / "f.txt").write_text("hello")
    assert connect(window, sftp_server)
    window.upload([str(local_root / "f.txt")], "/", ask_target=False)
    window.wait_for_transfers()
    job = window.queue.jobs[-1]
    direction, what, _progress, _speed, status = window.transfer_panel.row_texts(job)
    assert direction == "↑ Upload" and what == "f.txt → /" and status == "Done"
    assert window.transfer_panel.clear_button.isEnabled()
    window.transfer_panel.clear_completed()
    assert window.queue.jobs == [] and window.transfer_panel.tree.topLevelItemCount() == 0
    assert (remote_root / "f.txt").read_text() == "hello"


def test_failed_job_can_be_retried_from_the_panel(window, sftp_server, local_root, remote_root):
    (local_root / "f.txt").write_text("v1")
    assert connect(window, sftp_server)
    window.upload([str(local_root / "f.txt")], "/missing-dir", ask_target=False)
    window.wait_for_transfers()
    job = window.queue.jobs[-1]
    assert job.status == "Failed" and window.errors[-1][0] == "Uploading failed"
    (remote_root / "missing-dir").mkdir()
    window.transfer_panel.tree.topLevelItem(0).setSelected(True)
    assert window.transfer_panel.retry_button.isEnabled()
    window.transfer_panel.retry_button.click()
    window.wait_for_transfers()
    assert job.status == "Done" and (remote_root / "missing-dir" / "f.txt").read_text() == "v1"


def test_close_with_queued_transfers_asks(window, sftp_server):
    import threading

    assert connect(window, sftp_server)
    gate, started = threading.Event(), threading.Event()
    job = _blocking_job(window, gate, started)
    _wait(started, window)
    window.answers = [False]
    assert not window.close()
    assert window.isVisible() and job.status == "Running"
    window.answers = [True]
    assert window.close()
    assert job.status == "Cancelled"


def test_disconnect_with_queued_transfers_asks_and_cancels(window, sftp_server):
    import threading

    assert connect(window, sftp_server)
    gate, started = threading.Event(), threading.Event()
    job = _blocking_job(window, gate, started)
    _wait(started, window)
    window.answers = [False]
    assert not window.disconnect_session() and window.session.is_connected()
    window.answers = [True]
    assert window.disconnect_session() and not window.session.is_connected()
    window.wait_for_transfers()
    assert job.status in ("Cancelled", "Failed")


def test_edit_save_jumps_the_queue(window, sftp_server, remote_root, local_root, monkeypatch):
    import threading

    opened = []
    local = _open_for_edit(window, sftp_server, remote_root, monkeypatch, opened)
    gate, started = threading.Event(), threading.Event()
    _blocking_job(window, gate, started)
    _wait(started, window)
    (local_root / "big.txt").write_text("queued normally")
    window.upload([str(local_root / "big.txt")], "/", ask_target=False)
    _save_local(local, "edited\n")
    window._on_edited_file_changed(local)
    window._upload_edited_files()
    waiting = [j.label or j.sources[0] for j in window.queue.jobs if j.status == "Queued"]
    assert waiting[0].startswith("config.ini (saving") and waiting[1].endswith("big.txt")
    gate.set()
    window.wait_for_transfers()
    assert (remote_root / "config.ini").read_text() == "edited\n"


# -- Phase 4: conflict dialog ---------------------------------------------------------------


def test_conflict_dialog_buttons(qapp):
    from lxscp.core import Conflict
    from lxscp.dialogs import ConflictDialog

    bigger_target = Conflict("/l/f", "/r/f", 10, 1_700_000_000, 20, 1_600_000_000)
    d = ConflictDialog(bigger_target, upload=True)
    assert not d.buttons["resume"].isEnabled()  # the target can't be a prefix of the source
    d.apply_all.setChecked(True)
    d.buttons["newer"].click()
    assert d.result_choice() == ("newer", True)

    partial = Conflict("/l/f", "/r/f", 20, 1_700_000_000, 10, 1_600_000_000)
    d = ConflictDialog(partial, upload=False)
    assert d.buttons["resume"].isEnabled()
    d.buttons["resume"].click()
    assert d.result_choice() == ("resume", False)
    d = ConflictDialog(partial, upload=False)
    d.apply_all.setChecked(True)
    d.buttons["cancel"].click()
    assert d.result_choice() == ("cancel", False)


def test_upload_asks_per_file_in_merged_folder(window, sftp_server, local_root, remote_root):
    (local_root / "site").mkdir()
    (local_root / "site" / "index.html").write_text("new")
    (local_root / "site" / "about.html").write_text("about")
    (remote_root / "site").mkdir()
    (remote_root / "site" / "index.html").write_text("old")
    window.local.refresh()
    assert connect(window, sftp_server)
    window.conflicts = [("rename", False)]
    assert window.upload([str(local_root / "site")], "/", ask_target=False)
    window.wait_for_transfers()
    assert [c.target for c in window.conflicts_seen] == ["/site/index.html"]
    assert (remote_root / "site" / "index (1).html").read_text() == "new"
    assert (remote_root / "site" / "index.html").read_text() == "old"
    assert (remote_root / "site" / "about.html").read_text() == "about"


def test_download_conflict_cancel(window, sftp_server, local_root, remote_root):
    (remote_root / "f.txt").write_text("remote")
    (local_root / "f.txt").write_text("local")
    assert connect(window, sftp_server)
    window.conflicts = [("cancel", False)]
    assert window.download(["/f.txt"], str(local_root), ask_target=False)
    window.wait_for_transfers()
    assert (local_root / "f.txt").read_text() == "local" and window.queue.jobs[-1].status == "Cancelled"


# -- Phase 5: compare and synchronize ----------------------------------------------------------


def _two_sides(local_root, remote_root):
    (local_root / "same.txt").write_text("same")
    (remote_root / "same.txt").write_text("same")
    for p in (local_root / "same.txt", remote_root / "same.txt"):
        os.utime(p, (1_600_000_000, 1_600_000_000))
    (local_root / "mine.txt").write_text("only local")
    (remote_root / "theirs.txt").write_text("only remote")
    (local_root / "page.html").write_text("new version")
    os.utime(local_root / "page.html", (1_700_000_000, 1_700_000_000))
    (remote_root / "page.html").write_text("old")
    os.utime(remote_root / "page.html", (1_600_000_000, 1_600_000_000))


def test_compare_directories_marks_both_panels(window, sftp_server, local_root, remote_root):
    _two_sides(local_root, remote_root)
    window.local.refresh()
    assert connect(window, sftp_server)
    window.compare_directories()
    window.wait_for_background()
    assert window.local.marks() == {"mine.txt": "＋ Only here", "page.html": "▲ Newer here"}
    assert window.remote.marks() == {"theirs.txt": "＋ Only here", "page.html": "▼ Older here"}
    assert not window.local.tree.isColumnHidden(6)
    item = next(window.local.tree.topLevelItem(i) for i in range(window.local.tree.topLevelItemCount())
                if window.local.tree.topLevelItem(i).text(0) == "mine.txt")
    assert item.text(6) == "＋ Only here" and item.background(0).color().alpha() > 0  # text and colour
    (local_root / "sub").mkdir()
    window.local.navigate(str(local_root / "sub"))
    assert window.local.marks() == {} and window.local.tree.isColumnHidden(6)


def test_synchronize_local_to_remote_with_delete(window, sftp_server, local_root, remote_root):
    from lxscp import sync

    _two_sides(local_root, remote_root)
    assert connect(window, sftp_server)
    actions = window.plan_synchronization(str(local_root), "/", sync.TO_REMOTE, True, True)
    planned = {(a.op, a.rel) for a in actions if a.op != sync.LEAVE}
    assert planned == {("upload", "mine.txt"), ("upload", "page.html"), ("delete_remote", "theirs.txt")}
    seen = []
    window.confirm = lambda title, text: seen.append(text) or False
    assert not window.run_sync([a for a in actions if a.op != sync.LEAVE])  # refused the loud delete warning
    assert "DELETE 1 item" in seen[0] and "cannot be undone" in seen[0]
    window.confirm = lambda title, text: True
    assert window.run_sync([a for a in actions if a.op != sync.LEAVE])
    window.wait_for_transfers()
    assert (remote_root / "mine.txt").read_text() == "only local"
    assert (remote_root / "page.html").read_text() == "new version"
    assert not (remote_root / "theirs.txt").exists()


def test_synchronize_both_ways_into_new_subfolder(window, sftp_server, local_root, remote_root):
    from lxscp import sync

    _two_sides(local_root, remote_root)
    (remote_root / "docs").mkdir()
    (remote_root / "docs" / "guide.txt").write_text("guide")
    (local_root / "docs").mkdir()
    (local_root / "docs" / "local-only").mkdir()
    (local_root / "docs" / "local-only" / "n.txt").write_text("n")
    assert connect(window, sftp_server)
    actions = window.plan_synchronization(str(local_root), "/", sync.BOTH_WAYS, True, False)
    assert window.run_sync([a for a in actions if a.op != sync.LEAVE])
    window.wait_for_transfers()
    assert (local_root / "theirs.txt").read_text() == "only remote"
    assert (local_root / "docs" / "guide.txt").read_text() == "guide"
    assert (remote_root / "docs" / "local-only" / "n.txt").read_text() == "n"
    assert (remote_root / "page.html").read_text() == "new version"


def test_sync_dialog_preview(qapp):
    from lxscp import sync
    from lxscp.dialogs import SyncDialog

    calls = []

    def planner(direction, recursive, delete_extra, done):
        calls.append((direction, recursive, delete_extra))
        done([sync.SyncAction(sync.UPLOAD, "a.txt", "/l/a.txt", "/r/a.txt"),
              sync.SyncAction(sync.DELETE_REMOTE, "b.txt", "/l/b.txt", "/r/b.txt"),
              sync.SyncAction(sync.LEAVE, "c.txt", "/l/c.txt", "/r/c.txt", reason="newer on the target")], None)

    d = SyncDialog("/l", "/r", planner)
    assert not d.run_button.isEnabled() and not d.delete_warning.isVisibleTo(d)
    d.delete_extra.setChecked(True)
    assert d.delete_warning.isVisibleTo(d)
    d.preview_button.click()
    assert calls == [("to_remote", True, True)]
    assert d.preview.count() == 3 and d.run_button.isEnabled()
    assert "including 1 delete" in d.summary.text()
    assert [a.rel for a in d.planned()] == ["a.txt", "b.txt"]
    d.both.setChecked(True)  # changing options invalidates the preview
    assert not d.run_button.isEnabled() and not d.delete_extra.isEnabled() and d.planned() == []


def test_keep_remote_up_to_date(window, sftp_server, local_root, remote_root):
    (local_root / "watched.txt").write_text("v1")
    window.local.refresh()
    assert connect(window, sftp_server)
    window.act_keep_up.trigger()  # confirm() answers yes
    assert window.act_keep_up.isChecked() and window.keep_up_label.isVisible()
    assert "Keeping / up to date" in window.keep_up_label.text()
    (local_root / "watched.txt").write_text("v2 longer")
    (local_root / "new").mkdir()
    (local_root / "new" / "deep.txt").write_text("deep")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not (remote_root / "new" / "deep.txt").exists():
        QApplication.processEvents()  # the file watcher and the 1 s debounce do the rest
        window.wait_for_transfers(1)
    assert (remote_root / "watched.txt").read_text() == "v2 longer"
    assert (remote_root / "new" / "deep.txt").read_text() == "deep"
    window.act_keep_up.trigger()
    assert not window.act_keep_up.isChecked() and not window.keep_up_label.isVisible()
    window.disconnect_session()
    assert not window.act_keep_up.isEnabled()


# -- Phase 6: conveniences and tabs ----------------------------------------------------------


def test_type_to_filter(window, local_root):
    for name in ("alpha.txt", "beta.txt", "alphabet.md"):
        (local_root / name).write_text(name)
    window.local.refresh()
    window.local.tree.setFocus()
    QTest.keyClicks(window.local.tree, "alp")
    assert window.local.filter_edit.isVisible() and window.local.filter_edit.text() == "alp"
    visible = [window.local.tree.topLevelItem(i).text(0) for i in range(window.local.tree.topLevelItemCount())
               if not window.local.tree.topLevelItem(i).isHidden()]
    assert visible == ["alpha.txt", "alphabet.md"]
    assert "filter: 2 shown" in window.local.footer.text()
    window.local.tree.selectAll()
    assert sorted(e.name for e in window.local.selected_entries()) == ["alpha.txt", "alphabet.md"]
    QTest.keyClick(window.local.filter_edit, Qt.Key.Key_Escape)
    assert not window.local.filter_edit.isVisible()
    assert all(not window.local.tree.topLevelItem(i).isHidden() for i in range(window.local.tree.topLevelItemCount()))


def test_show_hidden_toggle(window, sftp_server, local_root, remote_root):
    (local_root / ".secret").write_text("x")
    (local_root / "plain.txt").write_text("x")
    (remote_root / ".env").write_text("x")
    (remote_root / "index.html").write_text("x")
    window.local.refresh()
    assert connect(window, sftp_server)
    assert ".secret" in names(window.local) and ".env" in names(window.remote)
    window.act_show_hidden.trigger()
    assert not window.act_show_hidden.isChecked()
    assert ".secret" not in names(window.local) and ".env" not in names(window.remote)
    assert "(1 hidden)" in window.local.footer.text()
    assert ".secret" in window.local.entry_names()  # still known, e.g. for rename clashes
    assert window.settings.value("show_hidden", type=bool) is False
    window.act_show_hidden.trigger()
    assert ".secret" in names(window.local)


def test_copy_path_and_url(window, sftp_server, local_root, remote_root):
    (local_root / "a.txt").write_text("a")
    (remote_root / "my file.txt").write_text("x")
    window.local.refresh()
    select(window.local, "a.txt")
    window._set_active(window.local)
    window.copy_path()
    assert QApplication.clipboard().text() == str(local_root / "a.txt")
    assert connect(window, sftp_server)
    select(window.remote, "my file.txt")
    window._set_active(window.remote)
    window.copy_url()
    assert QApplication.clipboard().text() == f"sftp://{USERNAME}@127.0.0.1:{sftp_server.port}/my%20file.txt"


def test_open_containing_folder(window, local_root, monkeypatch):
    from lxscp import app as app_module

    opened = []
    monkeypatch.setattr(app_module.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()))
    window._set_active(window.local)
    window.open_containing_folder()
    assert opened == [str(local_root)]


def test_open_ssh_terminal_here(window, sftp_server, remote_root, monkeypatch):
    launched = []
    monkeypatch.setattr(window, "launch", launched.append)
    monkeypatch.setenv("TERMINAL", "xterm")
    monkeypatch.setattr("lxscp.terminal.shutil.which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr("lxscp.terminal.current_platform", lambda: "linux")  # same result on a Mac runner
    (remote_root / "my dir").mkdir()
    assert connect(window, sftp_server)
    select(window.remote, "my dir")
    window._set_active(window.remote)
    window.open_terminal()
    argv = launched[0]
    assert argv[:2] == ["xterm", "-e"] and argv[2:5] == ["ssh", "-t", "-p"]
    assert argv[-2] == f"{USERNAME}@127.0.0.1" and argv[-1] == "cd '/my dir' && exec $SHELL -l"


def test_tabs_have_their_own_sessions_and_queues(window, sftp_server, local_root, remote_root, tmp_path):
    from sftp_server import SFTPTestServer

    other_root = tmp_path / "other-remote"
    other_root.mkdir()
    (other_root / "on-second.txt").write_text("2")
    other = SFTPTestServer(str(other_root))
    try:
        assert connect(window, sftp_server)
        first = window.tab
        assert window.tab_widget.tabBar().isHidden()  # one tab: looks like before
        window.answers = [True]
        assert window.open_session({"host": "127.0.0.1", "port": other.port, "username": USERNAME,
                                    "password": PASSWORD})
        second = window.tab
        settle(window.remote)
        assert second is not first and len(window.tabs) == 2 and not window.tab_widget.tabBar().isHidden()
        assert second.session is not first.session and second.queue is not first.queue
        assert names(window.remote) == ["on-second.txt"]
        assert f":{other.port}" in window.windowTitle()

        # Upload from the second tab goes to the second server, even after switching back.
        (local_root / "up.txt").write_text("up")
        window.local.refresh()
        window.upload([str(local_root / "up.txt")], "/", ask_target=False)
        window.tab_widget.setCurrentIndex(0)
        assert window.tab is first and f":{sftp_server.port}" in window.windowTitle()
        window.wait_for_transfers()
        assert (other_root / "up.txt").read_text() == "up" and not (remote_root / "up.txt").exists()
        assert window.transfer_stack.currentWidget() is first.transfer_panel

        # Closing a tab disconnects only that session; the last tab is kept.
        assert window.close_tab(window.tab_widget.indexOf(second.splitter))
        assert len(window.tabs) == 1 and not second.session.is_connected() and first.session.is_connected()
        assert window.close_tab()
        assert len(window.tabs) == 1 and not window.session.is_connected()
    finally:
        other.stop()


def test_close_tab_with_transfers_asks(window, sftp_server):
    import threading

    assert connect(window, sftp_server)
    window.add_tab()
    window.tab_widget.setCurrentIndex(0)
    gate, started = threading.Event(), threading.Event()
    job = _blocking_job(window, gate, started)
    _wait(started, window)
    window.answers = [False]
    assert not window.close_tab(0) and len(window.tabs) == 2
    window.answers = [True]
    assert window.close_tab(0) and len(window.tabs) == 1
    window.wait_for_transfers()
    assert job.status in ("Cancelled", "Failed")


# -- Phase 7: F5 and the keyring notice -----------------------------------------------------


def test_f5_copies_without_asking_and_shift_f5_asks(window, sftp_server, local_root, remote_root, monkeypatch):
    (local_root / "f.txt").write_text("f")
    window.local.refresh()
    assert connect(window, sftp_server)
    asked = []
    monkeypatch.setattr(window, "ask_text", lambda title, label, text="": asked.append(label) or text)
    select(window.local, "f.txt")
    window._set_active(window.local)
    assert QKeySequence("F5") in window.act_copy.shortcuts()
    window.act_copy.trigger()
    window.wait_for_transfers()
    assert asked == [] and (remote_root / "f.txt").read_text() == "f"

    assert QKeySequence("Shift+F5") in window.act_copy_to.shortcuts()
    window.act_copy_to.trigger()
    window.wait_for_transfers()
    assert asked == ["Upload 'f.txt' to remote directory:"]

    window.act_f5_asks.trigger()  # the preference restores the old behaviour
    assert window.settings.value("f5_asks_target", type=bool) is True
    window.act_copy.trigger()
    window.wait_for_transfers()
    assert len(asked) == 2
    window.act_f5_asks.trigger()


def test_login_dialog_warns_when_no_keyring(qapp, tmp_path):
    from lxscp.dialogs import LoginDialog
    from lxscp.passwords import PasswordStore

    store = SiteStore(str(tmp_path / "s.json"), PasswordStore(str(tmp_path / "p.json"), use_keyring=False))
    d = LoginDialog(store)
    messages = []
    d.inform = lambda title, text: messages.append(text)
    d.save_password.click()
    assert len(messages) == 1 and store.passwords.backend_name in messages[0]
    d.save_passphrase.click()  # told once per dialog
    d.save_password.click()  # unticking never warns
    assert len(messages) == 1

    class FakeKeyring:
        pass

    with_keyring = PasswordStore(str(tmp_path / "p2.json"), use_keyring=False)
    with_keyring._keyring = FakeKeyring()
    d2 = LoginDialog(SiteStore(str(tmp_path / "s2.json"), with_keyring))
    d2.inform = lambda title, text: messages.append(text)
    d2.save_password.click()
    assert len(messages) == 1


# -- memory and stability ----------------------------------------------------------------------


def _settle_closed(seconds=1.0):
    import gc

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    gc.collect()


def test_closing_a_tab_while_it_lists_is_safe_and_frees_it(window, sftp_server, remote_root):
    import weakref

    from lxscp import panels

    for i in range(500):
        (remote_root / f"f{i}").write_text("x")
    params = {"host": "127.0.0.1", "port": sftp_server.port, "username": USERNAME, "password": PASSWORD}
    window.answers = [True]
    assert connect(window, sftp_server)
    refs = []
    for _ in range(3):
        assert window.open_session(params)
        window.remote.navigate("/")  # a listing still running when the tab closes
        refs.append(weakref.ref(window.tab))
        assert window.close_tab(ask=False)
    _settle_closed()
    assert len(window.tabs) == 1
    assert all(r() is None for r in refs)  # closed tabs are freed
    assert not panels._RUNNING


def test_closing_a_tab_mid_transfer_cancels_without_asking(window, sftp_server, local_root, monkeypatch):
    (local_root / "big.bin").write_bytes(os.urandom(20_000_000))
    asked = []
    monkeypatch.setattr(window, "ask_transfer_error", lambda *a: asked.append(a) or "abort")
    params = {"host": "127.0.0.1", "port": sftp_server.port, "username": USERNAME, "password": PASSWORD}
    window.answers = [True]
    assert connect(window, sftp_server)
    assert window.open_session(params)
    tab = window.tab
    window.upload([str(local_root / "big.bin")], "/", ask_target=False)
    deadline = time.monotonic() + 5
    while not any(j.status == "Running" for j in tab.queue.jobs) and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    assert window.close_tab(ask=False)
    deadline = time.monotonic() + 10
    while any(t.is_alive() for t in tab.queue._threads) and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    assert not any(t.is_alive() for t in tab.queue._threads)
    assert asked == [] and tab.queue.jobs[0].status in ("Cancelled", "Failed")


def test_burst_of_finished_jobs_refreshes_once(window, sftp_server, local_root, monkeypatch):
    for i in range(5):
        (local_root / f"f{i}.txt").write_text("x")
    assert connect(window, sftp_server)
    calls = []
    original = window.remote.refresh
    monkeypatch.setattr(window.remote, "refresh", lambda: (calls.append(1), original()))
    for i in range(5):
        window.upload([str(local_root / f"f{i}.txt")], "/", ask_target=False)
    window.wait_for_transfers()
    assert 1 <= len(calls) < 5


# -- icons view, thumbnails and image previews -------------------------------------------------


def make_png(path, width=64, height=48, color="red"):
    from PyQt6.QtGui import QColor, QImage

    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor(color))
    assert image.save(str(path), "PNG")


def wait_until(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    raise AssertionError("condition not reached")


def item_named(panel, name):
    tree = panel.tree
    return next(tree.topLevelItem(i) for i in range(tree.topLevelItemCount()) if tree.topLevelItem(i).text(0) == name)


@pytest.fixture
def details_afterwards(window):
    yield
    for side in ("local", "remote"):
        window.settings.setValue(f"view_mode/{side}", "details")


def test_icons_view_shares_items_selection_and_filter(window, local_root, details_afterwards):
    from lxscp.panels import ICONS

    for name in ("alpha.txt", "beta.txt", "gamma.png"):
        (local_root / name).write_text("x")
    window.local.refresh()
    window._set_active(window.local)
    window.act_view_icons.trigger()
    panel = window.local
    assert panel.view_mode == ICONS and panel.views.currentWidget() is panel.icon_view
    assert window.settings.value("view_mode/local") == ICONS  # remembered for new tabs
    assert window.settings.value("view_mode/remote", "details") == "details"
    select(panel, "beta.txt")
    assert [e.name for e in panel.selected_entries()] == ["beta.txt"]
    assert panel.icon_view.selectionModel() is panel.tree.selectionModel()
    panel.start_filter("al")
    row = panel.tree.indexOfTopLevelItem(item_named(panel, "beta.txt"))
    assert panel.icon_view.isRowHidden(row)
    panel.clear_filter()
    assert not panel.icon_view.isRowHidden(row)
    window.add_tab()
    assert window.local.view_mode == ICONS and window.remote.view_mode == "details"
    window.act_view_details.trigger()
    assert window.local.view() is window.local.tree


def test_icons_view_drop_and_context_menu_signals(window, local_root, monkeypatch, details_afterwards):
    shown = []
    monkeypatch.setattr(window, "_context_menu", lambda panel, pos: shown.append(panel))
    monkeypatch.setattr(window, "download", lambda *a, **k: True)
    window.local.set_view_mode("icons")
    (local_root / "a.txt").write_text("x")
    window.local.refresh()
    dropped, menus = [], []
    window.local.tree.files_dropped.connect(lambda *a: dropped.append(a))
    window.local.context_menu_requested.connect(menus.append)
    window.local.icon_view.files_dropped.emit(["/r/x"], "remote", "")
    window.local.icon_view.customContextMenuRequested.emit(window.local.icon_view.rect().center())
    assert dropped == [(["/r/x"], "remote", "")] and len(menus) == 1 and shown == [window.local]


def test_local_thumbnails_load_for_images_only(window, local_root, details_afterwards):
    make_png(local_root / "a.png")
    make_png(local_root / "b.png", color="blue")
    (local_root / "broken.png").write_bytes(b"not an image")
    (local_root / "notes.txt").write_text("x")
    window.local.refresh()
    panel = window.local
    assert not item_named(panel, "a.png").has_thumbnail  # Details view: nothing is read
    panel.set_view_mode("icons")
    wait_until(lambda: item_named(panel, "a.png").has_thumbnail and item_named(panel, "b.png").has_thumbnail)
    wait_until(lambda: not panel.image_loader().busy())
    assert not item_named(panel, "broken.png").has_thumbnail
    assert not item_named(panel, "notes.txt").has_thumbnail
    # Thumbnails are kept: listing the folder again shows them straight away.
    panel.refresh()
    assert item_named(panel, "a.png").has_thumbnail


def test_remote_thumbnails_are_read_without_writing_files(window, sftp_server, remote_root, local_root,
                                                          tmp_path, details_afterwards):
    make_png(remote_root / "photo.png", 300, 200)
    assert connect(window, sftp_server)
    before = sorted(os.listdir(tmp_path)), sorted(os.listdir(local_root))
    window.remote.set_view_mode("icons")
    wait_until(lambda: item_named(window.remote, "photo.png").has_thumbnail)
    icon = item_named(window.remote, "photo.png").icon(0)
    assert max(icon.availableSizes()[0].width(), icon.availableSizes()[0].height()) <= 128
    assert window.remote._image_channel is not None  # its own channel: browsing is never held up
    assert (sorted(os.listdir(tmp_path)), sorted(os.listdir(local_root))) == before
    assert window.disconnect_session()
    assert window.remote._image_channel is None


def test_preview_remote_images_and_page_through_them(window, sftp_server, remote_root, local_root, tmp_path):
    make_png(remote_root / "a.png", 640, 480)
    make_png(remote_root / "b.png", 20, 10, color="green")
    (remote_root / "c.txt").write_text("x")
    assert connect(window, sftp_server)
    before = sorted(os.listdir(tmp_path)), sorted(os.listdir(local_root))
    window.remote._on_item_activated(item_named(window.remote, "a.png"), 0)  # double-click
    preview = window._preview
    assert preview.isVisible() and [e.name for e in preview.entries] == ["a.png", "b.png"]
    wait_until(lambda: preview.image_size is not None)
    assert (preview.image_size.width(), preview.image_size.height()) == (640, 480)
    assert "640 × 480" in preview.info.text() and "1 of 2" in preview.info.text()
    QTest.keyClick(preview, Qt.Key.Key_Right)
    wait_until(lambda: preview.image_size is not None)
    assert (preview.image_size.width(), preview.image_size.height()) == (20, 10)
    assert [e.name for e in window.remote.selected_entries()] == ["b.png"]  # follows the preview
    QTest.keyClick(preview, Qt.Key.Key_Right)  # wraps around
    wait_until(lambda: preview.image_size is not None and preview.index == 0)
    QTest.keyClick(preview, Qt.Key.Key_Escape)
    assert not preview.isVisible() and preview.entries == []
    assert (sorted(os.listdir(tmp_path)), sorted(os.listdir(local_root))) == before
    assert window.queue.jobs == []  # no download job either


def test_preview_with_f3_space_and_errors(window, local_root):
    make_png(local_root / "pic.png")
    (local_root / "bad.png").write_bytes(b"nope")
    (local_root / "doc.txt").write_text("x")
    window.local.refresh()
    window._set_active(window.local)
    select(window.local, "doc.txt")
    window.act_preview.trigger()  # not an image: nothing to show
    assert window._preview is None
    select(window.local, "pic.png")
    window.local.tree.setFocus()
    QTest.keyClick(window.local.tree, Qt.Key.Key_Space)
    preview = window._preview
    wait_until(lambda: preview.image_size is not None)
    preview.close()
    select(window.local, "bad.png")
    window.act_preview.trigger()
    wait_until(lambda: preview.error != "")
    assert "Cannot show this image" in preview.error and preview.view.text() == preview.error
    preview.close()


def test_closing_a_tab_closes_its_preview_and_frees_it(window, sftp_server, remote_root, details_afterwards):
    import weakref

    for i in range(30):
        make_png(remote_root / f"p{i}.png", 400, 300)
    params = {"host": "127.0.0.1", "port": sftp_server.port, "username": USERNAME, "password": PASSWORD}
    window.answers = [True]
    assert connect(window, sftp_server)
    assert window.open_session(params)
    tab = window.tab
    settle(tab.remote)
    tab.remote.set_view_mode("icons")  # thumbnails loading when the tab closes
    window.preview_image(tab.remote, item_named(tab.remote, "p0.png").entry)
    loader = tab.remote.image_loader()
    ref = weakref.ref(tab)
    del tab
    assert window.close_tab(ask=False)
    assert not window._preview.isVisible()
    wait_until(lambda: loader._thread is None or not loader._thread.is_alive())
    _settle_closed()
    assert ref() is None


# -- back and forward --------------------------------------------------------------------------


def test_mouse_back_and_forward_buttons_go_through_visited_folders(window, sftp_server, remote_root):
    from PyQt6.QtCore import QPoint

    (remote_root / "a" / "deep").mkdir(parents=True)
    (remote_root / "b").mkdir()
    assert connect(window, sftp_server)
    panel = window.remote
    assert not panel.can_go_back()
    for path in ("/a", "/a/deep", "/b"):
        panel.navigate(path)
        settle(panel)
    panel.refresh()  # refreshing is not a move
    settle(panel)

    def click(button, view=None):
        view = view or panel.view()
        QTest.mouseClick(view.viewport(), button, Qt.KeyboardModifier.NoModifier, QPoint(5, 5))
        settle(panel)

    click(Qt.MouseButton.BackButton)
    assert panel.current_path == "/a/deep"
    click(Qt.MouseButton.BackButton)
    assert panel.current_path == "/a"
    assert [e.name for e in panel.target_entries()] == ["deep"]  # cursor on the folder we came from
    click(Qt.MouseButton.ForwardButton)
    assert panel.current_path == "/a/deep"
    panel.set_view_mode("icons")  # works in the Icons view too
    click(Qt.MouseButton.BackButton)
    assert panel.current_path == "/a"
    panel.set_view_mode("details")
    click(Qt.MouseButton.BackButton)
    assert panel.current_path == "/" and not panel.can_go_back()
    click(Qt.MouseButton.BackButton)  # nothing further back: stays put
    assert panel.current_path == "/"
    # Going somewhere new drops the Forward list, like a web browser.
    panel.navigate("/b")
    settle(panel)
    assert not panel.can_go_forward()


def test_back_skips_folders_that_are_gone_and_keyboard_works(window, local_root, monkeypatch):
    import shutil

    from PyQt6.QtWidgets import QMessageBox

    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(a))

    (local_root / "one").mkdir()
    (local_root / "two").mkdir()
    panel = window.local
    panel.navigate(str(local_root / "one"))
    panel.navigate(str(local_root / "two"))
    shutil.rmtree(local_root / "one")
    window.activateWindow()  # shortcuts only reach the active window
    QTest.qWaitForWindowExposed(window)
    QApplication.processEvents()
    panel.tree.setFocus()
    QTest.keySequence(panel.tree, QKeySequence(QKeySequence.StandardKey.Back))
    assert panel.current_path == str(local_root / "two")  # "one" is gone (error shown)...
    assert len(warnings) == 1 and panel.can_go_back()  # ...and forgotten
    QTest.keySequence(panel.tree, QKeySequence(QKeySequence.StandardKey.Back))
    assert panel.current_path == str(local_root)
    QTest.keySequence(panel.tree, QKeySequence(QKeySequence.StandardKey.Forward))
    assert panel.current_path == str(local_root / "two")
