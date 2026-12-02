"""Comparing a local and a remote folder, and planning a synchronization (no GUI code)."""

from __future__ import annotations

import os
import posixpath
import threading
from dataclasses import dataclass
from typing import Dict, List, Optional

from lxscp.core import FileEntry, RemoteSession, _check_cancel, list_local, remote_join

# How two sides of one name compare.
ONLY_LOCAL, ONLY_REMOTE = "only_local", "only_remote"
LOCAL_NEWER, REMOTE_NEWER = "local_newer", "remote_newer"
SIZE_DIFFERS, SAME, DIFFERS_INSIDE, TYPE_DIFFERS = "size_differs", "same", "differs_inside", "type_differs"

# Synchronization directions.
TO_REMOTE, TO_LOCAL, BOTH_WAYS = "to_remote", "to_local", "both"

# Planned operations.
UPLOAD, DOWNLOAD, DELETE_REMOTE, DELETE_LOCAL, LEAVE = "upload", "download", "delete_remote", "delete_local", "leave"

# Modification times closer than this count as equal (SFTP sends whole seconds; FAT has 2 s steps).
TIME_TOLERANCE = 2.0

Tree = Dict[str, FileEntry]  # relative path ("a/b.txt") -> entry


@dataclass
class Difference:
    rel: str
    kind: str
    local: Optional[FileEntry] = None
    remote: Optional[FileEntry] = None


@dataclass
class SyncAction:
    op: str
    rel: str
    local_path: str
    remote_path: str
    is_dir: bool = False
    reason: str = ""

    def describe(self) -> str:
        what = self.rel + ("/" if self.is_dir else "")
        verbs = {UPLOAD: "Upload", DOWNLOAD: "Download", DELETE_REMOTE: "Delete on the server",
                 DELETE_LOCAL: "Delete locally", LEAVE: "Leave"}
        text = f"{verbs[self.op]}: {what}"
        return f"{text}  ({self.reason})" if self.reason else text


# ---------------------------------------------------------------------------
# Walking both sides
# ---------------------------------------------------------------------------


def walk_local(root: str, recursive: bool = False, cancel_event: Optional[threading.Event] = None) -> Tree:
    tree: Tree = {}

    def visit(path: str, prefix: str) -> None:
        _check_cancel(cancel_event)
        for entry in list_local(path):
            rel = f"{prefix}{entry.name}"
            tree[rel] = entry
            if recursive and entry.is_dir and not entry.is_link:
                visit(entry.path, rel + "/")

    visit(root, "")
    return tree


def walk_remote(session: RemoteSession, root: str, recursive: bool = False,
                cancel_event: Optional[threading.Event] = None) -> Tree:
    tree: Tree = {}

    def visit(path: str, prefix: str) -> None:
        _check_cancel(cancel_event)
        for entry in session.list_dir(path):
            rel = f"{prefix}{entry.name}"
            tree[rel] = entry
            if recursive and entry.is_dir and not entry.is_link:
                visit(entry.path, rel + "/")

    visit(root, "")
    return tree


# ---------------------------------------------------------------------------
# Comparing
# ---------------------------------------------------------------------------


def _compare_files(local: FileEntry, remote: FileEntry) -> str:
    if local.mtime and remote.mtime and abs(local.mtime - remote.mtime) > TIME_TOLERANCE:
        return LOCAL_NEWER if local.mtime > remote.mtime else REMOTE_NEWER
    return SIZE_DIFFERS if local.size != remote.size else SAME


def compare_trees(local: Tree, remote: Tree) -> List[Difference]:
    """Every name on either side and how it compares. Contents of one-sided folders are not listed."""
    result: List[Difference] = []
    one_sided: List[str] = []
    for rel in sorted(set(local) | set(remote)):
        if any(rel.startswith(d) for d in one_sided):
            continue
        l, r = local.get(rel), remote.get(rel)
        if l is None or r is None:
            kind = ONLY_LOCAL if r is None else ONLY_REMOTE
            if (l or r).is_dir:
                one_sided.append(rel + "/")
        elif l.is_dir != r.is_dir:
            kind = TYPE_DIFFERS
            one_sided.append(rel + "/")
        elif l.is_dir:
            kind = SAME
        else:
            kind = _compare_files(l, r)
        result.append(Difference(rel, kind, l, r))
    # A folder present on both sides "differs inside" if anything below it differs.
    differing = {d.rel for d in result if d.kind != SAME}
    for d in result:
        if d.kind == SAME and d.local is not None and d.local.is_dir:
            prefix = d.rel + "/"
            if any(rel.startswith(prefix) for rel in differing):
                d.kind = DIFFERS_INSIDE
    return result


