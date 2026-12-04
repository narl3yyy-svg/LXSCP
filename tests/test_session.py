import os
import threading

import paramiko
import pytest

from lxscp.core import RemoteSession, TransferCancelled, UnknownHostKey, trust_host_key
from sftp_server import PASSWORD, USERNAME


def test_unknown_host_key_is_reported_then_trusted(sftp_server, tmp_path):
    known_hosts = str(tmp_path / "kh")
    s = RemoteSession(known_hosts_path=known_hosts)
    with pytest.raises(UnknownHostKey) as info:
        s.connect("127.0.0.1", sftp_server.port, USERNAME, PASSWORD)
    err = info.value
    assert err.hostname == f"[127.0.0.1]:{sftp_server.port}"
    assert err.fingerprint.startswith("SHA256:")
    assert not s.is_connected()

    trust_host_key(err.hostname, err.key, known_hosts)
    s.connect("127.0.0.1", sftp_server.port, USERNAME, PASSWORD)
    assert s.is_connected()
    assert s.home == "/"
    s.disconnect()
    assert not s.is_connected()


def test_changed_host_key_is_rejected(sftp_server, tmp_path):
    known_hosts = str(tmp_path / "kh")
    other_key = paramiko.RSAKey.generate(2048)
    trust_host_key(f"[127.0.0.1]:{sftp_server.port}", other_key, known_hosts)
    s = RemoteSession(known_hosts_path=known_hosts)
    with pytest.raises(paramiko.BadHostKeyException):
        s.connect("127.0.0.1", sftp_server.port, USERNAME, PASSWORD)
    assert not s.is_connected()


def test_wrong_password(sftp_server, session, tmp_path):
    s = RemoteSession(known_hosts_path=session.known_hosts_path)
    with pytest.raises(paramiko.AuthenticationException):
        s.connect("127.0.0.1", sftp_server.port, USERNAME, "wrong")
    assert not s.is_connected()


def test_connect_validation():
    s = RemoteSession()
    with pytest.raises(ValueError):
        s.connect("", 22, "user")
    with pytest.raises(ValueError):
        s.connect("host", 22, "")
    with pytest.raises(RuntimeError):
        s.list_dir("/")


def test_list_dir(session, remote_root):
    (remote_root / "sub").mkdir()
    (remote_root / "b.txt").write_bytes(b"hello")
    (remote_root / "a.txt").write_bytes(b"")
    os.symlink(remote_root / "sub", remote_root / "sublink")
    entries = session.list_dir("/")
    assert [e.name for e in entries] == ["sub", "sublink", "a.txt", "b.txt"]
    by_name = {e.name: e for e in entries}
    assert by_name["b.txt"].size == 5 and by_name["b.txt"].path == "/b.txt"
    assert by_name["sublink"].is_dir and by_name["sublink"].is_link
    assert by_name["sub"].mode != 0


def test_read_bytes_into_memory(session, remote_root):
    (remote_root / "pic.png").write_bytes(b"x" * 5000)
    assert session.read_bytes("/pic.png", 5000) == b"x" * 5000
    with pytest.raises(ValueError, match="too big"):
        session.read_bytes("/pic.png", 4999)
    with pytest.raises(FileNotFoundError):
        session.read_bytes("/missing.png", 100)


def test_upload_and_download_tree(session, local_root, remote_root, tmp_path):
    src = local_root / "project"
    (src / "nested" / "deep").mkdir(parents=True)
    (src / "readme.md").write_text("hello world")
    (src / "nested" / "data.bin").write_bytes(os.urandom(300_000))
    (src / "nested" / "deep" / "empty").write_bytes(b"")
    single = local_root / "single.txt"
    single.write_text("one")
    os.utime(single, (1_600_000_000, 1_600_000_000))

    calls = []
    result = session.upload([str(src), str(single)], "/", progress=lambda d, t, n: calls.append((d, t)))
    assert result.copied == 4 and result.skipped == []
    assert (remote_root / "project" / "nested" / "data.bin").read_bytes() == (src / "nested" / "data.bin").read_bytes()
    assert (remote_root / "project" / "nested" / "deep" / "empty").exists()
    assert (remote_root / "single.txt").read_text() == "one"
    assert int(os.path.getmtime(remote_root / "single.txt")) == 1_600_000_000  # timestamps preserved
    total = 300_000 + len("hello world") + 3
    assert calls[-1] == (total, total)
    assert all(d <= t for d, t in calls)

    dest = tmp_path / "downloaded"
    dest.mkdir()
    assert session.download(["/project", "/single.txt"], str(dest)).copied == 4
    assert (dest / "project" / "nested" / "data.bin").read_bytes() == (src / "nested" / "data.bin").read_bytes()
    assert (dest / "project" / "readme.md").read_text() == "hello world"
    assert int(os.path.getmtime(dest / "single.txt")) == 1_600_000_000


