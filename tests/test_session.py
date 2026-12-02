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
