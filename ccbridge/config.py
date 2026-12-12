"""Config loading. Settings live in TOML; secrets live in a 0600 env file."""

from __future__ import annotations

import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .local import default_transport
from .local import state_dir as default_state_dir

SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,39}$")


def expand(p: str | os.PathLike[str]) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(p))))


def load_env_file(path: str | os.PathLike[str] | None) -> dict[str, str]:
    """Read KEY=VALUE lines. Refuses a file that group or others can read."""
    if not path:
        return {}
    p = expand(path)
    if not p.exists():
        return {}
    mode = p.stat().st_mode
    # Windows has no Unix mode bits; there the file relies on the user profile's ACLs.
    if os.name != "nt" and mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise PermissionError(f"{p} must be chmod 600 (it holds secrets)")
    out: dict[str, str] = {}
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip()] = value
    return out


@dataclass
class HubConfig:
    public_url: str
    github_user_id: int
    agents: dict[str, str]  # Tailscale IP -> machine name
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 8787
    agent_listen_host: str = "127.0.0.1"
    agent_listen_port: int = 8790
    db_path: Path = field(default_factory=lambda: default_state_dir() / "hub.db")
    allow_permission_relay: bool = False
    push_provider: str = "none"  # none | ntfy | pushover
    ntfy_url: str = "https://ntfy.sh"
    secrets: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "HubConfig":
        data = tomllib.loads(expand(path).read_text())
        hub = data.get("hub", {})
        push = data.get("push", {})
        secrets = load_env_file(hub.get("env_file") or default_state_dir() / "hub.env")
        return cls(
            public_url=hub["public_url"].rstrip("/"),
            github_user_id=int(hub["github_user_id"]),
            agents={str(k): str(v) for k, v in data.get("agents", {}).items()},
            mcp_host=hub.get("mcp_host", "127.0.0.1"),
            mcp_port=int(hub.get("mcp_port", 8787)),
            agent_listen_host=hub.get("agent_listen_host", "127.0.0.1"),
            agent_listen_port=int(hub.get("agent_listen_port", 8790)),
            db_path=expand(hub["db_path"]) if hub.get("db_path") else default_state_dir() / "hub.db",
            allow_permission_relay=bool(hub.get("allow_permission_relay", False)),
            push_provider=push.get("provider", "none"),
            ntfy_url=push.get("ntfy_url", "https://ntfy.sh").rstrip("/"),
            secrets=secrets,
        )

    def secret(self, key: str) -> str | None:
        return self.secrets.get(key) or os.environ.get(key)


@dataclass
class AgentConfig:
    hub_url: str
    account: str = ""
    state_dir: Path = field(default_factory=default_state_dir)
    # How hooks and the channel reach the agent: "unix" socket (macOS, Linux) or
    # "tcp" on 127.0.0.1 with a random token (Windows). "auto" picks by OS.
    local_transport: str = "auto"
    socket_path: Path | None = None  # unix: defaults to <state_dir>/agent.sock
    local_port: int = 8791  # tcp
    claude_bin: str = "claude"
    resume_allowlist: list[Path] = field(default_factory=list)
    resume_timeout_seconds: int = 1800
    tmux_fallback: bool = False
    allow_permission_relay: bool = False
    # Report every Claude Code session on this machine, including the Claude desktop
    # app's, not only those started with ccbridge-open. Unnamed ones are named by folder.
    track_all_sessions: bool = True
    # Pass instructions to sessions without a bridge channel (desktop app sessions)
    # through Claude Code's session messaging, by a short helper `claude -p` run.
    session_messaging: bool = True
    helper_model: str = "haiku"  # model for that helper run; "" = the profile's default
    helper_timeout_seconds: int = 180

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "AgentConfig":
        data = tomllib.loads(expand(path).read_text()).get("agent", {})
        return cls(
            hub_url=data["hub_url"].rstrip("/"),
            account=data.get("account", ""),
            state_dir=expand(data["state_dir"]) if data.get("state_dir") else default_state_dir(),
            local_transport=data.get("local_transport", "auto"),
            socket_path=expand(data["socket_path"]) if data.get("socket_path") else None,
            local_port=int(data.get("local_port", 8791)),
            claude_bin=data.get("claude_bin", "claude"),
            resume_allowlist=[expand(p).resolve() for p in data.get("resume_allowlist", [])],
            resume_timeout_seconds=int(data.get("resume_timeout_seconds", 1800)),
            tmux_fallback=bool(data.get("tmux_fallback", False)),
            allow_permission_relay=bool(data.get("allow_permission_relay", False)),
            track_all_sessions=bool(data.get("track_all_sessions", True)),
            session_messaging=bool(data.get("session_messaging", True)),
            helper_model=str(data.get("helper_model", "haiku")),
            helper_timeout_seconds=int(data.get("helper_timeout_seconds", 180)),
        )

    @property
    def transport(self) -> str:
        t = self.local_transport if self.local_transport in ("unix", "tcp") else default_transport()
        return t

    @property
    def socket(self) -> Path:
        return Path(self.socket_path) if self.socket_path else self.state_dir / "agent.sock"

    def folder_allowed(self, cwd: str | None) -> bool:
        if not cwd:
            return False
        try:
            target = expand(cwd).resolve()
        except OSError:
            return False
        return any(target == root or root in target.parents for root in self.resume_allowlist)
