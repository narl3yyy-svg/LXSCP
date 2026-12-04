"""Core (non-GUI) logic for LXSCP: path helpers, local listings and the SFTP session."""

from __future__ import annotations

import base64
import functools
import hashlib
import itertools
import os
import posixpath
import pwd
import shutil
import stat
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlsplit

import paramiko

from lxscp.sshconfig import load_ssh_config, resolve, resolve_jump

# bytes_done, bytes_total, current item
ProgressCallback = Callable[[int, int, str], None]

# Answers to a per-file transfer error (see ErrorCallback).
RETRY, SKIP, SKIP_ALL, ABORT = "retry", "skip", "skip_all", "abort"
# (path of the failed item, error) -> one of RETRY, SKIP, SKIP_ALL, ABORT
ErrorCallback = Callable[[str, BaseException], str]

PART_SUFFIX = ".lxscp-part"

# What to do when a file already exists at the target (see ConflictCallback).
OVERWRITE, SKIP_EXISTING, OVERWRITE_IF_NEWER, RESUME, RENAME, CANCEL_TRANSFER = (
    "overwrite", "skip", "newer", "resume", "rename", "cancel")


@dataclass
class Conflict:
    """A file that already exists where a transfer wants to write."""

    source: str
    target: str
    source_size: int
    source_mtime: Optional[float]
    target_size: int
    target_mtime: Optional[float]

    @property
    def can_resume(self) -> bool:
        """Resuming is offered when the target is smaller than the source (judged by size only)."""
        return self.target_size < self.source_size


# conflict -> (one of OVERWRITE ... CANCEL_TRANSFER, apply to all remaining conflicts)
ConflictCallback = Callable[[Conflict], Tuple[str, bool]]


def config_dir() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "lxscp")


def known_hosts_file() -> str:
    return os.path.join(config_dir(), "known_hosts")


# ---------------------------------------------------------------------------
# Data model and formatting helpers
# ---------------------------------------------------------------------------


@dataclass(slots=True)  # no per-entry __dict__: big folders hold thousands of these
class FileEntry:
    name: str
    path: str
    is_dir: bool
    size: int = 0
    mtime: float = 0.0
    mode: int = 0
    is_link: bool = False
    owner: str = ""
    # True while a symlink's target has not been looked up yet (see RemoteSession.resolve_links).
    link_pending: bool = False

    @property
    def type_name(self) -> str:
        if self.is_link and self.is_dir:
            return "Link to folder"
        if self.is_dir:
            return "File folder"
        if self.is_link:
            return "Link"
        ext = os.path.splitext(self.name)[1]
        return f"{ext[1:].upper()} file" if ext else "File"


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        value /= 1024
        if value < 1024 or unit == "PB":
            return f"{value:.1f} {unit}"
    return f"{size} B"  # unreachable


def format_timestamp(timestamp: Optional[float]) -> str:
    if not timestamp:
        return ""
    try:
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


def format_permissions(mode: int) -> str:
    """Return WinSCP-style rights, e.g. ``rwxr-xr-x``."""
    if not mode:
        return ""
    return stat.filemode(mode)[1:]


def validate_host(host: str) -> str:
    cleaned = (host or "").strip()
    if not cleaned:
        raise ValueError("Host name cannot be empty.")
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("Host name cannot contain spaces.")
    if cleaned.startswith(("/", "\\")):
        raise ValueError("Host name must be a server name or IP address.")
    return cleaned


def validate_port(port) -> int:
    try:
        value = int(port)
    except (TypeError, ValueError):
        raise ValueError("Port must be a number.") from None
    if not 1 <= value <= 65535:
        raise ValueError("Port must be between 1 and 65535.")
    return value


def normalize_remote_path(path: str) -> str:
    path = (path or "").strip()
    if not path:
        return "/"
    if not path.startswith("/"):
        path = "/" + path
    norm = posixpath.normpath(path)
    if norm.startswith("//"):  # POSIX allows a leading '//', we don't
        norm = "/" + norm.lstrip("/")
    return norm


def remote_join(base: str, *names: str) -> str:
    return posixpath.join(base or "/", *names)


def remote_parent(path: str) -> str:
    return posixpath.dirname(normalize_remote_path(path)) or "/"


def is_safe_name(name: str) -> bool:
    """Reject names a (malicious) server could use to escape the target directory."""
    return bool(name) and name not in (".", "..") and "/" not in name and "\0" not in name


def sort_entries(entries: Sequence[FileEntry]) -> List[FileEntry]:
    return sorted(entries, key=lambda e: (not e.is_dir, e.name.casefold(), e.name))


