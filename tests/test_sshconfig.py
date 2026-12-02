import getpass
import os

import paramiko
import pytest

from lxscp.core import JumpHostError, RemoteSession, UnknownHostKey, trust_host_key
from lxscp.sites import Site, SiteStore
from lxscp.sshconfig import (
    JumpHost,
    config_from_text,
    importable_hosts,
    load_ssh_config,
    lookup,
    parse_proxy_jump,
    resolve,
)
from sftp_server import PASSWORD, USERNAME, SFTPTestServer

CONFIG = """
Host web
    HostName web.example.com
    User deploy
    Port 2222
    IdentityFile ~/.ssh/web_key   # trailing comment

Host *.internal
    User ops

Host db db-alias
    HostName 10.0.0.5
    ProxyJump bastion,admin@jump2:2200

Host *
    User fallback
    Port 2201
"""


def test_lookup_applies_alias_settings():
    cfg = config_from_text(CONFIG)
    web = lookup("web", cfg)
    assert (web.hostname, web.user, web.port) == ("web.example.com", "deploy", 2222)
    assert web.identity_files == [os.path.expanduser("~/.ssh/web_key")]
    assert web.proxy_jump == []
    assert lookup("x.internal", cfg).user == "ops"  # first match wins, like OpenSSH
    plain = lookup("other.example.org", cfg)
    assert (plain.hostname, plain.user, plain.port) == ("other.example.org", "fallback", 2201)


def test_typed_values_override_config():
    cfg = config_from_text(CONFIG)
    merged = resolve("web", port=2022, username="me", key_file="~/k", config=cfg)
    assert (merged.hostname, merged.port, merged.user) == ("web.example.com", 2022, "me")
    assert merged.identity_files == [os.path.expanduser("~/k")]
    untouched = resolve("web", config=cfg)
    assert (untouched.port, untouched.user) == (2222, "deploy")


def test_parse_proxy_jump():
    assert parse_proxy_jump("none") == []
    assert parse_proxy_jump("bastion, admin@jump2:2200,[::1]:23") == [
        JumpHost("bastion"), JumpHost("jump2", 2200, "admin"), JumpHost("::1", 23)]
    assert str(JumpHost("jump2", 2200, "admin")) == "admin@jump2:2200"
    db = lookup("db-alias", config_from_text(CONFIG))
    assert db.hostname == "10.0.0.5" and [h.host for h in db.proxy_jump] == ["bastion", "jump2"]


