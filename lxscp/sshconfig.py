"""Reading ``~/.ssh/config``: host aliases, ProxyJump and site import.

paramiko's SSHConfig does the matching; it has no support for ``Include``, so
included files are inlined here before parsing (globs and ``~`` are expanded,
relative paths are taken from ``~/.ssh`` as OpenSSH does).
"""

from __future__ import annotations

import getpass
import glob
import io
import os
import re
from dataclasses import dataclass, field
from typing import List, Optional

import paramiko

_INCLUDE = re.compile(r"^\s*include\s+(.+)$", re.IGNORECASE)
_MAX_INCLUDE_DEPTH = 16


def ssh_config_path() -> str:
    return os.path.expanduser("~/.ssh/config")


@dataclass
class HostConfig:
    """Connection settings for one host after applying ~/.ssh/config."""

    alias: str
    hostname: str
    port: Optional[int] = None
    user: str = ""
    identity_files: List[str] = field(default_factory=list)
    proxy_jump: List["JumpHost"] = field(default_factory=list)


@dataclass
class JumpHost:
    host: str  # as written in ProxyJump; may itself be an alias
    port: Optional[int] = None
    user: str = ""

    def __str__(self) -> str:
        text = f"{self.user}@{self.host}" if self.user else self.host
        return f"{text}:{self.port}" if self.port else text


def _read_with_includes(path: str, depth: int = 0) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return ""
    out = []
    for line in lines:
        match = _INCLUDE.match(line)
        if not match:
            out.append(line)
            continue
        if depth >= _MAX_INCLUDE_DEPTH:
            continue
        for pattern in match.group(1).split():
            pattern = os.path.expanduser(pattern.strip('"'))
            if not os.path.isabs(pattern):
                pattern = os.path.join(os.path.expanduser("~/.ssh"), pattern)
            for included in sorted(glob.glob(pattern)):
                out.append(_read_with_includes(included, depth + 1))
    return "\n".join(out)


def _strip_inline_comments(text: str) -> str:
    """Drop ``  # comment`` tails, which paramiko would otherwise keep as part of the value."""
    lines = []
    for line in text.splitlines():
        if not line.lstrip().startswith("#"):
            line = re.sub(r"\s+#.*$", "", line)
        lines.append(line)
    return "\n".join(lines)


def load_ssh_config(path: Optional[str] = None) -> paramiko.SSHConfig:
    """Parse the user's SSH config. A missing or unreadable file gives an empty config."""
    text = _strip_inline_comments(_read_with_includes(path or ssh_config_path()))
    try:
        return paramiko.SSHConfig.from_text(text)
    except Exception:  # noqa: BLE001 - a broken config must not stop LXSCP from working
        return paramiko.SSHConfig()


def parse_proxy_jump(value: str) -> List[JumpHost]:
    """Parse ``[user@]host[:port],...``. ``none`` means no jump hosts."""
    hops = []
    value = (value or "").strip()
    if not value or value.lower() == "none":
        return hops
    for part in value.split(","):
        part = part.strip()
        if part.startswith("ssh://"):
            part = part[len("ssh://"):]
        if not part:
            continue
        user, _, hostport = part.rpartition("@")
        host, port = hostport, None
        if hostport.startswith("["):  # [ipv6]:port
            end = hostport.find("]")
            host = hostport[1:end]
            rest = hostport[end + 1:]
            if rest.startswith(":") and rest[1:].isdigit():
                port = int(rest[1:])
        elif hostport.count(":") == 1:
            name, _, port_text = hostport.partition(":")
            if port_text.isdigit():
                host, port = name, int(port_text)
        hops.append(JumpHost(host=host, port=port, user=user))
    return hops


def lookup(host: str, config: Optional[paramiko.SSHConfig] = None) -> HostConfig:
    """Settings for ``host`` (an alias or a real host name) from the SSH config."""
    config = config if config is not None else load_ssh_config()
    try:
        options = config.lookup(host)
    except Exception:  # noqa: BLE001 - e.g. a failed canonicalization
        options = {}
    port = None
    if str(options.get("port", "")).isdigit():
        port = int(options["port"])
    identity = [os.path.expanduser(p) for p in options.get("identityfile", [])]
    return HostConfig(
        alias=host,
        hostname=options.get("hostname") or host,
        port=port,
        user=options.get("user", ""),
        identity_files=identity,
        proxy_jump=parse_proxy_jump(options.get("proxyjump", "")),
    )


def resolve(host: str, port: Optional[int] = None, username: str = "", key_file: str = "",
            config: Optional[paramiko.SSHConfig] = None) -> HostConfig:
    """Merge what the user typed with the SSH config. Typed values win over the config."""
    found = lookup(host, config)
    if port:
        found.port = port
    if username:
        found.user = username
    if key_file:
        found.identity_files = [os.path.expanduser(key_file)]
    return found


def resolve_jump(hop: JumpHost, config: Optional[paramiko.SSHConfig] = None) -> HostConfig:
    """Settings for a jump host: values in ProxyJump win, then its own config, then defaults."""
    found = resolve(hop.host, hop.port, hop.user, config=config)
    found.user = found.user or getpass.getuser()
    found.proxy_jump = []  # only the final host's ProxyJump chain is followed
    return found


def importable_hosts(config: Optional[paramiko.SSHConfig] = None) -> List[HostConfig]:
    """Every concrete ``Host`` entry (no wildcards or negations), with its settings."""
    config = config if config is not None else load_ssh_config()
    names = sorted(n for n in config.get_hostnames() if not any(ch in n for ch in "*?!"))
    return [lookup(name, config) for name in names]


def config_from_text(text: str) -> paramiko.SSHConfig:
    """Helper for tests and callers holding config text in memory."""
    return paramiko.SSHConfig.from_file(io.StringIO(_strip_inline_comments(text)))