def top_level_marks(differences: List[Difference]) -> Dict[str, str]:
    """Kinds for the names shown in the panels (the current folder only)."""
    return {d.rel: d.kind for d in differences if "/" not in d.rel and d.kind != SAME}


# ---------------------------------------------------------------------------
# Planning a synchronization
# ---------------------------------------------------------------------------


def plan_sync(differences: List[Difference], local_root: str, remote_root: str, direction: str,
              delete_extra: bool = False) -> List[SyncAction]:
    """What a synchronization in ``direction`` would do. Deletes come last.

    One-way: copy what is missing or newer on the source; files newer on the target are
    left alone; with ``delete_extra`` files only on the target are deleted. Both ways:
    the newer side wins and nothing is deleted.
    """
    copies: List[SyncAction] = []
    deletes: List[SyncAction] = []
    leaves: List[SyncAction] = []

    def action(op, d, reason=""):
        entry = d.local or d.remote
        return SyncAction(op, d.rel, os.path.join(local_root, *d.rel.split("/")),
                          remote_join(remote_root, d.rel), entry.is_dir, reason)

    for d in differences:
        kind = d.kind
        if kind in (SAME, DIFFERS_INSIDE):
            continue
        if kind == TYPE_DIFFERS:
            leaves.append(action(LEAVE, d, "a file on one side and a folder on the other"))
            continue
        if direction == BOTH_WAYS:
            if kind in (ONLY_LOCAL, LOCAL_NEWER):
                copies.append(action(UPLOAD, d, "only here" if kind == ONLY_LOCAL else "newer locally"))
            elif kind in (ONLY_REMOTE, REMOTE_NEWER):
                copies.append(action(DOWNLOAD, d, "only on the server" if kind == ONLY_REMOTE else "newer on the server"))
            else:
                leaves.append(action(LEAVE, d, "same time but different size: decide yourself"))
            continue
        upload = direction == TO_REMOTE
        source_only, target_only = (ONLY_LOCAL, ONLY_REMOTE) if upload else (ONLY_REMOTE, ONLY_LOCAL)
        source_newer, target_newer = (LOCAL_NEWER, REMOTE_NEWER) if upload else (REMOTE_NEWER, LOCAL_NEWER)
        copy_op = UPLOAD if upload else DOWNLOAD
        if kind == source_only:
            copies.append(action(copy_op, d, "missing on the target"))
        elif kind == source_newer:
            copies.append(action(copy_op, d, "newer on the source"))
        elif kind == SIZE_DIFFERS:
            copies.append(action(copy_op, d, "different size"))
        elif kind == target_newer:
            leaves.append(action(LEAVE, d, "newer on the target"))
        elif kind == target_only:
            if delete_extra:
                deletes.append(action(DELETE_REMOTE if upload else DELETE_LOCAL, d, "not on the source"))
            else:
                leaves.append(action(LEAVE, d, "only on the target"))
    return copies + deletes + leaves


def group_by_folder(actions: List[SyncAction], op: str) -> Dict[str, List[str]]:
    """Sources of ``op`` actions grouped by the target folder (one queue job per folder)."""
    groups: Dict[str, List[str]] = {}
    for a in actions:
        if a.op != op:
            continue
        if op == UPLOAD:
            groups.setdefault(posixpath.dirname(a.remote_path) or "/", []).append(a.local_path)
        elif op == DOWNLOAD:
            groups.setdefault(os.path.dirname(a.local_path), []).append(a.remote_path)
        elif op == DELETE_REMOTE:
            groups.setdefault(posixpath.dirname(a.remote_path) or "/", []).append(a.remote_path)
        elif op == DELETE_LOCAL:
            groups.setdefault(os.path.dirname(a.local_path), []).append(a.local_path)
    return groups


# ---------------------------------------------------------------------------
# Keeping a remote folder up to date
# ---------------------------------------------------------------------------


Snapshot = Dict[str, tuple]  # relative path -> (is_dir, size, mtime)


def snapshot_local(root: str) -> Snapshot:
    snap: Snapshot = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
        rel_dir = os.path.relpath(dirpath, root)
        for name in dirnames:
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            snap[rel.replace(os.sep, "/")] = (True, 0, 0.0)
        for name in filenames:
            try:
                st = os.stat(os.path.join(dirpath, name))
            except OSError:
                continue
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            snap[rel.replace(os.sep, "/")] = (False, st.st_size, st.st_mtime)
    return snap


def changed_since(before: Snapshot, after: Snapshot) -> List[str]:
    """New or modified files and new folders (deletions are not propagated)."""
    changed = [rel for rel, info in after.items() if before.get(rel) != info]
    # Inside a new folder, uploading the folder covers its contents.
    new_dirs = [rel + "/" for rel in changed if after[rel][0] and rel not in before]
    return sorted(rel for rel in changed if not any(rel.startswith(d) for d in new_dirs))
