import os
import shlex
import stat

import pytest

from lxscp.terminal import sftp_url, ssh_command, terminal_argv


def test_ssh_command_quotes_the_path():
    argv = ssh_command("bob", "web", 2222, "/var/www/it's here", ["jump1", "admin@jump2:2200"])
    assert argv[:7] == ["ssh", "-t", "-p", "2222", "-J", "jump1,admin@jump2:2200", "bob@web"]
    remote = argv[7]
    assert remote == "cd '/var/www/it'\"'\"'s here' && exec $SHELL -l"
    assert shlex.split(remote)[:2] == ["cd", "/var/www/it's here"]  # the remote shell sees one argument
    assert ssh_command("bob", "h", 22, "/") == ["ssh", "-t", "bob@h", "cd / && exec $SHELL -l"]


def test_terminal_choice_on_linux():
    cmd = ["ssh", "-t", "h"]
    have = {"konsole", "xterm", "gnome-terminal", "kitty"}
    which = lambda name: f"/usr/bin/{name}" if name in have else None  # noqa: E731
    assert terminal_argv(cmd, {"TERMINAL": "kitty --single-instance"}, which, "linux") == [
        "kitty", "--single-instance", "-e", *cmd]
    assert terminal_argv(cmd, {"TERMINAL": "missing-term"}, which, "linux") == ["gnome-terminal", "--", *cmd]
    have.discard("gnome-terminal")
    assert terminal_argv(cmd, {}, which, "linux") == ["konsole", "-e", *cmd]
    have.add("x-terminal-emulator")
    assert terminal_argv(cmd, {}, which, "linux")[0] == "x-terminal-emulator"
    with pytest.raises(FileNotFoundError):
        terminal_argv(cmd, {}, lambda name: None, "linux")


def test_terminal_on_macos_uses_a_private_command_script():
    argv = terminal_argv(["ssh", "-t", "bob@h", "cd '/a b' && exec $SHELL -l"], {}, lambda n: None, "darwin")
    assert argv[:3] == ["open", "-a", "Terminal"]
    script = argv[3]
    try:
        assert script.endswith(".command")
        assert stat.S_IMODE(os.stat(script).st_mode) == 0o700
        text = open(script).read()
        assert text.startswith("#!/bin/sh\n") and "exec ssh -t bob@h" in text
    finally:
        os.remove(script)


def test_sftp_url():
    assert sftp_url("bob", "example.com", 22, "/var/www/a file.txt") == "sftp://bob@example.com:22/var/www/a%20file.txt"
    assert sftp_url("me@corp", "::1", 2222, "/") == "sftp://me%40corp@[::1]:2222/"
