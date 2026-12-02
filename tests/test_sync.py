import os

from lxscp import sync
from lxscp.core import FileEntry


def f(name, size=1, mtime=1000.0):
    return FileEntry(name.rsplit("/", 1)[-1], "/" + name, False, size, mtime)


def d(name):
    return FileEntry(name.rsplit("/", 1)[-1], "/" + name, True)


def kinds(differences):
    return {x.rel: x.kind for x in differences}


def test_compare_trees_kinds():
    local = {"same.txt": f("same.txt"), "new.txt": f("new.txt", mtime=2000), "old.txt": f("old.txt", mtime=1000),
             "size.txt": f("size.txt", 5), "mine.txt": f("mine.txt"), "close.txt": f("close.txt", mtime=1000.9),
             "clash": d("clash")}
    remote = {"same.txt": f("same.txt"), "new.txt": f("new.txt", mtime=1000), "old.txt": f("old.txt", mtime=2000),
              "size.txt": f("size.txt", 7), "theirs.txt": f("theirs.txt"), "close.txt": f("close.txt", mtime=1000),
              "clash": f("clash")}
    assert kinds(sync.compare_trees(local, remote)) == {
        "same.txt": sync.SAME, "new.txt": sync.LOCAL_NEWER, "old.txt": sync.REMOTE_NEWER,
        "size.txt": sync.SIZE_DIFFERS, "mine.txt": sync.ONLY_LOCAL, "theirs.txt": sync.ONLY_REMOTE,
        "close.txt": sync.SAME,  # within the 2 second tolerance
        "clash": sync.TYPE_DIFFERS,
    }


def test_compare_trees_recursive_folders():
    local = {"a": d("a"), "a/x.txt": f("a/x.txt", 2), "b": d("b"), "b/y.txt": f("b/y.txt"),
             "only": d("only"), "only/inner.txt": f("only/inner.txt")}
    remote = {"a": d("a"), "a/x.txt": f("a/x.txt", 3), "b": d("b"), "b/y.txt": f("b/y.txt")}
    result = kinds(sync.compare_trees(local, remote))
    assert result["a"] == sync.DIFFERS_INSIDE and result["a/x.txt"] == sync.SIZE_DIFFERS
    assert result["b"] == sync.SAME
    assert result["only"] == sync.ONLY_LOCAL and "only/inner.txt" not in result  # the folder is copied as a whole
    assert sync.top_level_marks(sync.compare_trees(local, remote)) == {"a": sync.DIFFERS_INSIDE,
                                                                      "only": sync.ONLY_LOCAL}


def _plan(direction, delete=False):
    local = {"new.txt": f("new.txt", mtime=2000), "old.txt": f("old.txt", mtime=1000), "mine.txt": f("mine.txt"),
             "sub": d("sub"), "sub/s.txt": f("sub/s.txt", 4), "size.txt": f("size.txt", 1)}
    remote = {"new.txt": f("new.txt", mtime=1000), "old.txt": f("old.txt", mtime=2000), "theirs.txt": f("theirs.txt"),
              "sub": d("sub"), "sub/s.txt": f("sub/s.txt", 9), "size.txt": f("size.txt", 2)}
    actions = sync.plan_sync(sync.compare_trees(local, remote), "/l", "/r", direction, delete)
    return {(a.op, a.rel) for a in actions}, actions


def test_plan_local_to_remote():
    ops, actions = _plan(sync.TO_REMOTE)
    assert ops == {("upload", "new.txt"), ("upload", "mine.txt"), ("upload", "sub/s.txt"), ("upload", "size.txt"),
                   ("leave", "old.txt"), ("leave", "theirs.txt")}
    upload = next(a for a in actions if a.rel == "sub/s.txt")
    assert (upload.local_path, upload.remote_path) == (os.path.join("/l", "sub", "s.txt"), "/r/sub/s.txt")
    ops, actions = _plan(sync.TO_REMOTE, delete=True)
    assert ("delete_remote", "theirs.txt") in ops
    assert actions.index(next(a for a in actions if a.op == "delete_remote")) > max(
        i for i, a in enumerate(actions) if a.op == "upload")  # deletes come after copies


def test_plan_remote_to_local_and_both_ways():
    ops, _ = _plan(sync.TO_LOCAL, delete=True)
    assert ops >= {("download", "old.txt"), ("download", "theirs.txt"), ("delete_local", "mine.txt"),
                   ("leave", "new.txt")}
    ops, _ = _plan(sync.BOTH_WAYS, delete=True)  # both ways never deletes
    assert ops == {("upload", "new.txt"), ("upload", "mine.txt"), ("download", "old.txt"),
                   ("download", "theirs.txt"), ("leave", "sub/s.txt"), ("leave", "size.txt")}


def test_group_by_folder():
    _, actions = _plan(sync.TO_REMOTE)
    groups = sync.group_by_folder(actions, sync.UPLOAD)
    assert sorted(groups) == ["/r", "/r/sub"] and groups["/r/sub"] == [os.path.join("/l", "sub", "s.txt")]


def test_changed_since(tmp_path):
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "keep.txt").write_text("k")
    before = sync.snapshot_local(str(tmp_path))
    (tmp_path / "a.txt").write_text("changed")
    (tmp_path / "new").mkdir()
    (tmp_path / "new" / "inside.txt").write_text("x")
    (tmp_path / "b.txt").write_text("b")
    (tmp_path / "keep.txt").unlink()  # deletions are not propagated
    assert sync.changed_since(before, sync.snapshot_local(str(tmp_path))) == ["a.txt", "b.txt", "new"]