def test_upload_overwrites_and_merges(session, local_root, remote_root):
    (remote_root / "dir").mkdir()
    (remote_root / "dir" / "keep.txt").write_text("keep")
    (remote_root / "dir" / "f.txt").write_text("old content that is longer")
    (local_root / "dir").mkdir()
    (local_root / "dir" / "f.txt").write_text("new")
    session.upload([str(local_root / "dir")], "/")
    assert (remote_root / "dir" / "f.txt").read_text() == "new"
    assert (remote_root / "dir" / "keep.txt").read_text() == "keep"


def test_upload_onto_file_with_folder_name_fails(session, local_root, remote_root):
    (remote_root / "clash").write_text("i am a file")
    (local_root / "clash").mkdir()
    (local_root / "clash" / "x").write_text("x")
    with pytest.raises(NotADirectoryError):
        session.upload([str(local_root / "clash")], "/")


def test_mkdir_rename_chmod_delete(session, remote_root):
    session.mkdir("/new")
    assert (remote_root / "new").is_dir()
    session.rename("/new", "/renamed")
    assert (remote_root / "renamed").is_dir() and not (remote_root / "new").exists()
    (remote_root / "renamed" / "a").mkdir()
    (remote_root / "renamed" / "a" / "f.txt").write_text("x")
    (remote_root / "top.txt").write_text("t")
    session.chmod("/top.txt", 0o600)
    assert oct(os.stat(remote_root / "top.txt").st_mode & 0o777) == oct(0o600)
    os.symlink(remote_root / "renamed", remote_root / "link")
    session.delete(["/link"])  # deletes only the link, not its target
    assert (remote_root / "renamed" / "a" / "f.txt").exists()
    session.delete(["/renamed", "/top.txt"])
    assert os.listdir(remote_root) == []
    assert not session.exists("/renamed")
    with pytest.raises(ValueError):
        session.delete(["/"])


def test_cancel_upload_removes_partial_file(session, local_root, remote_root):
    big = local_root / "big.bin"
    big.write_bytes(os.urandom(2_000_000))
    cancel = threading.Event()

    def progress(done, total, name):
        if done > 100_000:
            cancel.set()

    with pytest.raises(TransferCancelled):
        session.upload([str(big)], "/", progress=progress, cancel_event=cancel)
    assert not (remote_root / "big.bin").exists()
    assert session.is_connected()
    session.upload([str(big)], "/")  # session still usable
    assert (remote_root / "big.bin").stat().st_size == 2_000_000


def test_cancel_download_removes_partial_file(session, remote_root, tmp_path):
    (remote_root / "big.bin").write_bytes(os.urandom(2_000_000))
    cancel = threading.Event()

    def progress(done, total, name):
        if done > 100_000:
            cancel.set()

    with pytest.raises(TransferCancelled):
        session.download(["/big.bin"], str(tmp_path), progress=progress, cancel_event=cancel)
    assert not (tmp_path / "big.bin").exists()
    assert session.list_dir("/")[0].name == "big.bin"


# -- Phase 1: atomic transfers and per-file errors ------------------------------------------


def _parts(root):
    return [p for p in root.rglob("*") if p.name.endswith(".lxscp-part") or p.name.endswith(".lxscp-old")]


def test_upload_failing_midway_keeps_original(session, local_root, remote_root):
    (remote_root / "data.bin").write_bytes(b"original")
    (local_root / "data.bin").write_bytes(os.urandom(2_000_000))

    def progress(done, total, name):
        if done > 100_000:
            raise OSError("No space left on device")  # e.g. the disk filled up

    with pytest.raises(OSError, match="No space left"):
        session.upload([str(local_root / "data.bin")], "/", progress=progress)
    assert (remote_root / "data.bin").read_bytes() == b"original"
    assert _parts(remote_root) == []


def test_upload_dropped_connection_keeps_original(session, sftp_server, local_root, remote_root):
    (remote_root / "data.bin").write_bytes(b"original")
    (local_root / "data.bin").write_bytes(os.urandom(2_000_000))

    def progress(done, total, name):
        if done > 100_000:
            for t in sftp_server.transports:
                t.close()

    with pytest.raises(Exception):
        session.upload([str(local_root / "data.bin")], "/", progress=progress)
    assert (remote_root / "data.bin").read_bytes() == b"original"
    # The server can't be told to delete the part file once the link is gone; it must
    # never be under the real name though.
    assert all(p.name.startswith(".") for p in _parts(remote_root))