def parse_sftp_url(url: str) -> dict:
    """Parse ``sftp://user@host:port/path`` into login parameters."""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("sftp", "ssh", "scp"):
        raise ValueError(f"Unsupported URL scheme: {parts.scheme or '(none)'}")
    if not parts.hostname:
        raise ValueError("URL does not contain a host name.")
    return {
        "host": parts.hostname,
        "port": parts.port or 22,
        "username": unquote(parts.username or ""),
        "password": unquote(parts.password or ""),
        "remote_dir": unquote(parts.path) if parts.path not in ("", "/") else "",
    }


@functools.lru_cache(maxsize=256)
def _local_owner(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


# ---------------------------------------------------------------------------
# Local file system
# ---------------------------------------------------------------------------


def list_local(path: str) -> List[FileEntry]:
    entries = []
    with os.scandir(path) as it:
        for de in it:
            try:
                lst = de.stat(follow_symlinks=False)
            except OSError:
                continue
            is_link = stat.S_ISLNK(lst.st_mode)
            st = lst
            if is_link:
                try:
                    st = de.stat()
                except OSError:  # broken link
                    st = lst
            is_dir = stat.S_ISDIR(st.st_mode)
            entries.append(
                FileEntry(
                    name=de.name,
                    path=de.path,
                    is_dir=is_dir,
                    size=0 if is_dir else st.st_size,
                    mtime=st.st_mtime,
                    mode=st.st_mode,
                    is_link=is_link,
                    owner=_local_owner(lst.st_uid),
                )
            )
    return sort_entries(entries)


def part_name(name: str) -> str:
    """Name of the temporary file a transfer writes before moving it into place."""
    return f".{name}{PART_SUFFIX}"


def delete_local(paths: Sequence[str]) -> None:
    for path in paths:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)


# ---------------------------------------------------------------------------
# SFTP session
# ---------------------------------------------------------------------------


class TransferCancelled(Exception):
    """Raised when the user cancels a running operation.

    ``result`` holds what was done before the cancel, when known.
    """

    result: Optional["TransferResult"] = None


class TransferAborted(Exception):
    """Raised when the user chose Abort after a file failed. ``result`` holds what was done."""

    def __init__(self, result: "TransferResult", error: BaseException):
        self.result = result
        self.error = error
        super().__init__(str(error) or error.__class__.__name__)


@dataclass
class TransferResult:
    """Outcome of an upload or download batch."""

    copied: int = 0
    skipped: List[Tuple[str, str]] = field(default_factory=list)  # failed and skipped: (path, error message)
    total: int = 0  # files planned
    left_alone: List[Tuple[str, str]] = field(default_factory=list)  # existed; skipped by choice: (path, reason)

    def summary(self) -> str:
        text = f"{self.copied} copied, {len(self.skipped) + len(self.left_alone)} skipped"
        if self.skipped:
            shown = [f"{path}: {message}" for path, message in self.skipped[:10]]
            if len(self.skipped) > 10:
                shown.append(f"... and {len(self.skipped) - 10} more")
            text += ".\n\n" + "\n".join(shown)
        return text


def error_text(error: BaseException) -> str:
    return str(error) or error.__class__.__name__


class UnknownHostKey(Exception):
    """The server presented a host key that is not in any known_hosts file."""

    def __init__(self, hostname: str, key: paramiko.PKey):
        self.hostname = hostname
        self.key = key
        super().__init__(f"Unknown host key for {hostname}: {self.fingerprint}")

    @property
    def key_type(self) -> str:
        return self.key.get_name()

    @property
    def fingerprint(self) -> str:
        digest = hashlib.sha256(self.key.asbytes()).digest()
        return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


class JumpHostError(ConnectionError):
    """Logging in to a ProxyJump host failed (they must accept your key or ssh-agent)."""

    def __init__(self, hop: str, error: BaseException):
        self.hop = hop
        self.error = error
        super().__init__(f"Could not log in to jump host '{hop}': {error_text(error)}\n"
                         f"Jump hosts are logged in to with your SSH keys or ssh-agent.")


class _ReportUnknownHostKey(paramiko.MissingHostKeyPolicy):
    def missing_host_key(self, client, hostname, key):
        raise UnknownHostKey(hostname, key)


