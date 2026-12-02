"""Opening an SSH session in the user's terminal, in a given remote folder (no GUI code)."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import sys
import tempfile
from typing import Callable, List, Mapping, Optional, Sequence
from urllib.parse import quote

# Tried in this order on Linux after $TERMINAL. gnome-terminal wants "--" instead of "-e".
LINUX_TERMINALS = ("x-terminal-emulator", "gnome-terminal", "konsole", "xterm")


def ssh_command(username: str, host: str, port: int, remote_dir: str,
                jump_hosts: Sequence[str] = ()) -> List[str]:
    """``ssh -t [-p port] [-J jumps] user@host 'cd <dir> && exec $SHELL -l'``.

    ``host`` may be an ~/.ssh/config alias: ssh applies the config itself.
    """
    argv = ["ssh", "-t"]
    if port and port != 22:
        argv += ["-p", str(port)]
    if jump_hosts:
        argv += ["-J", ",".join(jump_hosts)]
    target = f"{username}@{host}" if username else host
    argv += [target, f"cd {shlex.quote(remote_dir or '/')} && exec $SHELL -l"]
    return argv


def terminal_argv(command: Sequence[str], env: Optional[Mapping[str, str]] = None,
                  which: Optional[Callable[[str], Optional[str]]] = None,
                  platform: Optional[str] = None) -> List[str]:
    """The command line that opens a terminal window running ``command``.

    Linux: $TERMINAL, then x-terminal-emulator, gnome-terminal, konsole, xterm.
    macOS: Terminal.app through ``open`` with a temporary .command script.
    Raises FileNotFoundError when no terminal can be found.
    """
    env = os.environ if env is None else env
    which = which or shutil.which  # looked up now, so tests can replace it
    platform = platform or current_platform()
    if platform == "darwin":
        return ["open", "-a", "Terminal", _command_script(command)]
    custom = (env.get("TERMINAL") or "").strip()
    if custom:
        parts = shlex.split(custom)
        if parts and which(parts[0]):
            return parts + _run_flag(parts[0]) + list(command)
    for name in LINUX_TERMINALS:
        if which(name):
            return [name] + _run_flag(name) + list(command)
    raise FileNotFoundError("No terminal program found. Set the TERMINAL environment variable to your terminal.")


def current_platform() -> str:
    return sys.platform


def _run_flag(program: str) -> List[str]:
    return ["--"] if os.path.basename(program) == "gnome-terminal" else ["-e"]


def _command_script(command: Sequence[str]) -> str:
    """Write a private, executable .command file that Terminal.app runs (and that deletes itself)."""
    fd, path = tempfile.mkstemp(prefix="lxscp-ssh-", suffix=".command")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\n")
        fh.write('rm -f "$0"\n')
        fh.write("exec " + shlex.join(command) + "\n")
    os.chmod(path, stat.S_IRWXU)
    return path


def sftp_url(username: str, host: str, port: int, path: str) -> str:
    """``sftp://user@host:port/path`` with the user name and path percent-encoded."""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # IPv6 address
    user = quote(username, safe="") + "@" if username else ""
    return f"sftp://{user}{host}:{port}{quote(path or '/', safe='/')}"