def test_upload_overwrite_keeps_permissions(session, local_root, remote_root):
    (remote_root / "script.sh").write_text("old")
    os.chmod(remote_root / "script.sh", 0o750)
    (local_root / "script.sh").write_text("new")
    os.chmod(local_root / "script.sh", 0o644)
    session.upload([str(local_root / "script.sh")], "/")
    assert (remote_root / "script.sh").read_text() == "new"
    assert os.stat(remote_root / "script.sh").st_mode & 0o777 == 0o750
    assert _parts(remote_root) == []


def test_upload_without_posix_rename_falls_back(tmp_path, local_root, remote_root):
    from sftp_server import SFTPTestServer

    server = SFTPTestServer(str(remote_root), posix_rename=False)
    try:
        s = RemoteSession(known_hosts_path=str(tmp_path / "kh2"))
        try:
            s.connect("127.0.0.1", server.port, USERNAME, PASSWORD)
        except UnknownHostKey as exc:
            trust_host_key(exc.hostname, exc.key, s.known_hosts_path)
            s.connect("127.0.0.1", server.port, USERNAME, PASSWORD)
        (remote_root / "f.txt").write_text("old")
        (local_root / "f.txt").write_text("new")
        s.upload([str(local_root / "f.txt")], "/")
        assert (remote_root / "f.txt").read_text() == "new"
        s.upload([str(local_root / "f.txt")], "/")  # again, onto an existing file
        assert sorted(os.listdir(remote_root)) == ["f.txt"]
        s.disconnect()
    finally:
        server.stop()


def test_download_failing_midway_keeps_original(session, remote_root, local_root):
    (remote_root / "big.bin").write_bytes(os.urandom(2_000_000))
    (local_root / "big.bin").write_bytes(b"mine")

    def progress(done, total, name):
        if done > 100_000:
            raise OSError("Connection reset")

    with pytest.raises(OSError):
        session.download(["/big.bin"], str(local_root), progress=progress)
    assert (local_root / "big.bin").read_bytes() == b"mine"
    assert _parts(local_root) == []


def test_cancelled_download_leaves_no_partial_file(session, remote_root, tmp_path):
    (remote_root / "big.bin").write_bytes(os.urandom(2_000_000))
    cancel = threading.Event()
    dest = tmp_path / "dl"
    dest.mkdir()

    def progress(done, total, name):
        if done > 100_000:
            cancel.set()

    with pytest.raises(TransferCancelled) as info:
        session.download(["/big.bin"], str(dest), progress=progress, cancel_event=cancel)
    assert os.listdir(dest) == []
    assert info.value.result.copied == 0


def test_download_keeps_local_permissions(session, remote_root, local_root):
    (remote_root / "f.txt").write_text("new")
    (local_root / "f.txt").write_text("old")
    os.chmod(local_root / "f.txt", 0o600)
    session.download(["/f.txt"], str(local_root))
    assert (local_root / "f.txt").read_text() == "new"
    assert os.stat(local_root / "f.txt").st_mode & 0o777 == 0o600


def _batch(local_root, remote_root):
    for name in ("a.txt", "b.txt", "c.txt"):
        (local_root / name).write_text(name)
    (remote_root / "b.txt").mkdir()  # a folder where b.txt should go: that file fails
    return [str(local_root / n) for n in ("a.txt", "b.txt", "c.txt")]


def test_batch_skip_carries_on_and_reports(session, local_root, remote_root):
    from lxscp.core import SKIP

    asked = []
    result = session.upload(_batch(local_root, remote_root), "/",
                            on_error=lambda path, exc: asked.append(path) or SKIP)
    assert asked == [str(local_root / "b.txt")]
    assert result.copied == 2 and result.total == 3
    assert [p for p, _msg in result.skipped] == [str(local_root / "b.txt")]
    assert (remote_root / "a.txt").read_text() == "a.txt" and (remote_root / "c.txt").read_text() == "c.txt"
    assert "2 copied, 1 skipped" in result.summary()
    assert _parts(remote_root) == []


def test_batch_skip_all_and_abort(session, local_root, remote_root):
    from lxscp.core import ABORT, SKIP_ALL, TransferAborted

    paths = _batch(local_root, remote_root)
    (remote_root / "c.txt").mkdir()
    asked = []
    result = session.upload(paths, "/", on_error=lambda path, exc: asked.append(path) or SKIP_ALL)
    assert len(asked) == 1 and result.copied == 1 and len(result.skipped) == 2

    with pytest.raises(TransferAborted) as info:
        session.upload(paths, "/", on_error=lambda path, exc: ABORT)
    assert info.value.result.copied == 1  # a.txt went before b.txt failed