def test_include_is_followed(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    ssh = tmp_path / ".ssh"
    (ssh / "conf.d").mkdir(parents=True)
    (ssh / "conf.d" / "a.conf").write_text("Host inc\n    HostName included.example.com\n")
    (ssh / "config").write_text("Include conf.d/*.conf\nHost top\n    User t\n")
    cfg = load_ssh_config(str(ssh / "config"))
    assert lookup("inc", cfg).hostname == "included.example.com"
    assert lookup("top", cfg).user == "t"


def test_missing_or_broken_config_is_empty(tmp_path):
    assert lookup("h", load_ssh_config(str(tmp_path / "nope"))).hostname == "h"


def test_import_skips_wildcards_and_existing(tmp_path, monkeypatch):
    config_file = tmp_path / "ssh_config"
    config_file.write_text(CONFIG)
    monkeypatch.setattr("lxscp.sshconfig.ssh_config_path", lambda: str(config_file))
    assert [h.alias for h in importable_hosts()] == ["db", "db-alias", "web"]
    store = SiteStore(str(tmp_path / "sites.json"))
    store.upsert(Site("web", "something-else"))
    added, skipped = store.import_ssh_config()
    assert added == ["db", "db-alias"] and skipped == ["web"]
    sites = {s.name: s for s in store.load()}
    assert sites["web"].host == "something-else"  # untouched
    assert (sites["db"].host, sites["db"].port, sites["db"].username) == ("db", 2201, "fallback")  # from "Host *"
    assert store.import_ssh_config() == ([], ["db", "db-alias", "web"])
    assert oct(os.stat(store.path).st_mode & 0o777) == oct(0o600)


def test_login_dialog_import_button(qapp, tmp_path, monkeypatch):
    from lxscp.dialogs import LoginDialog

    config_file = tmp_path / "ssh_config"
    config_file.write_text(CONFIG)
    monkeypatch.setattr("lxscp.sshconfig.ssh_config_path", lambda: str(config_file))
    d = LoginDialog(SiteStore(str(tmp_path / "s.json")))
    messages = []
    d.inform = lambda title, text: messages.append(text)
    d.import_button.click()
    assert d.site_list.count() == 4  # New Site + db, db-alias, web
    assert "Imported 3" in messages[0]
    d.import_button.click()
    assert "Skipped 3" in messages[1]


def test_url_alias_fills_user_and_port(tmp_path, monkeypatch):
    from lxscp.app import login_params_from_url

    config_file = tmp_path / "ssh_config"
    config_file.write_text(CONFIG)
    monkeypatch.setattr("lxscp.sshconfig.ssh_config_path", lambda: str(config_file))
    params = login_params_from_url("sftp://web/var/www")
    assert (params["host"], params["username"], params["port"], params["remote_dir"]) == (
        "web", "deploy", 2222, "/var/www")
    assert login_params_from_url("sftp://bob@web:2022")["username"] == "bob"
    assert login_params_from_url("sftp://bob@web:2022")["port"] == 2022


# -- connecting through ~/.ssh/config and ProxyJump ---------------------------------------


def _connect_trusting(session, *args, **kwargs):
    """Connect, accepting each unknown host key once (like a user pressing Yes). Returns the hosts asked about."""
    asked = []
    for _ in range(5):
        try:
            session.connect(*args, **kwargs)
            return asked
        except UnknownHostKey as exc:
            asked.append(exc.hostname)
            trust_host_key(exc.hostname, exc.key, session.known_hosts_path)
    raise AssertionError("too many host key prompts")


def test_connect_uses_alias(sftp_server, tmp_path, remote_root):
    config = tmp_path / "ssh_config"
    config.write_text(f"Host myserver\n    HostName 127.0.0.1\n    Port {sftp_server.port}\n    User {USERNAME}\n")
    s = RemoteSession(known_hosts_path=str(tmp_path / "kh"), ssh_config_path=str(config))
    _connect_trusting(s, "myserver", None, "", PASSWORD)
    assert s.is_connected() and (s.host, s.hostname, s.port, s.username) == (
        "myserver", "127.0.0.1", sftp_server.port, USERNAME)
    s.disconnect()


@pytest.fixture
def jump_chain(tmp_path):
    """Two jump hosts that accept a key, in front of the usual password-only test server."""
    key = paramiko.RSAKey.generate(2048)
    key_file = tmp_path / "jump_key"
    key.write_private_key_file(str(key_file))
    servers = []
    for name in ("hop1", "hop2", "final"):
        root = tmp_path / f"root-{name}"
        root.mkdir()
        servers.append(SFTPTestServer(str(root), allowed_key=None if name == "final" else key))
    hop1, hop2, final = servers
    config = tmp_path / "ssh_config"
    config.write_text(
        f"Host target\n    HostName 127.0.0.1\n    Port {final.port}\n    User {USERNAME}\n"
        f"    ProxyJump hop1,{USERNAME}@127.0.0.1:{hop2.port}\n"
        f"Host hop1\n    HostName 127.0.0.1\n    Port {hop1.port}\n    User {USERNAME}\n"
        f"Host *\n    IdentityFile {key_file}\n"
    )
    yield servers, config
    for server in servers:
        server.stop()


def test_proxy_jump_through_two_hosts(jump_chain, tmp_path):
    (hop1, hop2, final), config = jump_chain
    (tmp_path / "root-final" / "hello.txt").write_text("through two hops")
    s = RemoteSession(known_hosts_path=str(tmp_path / "kh"), ssh_config_path=str(config))
    asked = _connect_trusting(s, "target", None, "", PASSWORD)
    # Every hop went through the host key check, in order.
    assert asked == [f"[127.0.0.1]:{hop1.port}", f"[127.0.0.1]:{hop2.port}", f"[127.0.0.1]:{final.port}"]
    # (Each retry after a host key prompt opens the tunnel again.)
    assert set(hop1.forwarded) == {("127.0.0.1", hop2.port)} and set(hop2.forwarded) == {("127.0.0.1", final.port)}
    assert [e.name for e in s.list_dir("/")] == ["hello.txt"]
    assert s.jump_hosts == ["hop1", f"{USERNAME}@127.0.0.1:{hop2.port}"]
    jumps = list(s._jump_clients)
    assert len(jumps) == 2
    s.disconnect()
    assert not s.is_connected()
    assert all(c.get_transport() is None or not c.get_transport().is_active() for c in jumps)


def test_proxy_jump_changed_host_key_is_refused(jump_chain, tmp_path):
    (hop1, _hop2, _final), config = jump_chain
    known_hosts = str(tmp_path / "kh")
    trust_host_key(f"[127.0.0.1]:{hop1.port}", paramiko.RSAKey.generate(2048), known_hosts)
    s = RemoteSession(known_hosts_path=known_hosts, ssh_config_path=str(config))
    with pytest.raises(paramiko.BadHostKeyException):
        s.connect("target", None, "", PASSWORD)
    assert not s.is_connected() and s._jump_clients == []


def test_proxy_jump_login_failure_names_the_hop(jump_chain, tmp_path):
    (hop1, hop2, final), config = jump_chain
    # No IdentityFile for the jump hosts this time: they can't be logged in to.
    config.write_text(config.read_text().replace("Host *\n", "Host nothing-matches\n"))
    s = RemoteSession(known_hosts_path=str(tmp_path / "kh"), ssh_config_path=str(config))
    with pytest.raises(JumpHostError) as info:
        for _ in range(3):
            try:
                s.connect("target", None, "", PASSWORD)
            except UnknownHostKey as exc:
                trust_host_key(exc.hostname, exc.key, s.known_hosts_path)
    assert info.value.hop == "hop1" and "jump host 'hop1'" in str(info.value)


def test_import_without_user_uses_local_user(tmp_path):
    store = SiteStore(str(tmp_path / "sites.json"))
    added, _ = store.import_ssh_config(config_from_text("Host plain\n    HostName p.example.com\n"))
    assert added == ["plain"] and store.load()[0].username == getpass.getuser()