def trust_host_key(hostname: str, key: paramiko.PKey, path: Optional[str] = None) -> None:
    """Store a host key the user accepted in LXSCP's own known_hosts file."""
    path = path or known_hosts_file()
    keys = paramiko.HostKeys()
    if os.path.exists(path):
        keys.load(path)
    keys.add(hostname, key.get_name(), key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    keys.save(path)
    os.chmod(path, 0o600)


def _connect_client(client: paramiko.SSHClient, hostname: str, port: int, username: str,
                    password: Optional[str], key_files: Sequence[str], passphrase: Optional[str],
                    timeout: float, sock, look_for_keys: bool) -> None:
    keys = [k for k in (os.path.expanduser(f) for f in key_files) if os.path.exists(k)]
    client.connect(
        hostname=hostname,
        port=port,
        username=username,
        password=password or None,
        key_filename=keys or None,
        passphrase=passphrase or None,
        timeout=timeout,
        banner_timeout=timeout,
        auth_timeout=timeout,
        allow_agent=True,
        look_for_keys=look_for_keys,
        sock=sock,
    )


def _remote_owner(attr: paramiko.SFTPAttributes) -> str:
    longname = getattr(attr, "longname", None)
    if longname:
        parts = longname.split()
        if len(parts) >= 4 and parts[0][:1] in "-dlcbps":
            return sys.intern(parts[2])  # one shared string per owner, not one per file
    uid = getattr(attr, "st_uid", None)
    return "" if uid is None else str(uid)


# (source, destination, size, atime, mtime)
_Job = Tuple[str, str, int, Optional[float], Optional[float]]


def _locked(method):
    """Serialize calls on the session's SFTP channel.

    paramiko's SFTPClient cannot have two threads waiting for replies at the same time,
    and listings now run in background threads.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self.lock:
            return method(self, *args, **kwargs)

    return wrapper


class RemoteSession:
    """A single SSH/SFTP connection. Safe to use from several threads (calls are serialized)."""

    def __init__(self, known_hosts_path: Optional[str] = None, ssh_config_path: Optional[str] = None):
        self.lock = threading.RLock()
        self.known_hosts_path = known_hosts_path or known_hosts_file()
        self.ssh_config_path = ssh_config_path  # None: ~/.ssh/config
        self.client: Optional[paramiko.SSHClient] = None
        self.sftp: Optional[paramiko.SFTPClient] = None
        self._jump_clients: List[paramiko.SSHClient] = []
        self.host = ""  # as the user typed it (may be an ~/.ssh/config alias)
        self.hostname = ""  # the real host name connected to
        self.port = 22
        self.username = ""
        self.jump_hosts: List[str] = []  # ProxyJump hops, "[user@]host[:port]"
        self.home = "/"
        self._owns_client = True  # False for a second channel made by open_channel()

    # -- connection -------------------------------------------------------

    def _new_client(self) -> paramiko.SSHClient:
        """An SSHClient with LXSCP's host key policy: unknown keys are reported, changed keys refused."""
        client = paramiko.SSHClient()
        client.load_system_host_keys()
        if os.path.exists(self.known_hosts_path):
            client.get_host_keys().load(self.known_hosts_path)
        client.set_missing_host_key_policy(_ReportUnknownHostKey())
        return client

    def connect(
        self,
        host: str,
        port: Optional[int] = 22,
        username: str = "",
        password: Optional[str] = None,
        key_filename: Optional[str] = None,
        passphrase: Optional[str] = None,
        timeout: float = 15.0,
    ) -> None:
        """Connect, applying ~/.ssh/config for ``host``.

        Values passed here win over the config; ``port=None`` lets the config choose it.
        ProxyJump hops are connected in turn, each one tunnelling to the next.
        """
        host = validate_host(host)
        if port is not None:
            port = validate_port(port)
        if key_filename and not os.path.exists(os.path.expanduser(key_filename)):
            raise FileNotFoundError(f"Private key file not found: {key_filename}")
        config = load_ssh_config(self.ssh_config_path)
        target = resolve(host, port, (username or "").strip(), key_filename or "", config)
        username = target.user
        if not username:
            raise ValueError("User name is required.")
        port = target.port or 22

        self.disconnect()
        clients: List[paramiko.SSHClient] = []
        try:
            sock = None
            hops = [resolve_jump(hop, config) for hop in target.proxy_jump]
            for index, hop in enumerate(hops):
                client = self._new_client()
                clients.append(client)
                try:
                    _connect_client(client, hop.hostname, hop.port or 22, hop.user, None,
                                    hop.identity_files, passphrase, timeout, sock, look_for_keys=True)
                except (UnknownHostKey, paramiko.BadHostKeyException):
                    raise  # same checks as the final host: the GUI prompts or refuses
                except (paramiko.AuthenticationException, paramiko.SSHException) as exc:
                    raise JumpHostError(hop.alias, exc) from exc
                following = hops[index + 1] if index + 1 < len(hops) else None
                dest = (following.hostname, following.port or 22) if following else (target.hostname, port)
                sock = client.get_transport().open_channel("direct-tcpip", dest, ("127.0.0.1", 0), timeout=timeout)
            client = self._new_client()
            clients.append(client)
            _connect_client(client, target.hostname, port, username, password, target.identity_files,
                            passphrase, timeout, sock, look_for_keys=not (password or key_filename))
            transport = client.get_transport()
            if transport is not None:
                transport.set_keepalive(30)
            sftp = client.open_sftp()
            home = sftp.normalize(".")
        except BaseException:
            for c in reversed(clients):
                c.close()
            raise

        self.client, self.sftp = client, sftp
        self._jump_clients = clients[:-1]
        self.host, self.hostname, self.port, self.username = host, target.hostname, port, username
        self.jump_hosts = [str(hop) for hop in target.proxy_jump]
        self.home = home or "/"

    def open_channel(self) -> "RemoteSession":
        """A second SFTP channel on the same SSH connection, e.g. so transfers don't hold up browsing.

        Closing it (``disconnect``) closes only that channel.
        """
        with self.lock:
            if self.client is None:
                raise RuntimeError("Not connected to a server.")
            other = RemoteSession(self.known_hosts_path, self.ssh_config_path)
            other.client = self.client
            other._owns_client = False
            other.host, other.hostname, other.port, other.username = self.host, self.hostname, self.port, self.username
            other.jump_hosts, other.home = list(self.jump_hosts), self.home
        other.sftp = other.client.open_sftp()
        return other

    def is_connected(self) -> bool:
        if self.sftp is None or self.client is None:
            return False
        transport = self.client.get_transport()
        return transport is not None and transport.is_active()

    def disconnect(self) -> None:
        # Close the final connection first, then the jump hosts it was tunnelled through.
        closers = (self.sftp, self.client, *reversed(self._jump_clients)) if self._owns_client else (self.sftp,)
        for closer in closers:
            if closer is not None:
                try:
                    closer.close()
                except Exception:
                    pass
        self.sftp = None
        self.client = None
        self._jump_clients = []

    def _require(self) -> paramiko.SFTPClient:
        if self.sftp is None:
            raise RuntimeError("Not connected to a server.")
        return self.sftp

    # -- browsing and simple commands -------------------------------------

    @_locked
    def list_dir(self, path: str, resolve_links: bool = True) -> List[FileEntry]:
        """List a folder.

        With ``resolve_links=False`` symlinks are not followed (no extra round trip per
        link); they come back with ``link_pending=True`` and can be completed later with
        :meth:`resolve_links`.
        """
        sftp = self._require()
        path = normalize_remote_path(path)
        entries = []
        for attr in sftp.listdir_attr(path):
            if not is_safe_name(attr.filename):
                continue
            mode = attr.st_mode or 0
            entries.append(
                FileEntry(
                    name=attr.filename,
                    path=remote_join(path, attr.filename),
                    is_dir=stat.S_ISDIR(mode),
                    size=0 if stat.S_ISDIR(mode) else attr.st_size or 0,
                    mtime=attr.st_mtime or 0,
                    mode=mode,
                    is_link=stat.S_ISLNK(mode),
                    owner=_remote_owner(attr),
                    link_pending=stat.S_ISLNK(mode),
                )
            )
        if resolve_links:
            self.resolve_links(entries)
        return sort_entries(entries)

    @_locked
    def resolve_links(self, entries: Sequence[FileEntry],
                      cancel_event: Optional[threading.Event] = None) -> List[FileEntry]:
        """Follow the pending symlinks in ``entries`` (in place). Returns the entries that changed."""
        sftp = self._require()
        changed = []
        for entry in entries:
            if not entry.link_pending:
                continue
            _check_cancel(cancel_event)
            entry.link_pending = False
            try:
                target = sftp.stat(entry.path)
            except OSError:  # broken link
                changed.append(entry)
                continue
            entry.is_dir = stat.S_ISDIR(target.st_mode or 0)
            entry.size = 0 if entry.is_dir else target.st_size or 0
            changed.append(entry)
        return changed

    @_locked
    def stat(self, path: str) -> FileEntry:
        """Look up one path (following symlinks)."""
        path = normalize_remote_path(path)
        attr = self._require().stat(path)
        mode = attr.st_mode or 0
        return FileEntry(
            name=posixpath.basename(path) or "/",
            path=path,
            is_dir=stat.S_ISDIR(mode),
            size=0 if stat.S_ISDIR(mode) else attr.st_size or 0,
            mtime=attr.st_mtime or 0,
            mode=mode,
            owner=_remote_owner(attr),
        )

    @_locked
    def read_bytes(self, path: str, limit: int) -> bytes:
        """Read a remote file into memory (for previews: nothing is written to disk).

        Raises ValueError if the file is bigger than ``limit`` bytes.
        """
        with self._require().open(normalize_remote_path(path), "rb") as fh:
            size = fh.stat().st_size or 0
            if size > limit:
                raise ValueError(f"The file is too big to preview ({format_size(size)}).")
            if size:
                fh.prefetch(size)
            data = fh.read(limit + 1)
        if len(data) > limit:
            raise ValueError("The file is too big to preview.")
        return data

    @_locked
    def exists(self, path: str) -> bool:
        try:
            self._require().stat(path)
            return True
        except FileNotFoundError:
            return False

    @_locked
    def mkdir(self, path: str) -> None:
        self._require().mkdir(path)

    @_locked
    def rename(self, old: str, new: str) -> None:
        self._require().rename(old, new)

    @_locked
    def chmod(self, path: str, mode: int) -> None:
        self._require().chmod(path, mode)

    @_locked
    def delete(self, paths: Sequence[str], cancel_event: Optional[threading.Event] = None) -> None:
        sftp = self._require()
        for path in paths:
            self._delete(sftp, normalize_remote_path(path), cancel_event)

    def _delete(self, sftp, path: str, cancel_event) -> None:
        _check_cancel(cancel_event)
        if path == "/":
            raise ValueError("Refusing to delete the root directory.")
        st = sftp.lstat(path)
        if stat.S_ISDIR(st.st_mode or 0):
            for attr in sftp.listdir_attr(path):
                if is_safe_name(attr.filename):
                    self._delete(sftp, remote_join(path, attr.filename), cancel_event)
            sftp.rmdir(path)
        else:
            sftp.remove(path)

    # -- transfers ----------------------------------------------------------

    @_locked
    def upload(
        self,
        local_paths: Sequence[str],
        remote_dir: str,
        progress: Optional[ProgressCallback] = None,
        cancel_event: Optional[threading.Event] = None,
        preserve_times: bool = True,
        on_error: Optional[ErrorCallback] = None,
        on_conflict: Optional[ConflictCallback] = None,
    ) -> TransferResult:
        """Upload files/folders into ``remote_dir``.

        Every file is written to a temporary ``.<name>.lxscp-part`` sibling first and only
        moved over the target once it is complete, so a failed or cancelled upload never
        leaves a truncated file behind. Without ``on_error`` the first error is raised.
        ``on_conflict`` decides about each file that already exists (folders are merged);
        without it existing files are overwritten.
        """
        sftp = self._require()
        remote_dir = normalize_remote_path(remote_dir)
        dirs: List[str] = []
        jobs: List[_Job] = []
        for local in local_paths:
            local = os.path.abspath(local)
            target = remote_join(remote_dir, os.path.basename(local.rstrip(os.sep)))
            if os.path.isdir(local):
                dirs.append(target)
                for root, dnames, fnames in os.walk(local):
                    # Don't follow symlinked folders inside a tree (avoids loops).
                    dnames[:] = sorted(d for d in dnames if not os.path.islink(os.path.join(root, d)))
                    rel = os.path.relpath(root, local)
                    rbase = target if rel == "." else remote_join(target, *rel.split(os.sep))
                    if rel != ".":
                        dirs.append(rbase)
                    for fname in sorted(fnames):
                        fpath = os.path.join(root, fname)
                        try:
                            st = os.stat(fpath)
                        except OSError:  # broken symlink
                            continue
                        if stat.S_ISREG(st.st_mode):
                            jobs.append((fpath, remote_join(rbase, fname), st.st_size, st.st_atime, st.st_mtime))
            else:
                st = os.stat(local)
                jobs.append((local, target, st.st_size, st.st_atime, st.st_mtime))

        def make_dir(path):
            self._ensure_remote_dir(sftp, path)

        listings: dict = {}  # remote folder -> {name: attributes}, one listing per folder

        def existing(dst):
            folder, name = remote_parent(dst), posixpath.basename(dst)
            if folder not in listings:
                try:
                    listings[folder] = {a.filename: a for a in sftp.listdir_attr(folder)}
                except FileNotFoundError:
                    listings[folder] = {}
            if name not in listings[folder]:
                return None
            # Only names the listing shows cost a round trip; look again in case it changed (Retry).
            try:
                attr = sftp.stat(dst)
            except FileNotFoundError:
                del listings[folder][name]
                return None
            return stat.S_ISDIR(attr.st_mode or 0), attr.st_size or 0, attr.st_mtime

        def taken(dst):
            return posixpath.basename(dst) in listings.get(remote_parent(dst), {})

        def claim(dst):
            listings.setdefault(remote_parent(dst), {})[posixpath.basename(dst)] = paramiko.SFTPAttributes()

        def put(src, dst, callback, atime, mtime, offset):
            times = (atime, mtime) if preserve_times else None
            if offset:
                _resume_put(sftp, src, dst, offset, callback, times)
            else:
                self._atomic_put(sftp, src, dst, callback, times)

        resolver = _ConflictResolver(on_conflict, existing, taken, claim, remote_join, posixpath)
        return _run_jobs(dirs, make_dir, jobs, put, progress, cancel_event, on_error, resolver)

    def _atomic_put(self, sftp, src: str, dst: str, callback, times) -> None:
        tmp = remote_join(remote_parent(dst), part_name(posixpath.basename(dst)))
        try:
            existing = sftp.stat(dst).st_mode or 0
        except FileNotFoundError:
            existing_mode = None
        else:
            if stat.S_ISDIR(existing):
                raise IsADirectoryError(f"{dst} is a folder.")
            existing_mode = stat.S_IMODE(existing)
        try:
            sftp.put(src, tmp, callback=callback)
            if existing_mode is not None:
                sftp.chmod(tmp, existing_mode)
            if times is not None and times[0] is not None and times[1] is not None:
                sftp.utime(tmp, times)
            self._replace(sftp, tmp, dst)
        except BaseException:
            try:
                sftp.remove(tmp)
            except Exception:  # noqa: BLE001 - best effort, the connection may be gone
                pass
            raise

    @staticmethod
    def _replace(sftp, tmp: str, dst: str) -> None:
        """Move ``tmp`` over ``dst``, atomically when the server supports posix-rename."""
        try:
            sftp.posix_rename(tmp, dst)
            return
        except IOError:
            pass  # not supported by this server: fall back below
        try:
            st = sftp.lstat(dst)
        except FileNotFoundError:
            sftp.rename(tmp, dst)
            return
        if stat.S_ISDIR(st.st_mode or 0):
            raise IsADirectoryError(f"{dst} is a folder.")
        # Keep the old file aside until the new one is in place, so a failure can be undone.
        backup = remote_join(remote_parent(dst), f".{posixpath.basename(dst)}.lxscp-old")
        try:
            sftp.remove(backup)
        except IOError:
            pass
        sftp.rename(dst, backup)
        try:
            sftp.rename(tmp, dst)
        except BaseException:
            sftp.rename(backup, dst)
            raise
        try:
            sftp.remove(backup)
        except IOError:
            pass

    @_locked
    def download(
        self,
        remote_paths: Sequence[str],
        local_dir: str,
        progress: Optional[ProgressCallback] = None,
        cancel_event: Optional[threading.Event] = None,
        preserve_times: bool = True,
        on_error: Optional[ErrorCallback] = None,
        on_conflict: Optional[ConflictCallback] = None,
    ) -> TransferResult:
        """Download files/folders into ``local_dir``.

        Each file is written to a temporary file in the destination folder and moved into
        place with ``os.replace`` once complete. Without ``on_error`` the first error is raised.
        ``on_conflict`` works as for :meth:`upload`.
        """
        sftp = self._require()
        dirs: List[str] = []
        jobs: List[_Job] = []
        for remote in remote_paths:
            remote = normalize_remote_path(remote)
            name = posixpath.basename(remote)
            if not is_safe_name(name):
                raise ValueError(f"Cannot download {remote!r}.")
            target = os.path.join(local_dir, name)
            st = sftp.stat(remote)
            if stat.S_ISDIR(st.st_mode or 0):
                self._plan_remote_dir(sftp, remote, target, dirs, jobs, cancel_event)
            else:
                jobs.append((remote, target, st.st_size or 0, st.st_atime, st.st_mtime))

        def make_dir(path):
            os.makedirs(path, exist_ok=True)

        def existing(dst):
            try:
                st = os.stat(dst)
            except FileNotFoundError:
                return None
            return stat.S_ISDIR(st.st_mode), st.st_size, st.st_mtime

        def get(src, dst, callback, atime, mtime, offset):
            times = (atime, mtime) if preserve_times else None
            if offset:
                _resume_get(sftp, src, dst, offset, callback, times)
            else:
                atomic_get(sftp, src, dst, callback, times)

        resolver = _ConflictResolver(on_conflict, existing, os.path.lexists, lambda dst: None, os.path.join, os.path)
        return _run_jobs(dirs, make_dir, jobs, get, progress, cancel_event, on_error, resolver)

    def _plan_remote_dir(self, sftp, rdir, ldir, dirs, jobs, cancel_event) -> None:
        _check_cancel(cancel_event)
        dirs.append(ldir)
        for attr in sorted(sftp.listdir_attr(rdir), key=lambda a: a.filename):
            if not is_safe_name(attr.filename):
                continue
            rchild = remote_join(rdir, attr.filename)
            lchild = os.path.join(ldir, attr.filename)
            mode = attr.st_mode or 0
            if stat.S_ISDIR(mode):
                self._plan_remote_dir(sftp, rchild, lchild, dirs, jobs, cancel_event)
            elif stat.S_ISREG(mode):
                jobs.append((rchild, lchild, attr.st_size or 0, attr.st_atime, attr.st_mtime))
            elif stat.S_ISLNK(mode):
                # Follow links to files; skip links to folders (avoids loops).
                try:
                    target = sftp.stat(rchild)
                except OSError:
                    continue
                if stat.S_ISREG(target.st_mode or 0):
                    jobs.append((rchild, lchild, target.st_size or 0, target.st_atime, target.st_mtime))

    @staticmethod
    def _ensure_remote_dir(sftp, path: str) -> None:
        try:
            st = sftp.stat(path)
        except FileNotFoundError:
            sftp.mkdir(path)
            return
        if not stat.S_ISDIR(st.st_mode or 0):
            raise NotADirectoryError(f"{path} exists and is not a folder.")


def _check_cancel(cancel_event: Optional[threading.Event]) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise TransferCancelled()


def atomic_get(sftp, src: str, dst: str, callback, times) -> None:
    """Download ``src`` to a temporary file next to ``dst``, then move it into place."""
    tmp = os.path.join(os.path.dirname(dst), part_name(os.path.basename(dst)))
    if os.path.isdir(dst) and not os.path.islink(dst):
        raise IsADirectoryError(f"{dst} is a folder.")
    try:
        mode = stat.S_IMODE(os.stat(dst).st_mode)
    except OSError:
        mode = None
    try:
        # Create the file ourselves so it gets the usual permissions (0666 minus umask).
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o666)
        os.close(fd)
        sftp.get(src, tmp, callback=callback)
        if mode is not None:
            os.chmod(tmp, mode)
        if times is not None and times[0] is not None and times[1] is not None:
            os.utime(tmp, times)
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _resume_put(sftp, src: str, dst: str, offset: int, callback, times) -> None:
    """Append the rest of ``src`` (from ``offset``) to the remote file ``dst``.

    This writes to the target in place: it is already incomplete, so a failure only
    leaves a longer prefix, which can be resumed again.
    """
    size = os.path.getsize(src)
    with open(src, "rb") as local, sftp.open(dst, "r+b") as remote:
        remote.set_pipelined(True)
        local.seek(offset)
        remote.seek(offset)
        done = offset
        while True:
            chunk = local.read(32768)
            if not chunk:
                break
            remote.write(chunk)
            done += len(chunk)
            callback(done, size)
    if sftp.stat(dst).st_size != size:
        raise IOError(f"Size mismatch after resuming {dst}")
    if times is not None and times[0] is not None and times[1] is not None:
        sftp.utime(dst, times)