def test_batch_retry(session, local_root, remote_root):
    from lxscp.core import RETRY

    paths = _batch(local_root, remote_root)

    def on_error(path, exc):
        (remote_root / "b.txt").rmdir()  # the user fixed the problem
        return RETRY

    result = session.upload(paths, "/", on_error=on_error)
    assert result.copied == 3 and (remote_root / "b.txt").read_text() == "b.txt"


def test_list_dir_lazy_links(session, remote_root):
    (remote_root / "sub").mkdir()
    (remote_root / "f.txt").write_text("12345")
    os.symlink(remote_root / "sub", remote_root / "dirlink")
    os.symlink(remote_root / "f.txt", remote_root / "filelink")
    entries = {e.name: e for e in session.list_dir("/", resolve_links=False)}
    assert entries["dirlink"].link_pending and entries["filelink"].link_pending
    changed = session.resolve_links(list(entries.values()))
    assert {e.name for e in changed} == {"dirlink", "filelink"}
    assert entries["dirlink"].is_dir and not entries["dirlink"].link_pending
    assert entries["filelink"].size == 5
    assert session.stat("/f.txt").size == 5


# -- Phase 4: per-file conflicts and resume -------------------------------------------------


def _answer(*answers):
    """An on_conflict callback that replays answers and records what it was asked."""
    asked = []
    queue = list(answers)

    def on_conflict(conflict):
        asked.append(conflict)
        return queue.pop(0)

    on_conflict.asked = asked
    return on_conflict


def test_conflict_shows_both_sides(session, local_root, remote_root):
    from lxscp.core import SKIP_EXISTING

    (local_root / "f.txt").write_text("new content")
    os.utime(local_root / "f.txt", (1_700_000_000, 1_700_000_000))
    (remote_root / "f.txt").write_text("old")
    os.utime(remote_root / "f.txt", (1_600_000_000, 1_600_000_000))
    ask = _answer((SKIP_EXISTING, False))
    result = session.upload([str(local_root / "f.txt")], "/", on_conflict=ask)
    c = ask.asked[0]
    assert (c.source_size, c.target_size, int(c.source_mtime), int(c.target_mtime)) == (11, 3, 1_700_000_000, 1_600_000_000)
    assert c.target == "/f.txt" and c.can_resume
    assert result.copied == 0 and result.skipped == []
    assert result.left_alone == [(str(local_root / "f.txt"), "already exists (skipped)")]
    assert result.summary() == "0 copied, 1 skipped"
    assert (remote_root / "f.txt").read_text() == "old"


def test_conflict_apply_to_all_and_folder_merge(session, local_root, remote_root):
    from lxscp.core import OVERWRITE

    (local_root / "dir" / "sub").mkdir(parents=True)
    for rel in ("dir/a.txt", "dir/sub/b.txt", "dir/new.txt"):
        (local_root / rel).write_text("local " + rel)
    (remote_root / "dir" / "sub").mkdir(parents=True)
    (remote_root / "dir" / "a.txt").write_text("remote a")
    (remote_root / "dir" / "sub" / "b.txt").write_text("remote b")
    (remote_root / "dir" / "keep.txt").write_text("keep")
    ask = _answer((OVERWRITE, True))
    result = session.upload([str(local_root / "dir")], "/", on_conflict=ask)
    assert len(ask.asked) == 1  # asked once (about a file inside the folder), then applied to all
    assert result.copied == 3
    assert (remote_root / "dir" / "sub" / "b.txt").read_text() == "local dir/sub/b.txt"
    assert (remote_root / "dir" / "keep.txt").read_text() == "keep"  # folders are merged


def test_overwrite_if_newer(session, local_root, remote_root):
    from lxscp.core import OVERWRITE_IF_NEWER

    for name, local_time, remote_time in (("newer.txt", 2_000, 1_000), ("older.txt", 1_000, 2_000)):
        (local_root / name).write_text("local")
        os.utime(local_root / name, (local_time, local_time))
        (remote_root / name).write_text("remote")
        os.utime(remote_root / name, (remote_time, remote_time))
    result = session.upload([str(local_root / "newer.txt"), str(local_root / "older.txt")], "/",
                            on_conflict=_answer((OVERWRITE_IF_NEWER, True)))
    assert (remote_root / "newer.txt").read_text() == "local"
    assert (remote_root / "older.txt").read_text() == "remote"
    assert result.copied == 1 and len(result.left_alone) == 1


