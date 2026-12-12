"""How the hook and the channel find the agent on this machine.

The agent writes ``agent-endpoint.json`` (owner-only) into the state folder when it
starts. On macOS and Linux it listens on a Unix socket in a 0700 folder. On Windows
it listens on 127.0.0.1 with a random token that only this file holds.

Standard library only: the hook imports this on every Claude Code hook call.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
from pathlib import Path
from typing import Any

ENDPOINT_FILE = "agent-endpoint.json"
TOKEN_HEADER = "X-CCB-Token"
CONFIG_DIR_HEADER = "X-CCB-Config-Dir"
SESSION_HEADER = "X-CCB-Session"
MESSAGING_HEADER = "X-CCB-Messaging"
DEFAULT_PROFILE = "default"
PROFILE_PREFIX = ".claude-"


def state_dir() -> Path:
    """~/.ccbridge, or $CCB_HOME if set."""
    return Path(os.environ.get("CCB_HOME") or Path.home() / ".ccbridge").expanduser()


def default_claude_dir() -> Path:
    return Path.home() / ".claude"


def profile_dir(profile: str) -> Path | None:
    """The Claude Code config folder for a profile name, or None for the default one.

    Follows the Claude Spaces layout: profile ``work`` lives in ``~/.claude-work``."""
    return None if profile == DEFAULT_PROFILE else Path.home() / f"{PROFILE_PREFIX}{profile}"


def profile_name(config_dir: str | os.PathLike[str] | None) -> str:
    """A short label for a Claude Code config folder: ``~/.claude-work`` is ``work``."""
    if not config_dir:
        return DEFAULT_PROFILE
    path = Path(config_dir).expanduser()
    if path == default_claude_dir():
        return DEFAULT_PROFILE
    name = path.name
    return name[len(PROFILE_PREFIX) :] if name.startswith(PROFILE_PREFIX) and len(name) > len(PROFILE_PREFIX) else name


def current_config_dir(environ: dict[str, str] | None = None) -> str:
    """CLAUDE_CONFIG_DIR as an absolute path, or "" when Claude Code uses its default folder."""
    raw = (os.environ if environ is None else environ).get("CLAUDE_CONFIG_DIR", "")
    if not raw:
        return ""
    path = Path(os.path.expandvars(raw)).expanduser()
    return "" if path == default_claude_dir() else str(path.absolute())


def default_transport() -> str:
    return "tcp" if os.name == "nt" else "unix"


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def write_endpoint(info: dict[str, Any], folder: Path | None = None) -> Path:
    path = (folder or state_dir()) / ENDPOINT_FILE
    write_private(path, json.dumps(info))
    return path


def read_endpoint(folder: Path | None = None) -> dict[str, Any] | None:
    try:
        info = json.loads(((folder or state_dir()) / ENDPOINT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) and info.get("transport") in ("unix", "tcp") else None


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


def request(
    method: str,
    path: str,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    timeout: float = 2.0,
    folder: Path | None = None,
) -> tuple[int, bytes] | None:
    """Send one request to the local agent. None if the agent isn't running."""
    info = read_endpoint(folder)
    if not info:
        return None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    try:
        if info["transport"] == "unix":
            if not hasattr(socket, "AF_UNIX"):
                return None
            conn: http.client.HTTPConnection = _UnixConnection(str(info["socket"]), timeout)
        else:
            conn = http.client.HTTPConnection(str(info.get("host", "127.0.0.1")), int(info["port"]), timeout=timeout)
            hdrs[TOKEN_HEADER] = str(info.get("token", ""))
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data
    except (OSError, http.client.HTTPException, KeyError, ValueError):
        return None