def _resume_get(sftp, src: str, dst: str, offset: int, callback, times) -> None:
    """Append the rest of the remote ``src`` (from ``offset``) to the local file ``dst``, in place."""
    size = sftp.stat(src).st_size or 0
    with sftp.open(src, "rb") as remote, open(dst, "r+b") as local:
        remote.seek(offset)
        remote.prefetch(size)
        local.seek(offset)
        done = offset
        while True:
            chunk = remote.read(32768)
            if not chunk:
                break
            local.write(chunk)
            done += len(chunk)
            callback(done, size)
        local.truncate()
    if os.path.getsize(dst) != size:
        raise IOError(f"Size mismatch after resuming {dst}")
    if times is not None and times[0] is not None and times[1] is not None:
        os.utime(dst, times)


def unique_name(name: str, taken: Callable[[str], bool]) -> str:
    """``name (1).ext``, ``name (2).ext``, ... : the first one ``taken`` says is free."""
    stem, ext = os.path.splitext(name)
    if stem.startswith(".") and not ext:  # ".bashrc" has no extension
        stem, ext = name, ""
    for n in itertools.count(1):
        candidate = f"{stem} ({n}){ext}"
        if not taken(candidate):
            return candidate
    raise AssertionError("unreachable")


class _ConflictResolver:
    """Decides per file what to do when the target exists, remembering "apply to all" answers."""

    def __init__(self, on_conflict: Optional[ConflictCallback], existing, taken, claim, join, pathmod):
        self.on_conflict = on_conflict
        self.existing = existing  # dst -> (is_dir, size, mtime) or None
        self.taken = taken  # dst -> bool
        self.claim = claim  # remember a name we are about to create
        self.join = join
        self.pathmod = pathmod
        self.remembered: Optional[str] = None

    def plan(self, src: str, dst: str, size: int, mtime: Optional[float]):
        """Returns (dst, resume offset), or (None, reason) to skip the file."""
        found = self.existing(dst)
        if found is None:
            self.claim(dst)
            return dst, 0
        is_dir, target_size, target_mtime = found
        if is_dir:
            raise IsADirectoryError(f"{dst} is a folder.")
        if self.on_conflict is None:
            return dst, 0
        conflict = Conflict(src, dst, size, mtime, target_size, target_mtime)
        action = self.remembered
        if action is None:
            action, apply_all = self.on_conflict(conflict)
            if apply_all and action != CANCEL_TRANSFER:
                self.remembered = action
        return self._apply(action, conflict)

    def _apply(self, action: str, c: Conflict):
        if action == CANCEL_TRANSFER:
            raise TransferCancelled()
        if action == SKIP_EXISTING:
            return None, "already exists (skipped)"
        if action == OVERWRITE_IF_NEWER:
            if c.source_mtime is not None and c.target_mtime is not None and c.source_mtime <= c.target_mtime:
                return None, "the target is not older (skipped)"
            return c.target, 0
        if action == RESUME:
            if c.can_resume:
                return c.target, c.target_size
            if c.target_size == c.source_size:
                return None, "already complete (skipped)"
            return c.target, 0  # the target is bigger: it can't be a prefix, so start over
        if action == RENAME:
            folder = self.pathmod.dirname(c.target)
            name = unique_name(self.pathmod.basename(c.target), lambda n: self.taken(self.join(folder, n)))
            target = self.join(folder, name)
            self.claim(target)
            return target, 0
        return c.target, 0  # OVERWRITE