def test_rename_keeps_both(session, local_root, remote_root, tmp_path):
    from lxscp.core import RENAME

    (local_root / "report.txt").write_text("v3")
    (remote_root / "report.txt").write_text("v1")
    (remote_root / "report (1).txt").write_text("v2")
    session.upload([str(local_root / "report.txt")], "/", on_conflict=_answer((RENAME, False)))
    assert (remote_root / "report (2).txt").read_text() == "v3"
    assert (remote_root / "report.txt").read_text() == "v1"

    dest = tmp_path / "dl"
    dest.mkdir()
    (dest / "report.txt").write_text("mine")
    session.download(["/report.txt"], str(dest), on_conflict=_answer((RENAME, False)))
    assert (dest / "report (1).txt").read_text() == "v1" and (dest / "report.txt").read_text() == "mine"


def test_resume_upload_appends_only_the_rest(session, local_root, remote_root):
    from lxscp.core import RESUME

    data = os.urandom(1_000_000)
    (local_root / "big.bin").write_bytes(data)
    (remote_root / "big.bin").write_bytes(data[:300_000])
    calls = []
    result = session.upload([str(local_root / "big.bin")], "/", progress=lambda d, t, n: calls.append(d),
                            on_conflict=_answer((RESUME, False)))
    assert result.copied == 1 and (remote_root / "big.bin").read_bytes() == data
    assert min(c for c in calls if c > 0) >= 300_000  # started from the existing size
    assert [p for p in os.listdir(remote_root) if "lxscp" in p] == []


def test_resume_download_appends_only_the_rest(session, remote_root, tmp_path):
    from lxscp.core import RESUME

    data = os.urandom(1_000_000)
    (remote_root / "big.bin").write_bytes(data)
    os.utime(remote_root / "big.bin", (1_600_000_000, 1_600_000_000))
    dest = tmp_path / "dl"
    dest.mkdir()
    (dest / "big.bin").write_bytes(data[:250_000])
    session.download(["/big.bin"], str(dest), on_conflict=_answer((RESUME, False)))
    assert (dest / "big.bin").read_bytes() == data
    assert int(os.path.getmtime(dest / "big.bin")) == 1_600_000_000


def test_resume_all_on_complete_or_bigger_targets(session, local_root, remote_root):
    from lxscp.core import RESUME

    (local_root / "same.txt").write_text("12345")
    (remote_root / "same.txt").write_text("abcde")  # same size: treated as already complete
    (local_root / "small.txt").write_text("12")
    (remote_root / "small.txt").write_text("much longer")  # bigger: can't be a prefix, start over
    ask = _answer((RESUME, True))
    result = session.upload([str(local_root / "same.txt"), str(local_root / "small.txt")], "/", on_conflict=ask)
    assert (remote_root / "same.txt").read_text() == "abcde"
    assert (remote_root / "small.txt").read_text() == "12"
    assert result.copied == 1 and result.left_alone[0][1] == "already complete (skipped)"


def test_conflict_cancel_stops_the_transfer(session, local_root, remote_root):
    from lxscp.core import CANCEL_TRANSFER

    (local_root / "a.txt").write_text("a")
    (local_root / "b.txt").write_text("b")
    (remote_root / "a.txt").write_text("old")
    with pytest.raises(TransferCancelled):
        session.upload([str(local_root / "a.txt"), str(local_root / "b.txt")], "/",
                       on_conflict=_answer((CANCEL_TRANSFER, True)))
    assert not (remote_root / "b.txt").exists()


def test_unique_name():
    from lxscp.core import unique_name

    taken = {"a (1).txt"}
    assert unique_name("a.txt", taken.__contains__) == "a (2).txt"
    assert unique_name(".bashrc", lambda n: False) == ".bashrc (1)"
    assert unique_name("archive", lambda n: False) == "archive (1)"


def test_cancelled_transfer_does_not_ask_about_errors(session, local_root):
    cancel = threading.Event()
    (local_root / "a.txt").write_bytes(os.urandom(200_000))
    asked = []

    def progress(done, total, name):
        if done > 0:  # mid-copy
            cancel.set()
            raise OSError("connection closed")  # what a cancel often looks like

    with pytest.raises(TransferCancelled):
        session.upload([str(local_root / "a.txt")], "/", progress=progress, cancel_event=cancel,
                       on_error=lambda path, exc: asked.append(path) or "retry")
    assert asked == []


def test_file_entries_have_no_instance_dict():
    from lxscp.core import FileEntry

    assert not hasattr(FileEntry("a", "/a", False), "__dict__")