_COPIED = object()


def _attempt(action: Callable[[], object], path: str, on_error: Optional[ErrorCallback], state: dict):
    """Run ``action``, asking ``on_error`` what to do if it fails.

    Returns what ``action`` returned, or None if the user chose to skip it.
    """
    while True:
        try:
            return action()
        except TransferCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - handed to the caller's error callback
            # Cancelling often breaks the file being copied (e.g. the connection is closed):
            # that is the cancel, not an error to ask the user about.
            _check_cancel(state.get("cancel_event"))
            if on_error is None:
                raise
            answer = SKIP if state.get("skip_all") else on_error(path, exc)
            if answer == RETRY:
                continue
            if answer in (SKIP, SKIP_ALL):
                state["skip_all"] = state.get("skip_all") or answer == SKIP_ALL
                state["result"].skipped.append((path, error_text(exc)))
                return None
            raise TransferAborted(state["result"], exc) from exc


def _run_jobs(dirs: List[str], make_dir, jobs: List[_Job], copy, progress, cancel_event,
              on_error: Optional[ErrorCallback] = None,
              resolver: Optional[_ConflictResolver] = None) -> TransferResult:
    result = TransferResult(total=len(jobs))
    state = {"result": result, "skip_all": False, "cancel_event": cancel_event}
    total = sum(job[2] for job in jobs)
    done = 0
    try:
        skipped_dirs: List[str] = []
        for d in dirs:
            _check_cancel(cancel_event)
            if _attempt(lambda d=d: make_dir(d) or _COPIED, d, on_error, state) is None:
                skipped_dirs.append(d.rstrip("/") + "/")
        for src, dst, size, atime, mtime in jobs:
            _check_cancel(cancel_event)
            base = done
            if any(dst.startswith(d) for d in skipped_dirs):
                result.skipped.append((src, "its folder could not be created"))
                done += size
                continue

            def callback(transferred, _size, base=base, dst=dst):
                _check_cancel(cancel_event)
                if progress is not None:
                    progress(base + transferred, total, dst)

            def one(src=src, dst=dst, size=size, atime=atime, mtime=mtime, callback=callback):
                target, offset = resolver.plan(src, dst, size, mtime) if resolver is not None else (dst, 0)
                if target is None:
                    return offset  # the reason it was skipped
                if offset and progress is not None:
                    progress(base + offset, total, target)
                copy(src, target, callback, atime, mtime, offset)
                return _COPIED

            if progress is not None:
                progress(base, total, dst)
            outcome = _attempt(one, src, on_error, state)
            if outcome is _COPIED:
                result.copied += 1
            elif isinstance(outcome, str):
                result.left_alone.append((src, outcome))
            done += size
            if progress is not None:
                progress(done, total, dst)
    except TransferCancelled as exc:
        exc.result = result
        raise
    return result
