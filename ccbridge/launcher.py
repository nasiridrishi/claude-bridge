"""ccbridge-open: start a Claude Code session that claude-bridge can reach.

    ccbridge-open [--profile NAME | --config-dir PATH] [--no-tmux] <name> [claude args...]

Sets CCB_SESSION=<name> so the hooks and the `ccb` channel know which session they
belong to, loads the channel, and keeps the machine from idle sleep while it runs.

* --profile NAME runs the session under the Claude Code config folder ~/.claude-NAME
  (the layout Claude Spaces uses), so it signs in with that profile's account.
  --profile default uses ~/.claude. --config-dir PATH takes any folder.
  Without either, it uses CLAUDE_CONFIG_DIR from your shell, or the default folder.
* macOS and Linux with tmux: runs in a tmux session called ccb-<name>, so it stays open
  when you close the terminal. Running it again attaches.
* Windows, or without tmux: runs in this terminal. Closing the terminal ends it.

Session names are per machine, across all profiles.

A short alias such as `ccb` helps (see the README).
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .config import SESSION_NAME_RE
from .local import current_config_dir, profile_dir, profile_name, state_dir

USAGE = (
    "usage: ccbridge-open [--profile NAME | --config-dir PATH] [--no-tmux] <name> [claude args...]\n"
    "       (name and profile: letters, digits, - and _, up to 40)"
)


@dataclass
class Options:
    name: str
    rest: list[str] = field(default_factory=list)
    no_tmux: bool = False
    config_dir: str | None = None  # None: take CLAUDE_CONFIG_DIR from the environment


def parse_args(args: list[str]) -> Options | str:
    """Read the bridge's own options, which come before the session name."""
    no_tmux, config_dir = False, None
    i = 0
    while i < len(args) and args[i].startswith("--"):
        opt, _, value = args[i].partition("=")
        if opt == "--no-tmux" and not value:
            no_tmux = True
            i += 1
            continue
        if opt not in ("--profile", "--config-dir"):
            return f"unknown option {opt}"
        if not value:
            if i + 1 >= len(args):
                return f"{opt} needs a value"
            value = args[i + 1]
            i += 1
        i += 1
        if config_dir is not None:
            return "use one of --profile and --config-dir"
        if opt == "--profile":
            if not SESSION_NAME_RE.match(value):
                return f"bad profile name {value!r}"
            folder = profile_dir(value)
            config_dir = str(folder) if folder else ""
        else:
            config_dir = current_config_dir({"CLAUDE_CONFIG_DIR": value})
    if i >= len(args) or not SESSION_NAME_RE.match(args[i]):
        return ""
    return Options(name=args[i], rest=args[i + 1 :], no_tmux=no_tmux, config_dir=config_dir)


def claude_command(claude: str, name: str, rest: list[str]) -> list[str]:
    return [claude, "--dangerously-load-development-channels", "server:ccb", "-n", name, *rest]


def keep_awake_prefix(platform: str, which=shutil.which) -> list[str]:
    """A command prefix that blocks idle sleep while the session runs (macOS, Linux)."""
    if platform == "darwin" and which("caffeinate"):
        return ["caffeinate", "-i"]
    if platform.startswith("linux") and which("systemd-inhibit"):
        return ["systemd-inhibit", "--what=idle:sleep", "--who=claude-bridge", "--why=Claude Code session", "--mode=block"]
    return []


def session_env(name: str, environ: dict[str, str], config_dir: str = "") -> dict[str, str]:
    env = {"CCB_SESSION": name}
    for key in ("CCB_PERMISSION_RELAY", "CCB_HOME"):
        if environ.get(key):
            env[key] = environ[key]
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    return env


def default_profile_prefix(config_dir: str) -> list[str]:
    """In tmux, clear a CLAUDE_CONFIG_DIR the tmux server may have kept from another shell."""
    return [] if config_dir else ["env", "-u", "CLAUDE_CONFIG_DIR"]


def name_in_use(name: str, config_dir: str, registry: Path) -> str | None:
    """The profile of another open session with this name, if there is one."""
    try:
        rec = json.loads(registry.read_text(encoding="utf-8")).get(name) or {}
    except (OSError, ValueError, AttributeError):
        return None
    if rec.get("open") and str(rec.get("config_dir", "")) != config_dir:
        return profile_name(rec.get("config_dir"))
    return None


def tmux_plan(tmux: str, name: str, command: list[str], env: dict[str, str], cwd: str, exists: bool, inside_tmux: bool) -> list[list[str]]:
    target = f"ccb-{name}"
    steps: list[list[str]] = []
    if not exists:
        envs = [arg for k, v in env.items() for arg in ("-e", f"{k}={v}")]
        steps.append([tmux, "new-session", "-d", "-s", target, "-c", cwd, *envs, *command])
    steps.append([tmux, "switch-client", "-t", f"={target}"] if inside_tmux else [tmux, "attach-session", "-t", f"={target}"])
    return steps


@contextlib.contextmanager
def windows_keep_awake() -> Iterator[None]:
    """Ask Windows not to idle-sleep while the session runs."""
    if os.name != "nt":
        yield
        return
    import ctypes

    es_continuous, es_system_required = 0x80000000, 0x00000001
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.SetThreadExecutionState(es_continuous | es_system_required)
    try:
        yield
    finally:
        kernel32.SetThreadExecutionState(es_continuous)


def main(argv: list[str] | None = None) -> int:
    parsed = parse_args(list(sys.argv[1:] if argv is None else argv))
    if isinstance(parsed, str):
        print(f"ccbridge-open: {parsed}\n{USAGE}" if parsed else USAGE, file=sys.stderr)
        return 2
    config_dir = current_config_dir() if parsed.config_dir is None else parsed.config_dir
    if config_dir and not Path(config_dir).is_dir():
        print(f"ccbridge-open: no Claude Code profile folder at {config_dir}", file=sys.stderr)
        return 1
    other = name_in_use(parsed.name, config_dir, state_dir() / "agent-sessions.json")
    if other is not None:
        print(f"ccbridge-open: a session named {parsed.name} is already open on profile {other}; pick another name", file=sys.stderr)
        return 1
    claude = shutil.which(os.environ.get("CCB_CLAUDE", "claude"))
    if not claude:
        print("ccbridge-open: claude is not on PATH", file=sys.stderr)
        return 1
    env = session_env(parsed.name, dict(os.environ), config_dir)
    command = claude_command(claude, parsed.name, parsed.rest)
    tmux = None if (os.name == "nt" or parsed.no_tmux) else shutil.which("tmux")

    if tmux:
        exists = subprocess.run([tmux, "has-session", "-t", f"=ccb-{parsed.name}"], capture_output=True).returncode == 0
        full = default_profile_prefix(config_dir) + keep_awake_prefix(sys.platform) + command
        steps = tmux_plan(tmux, parsed.name, full, env, os.getcwd(), exists, bool(os.environ.get("TMUX")))
        for step in steps[:-1]:
            if subprocess.run(step).returncode != 0:
                return 1
        os.execv(tmux, steps[-1])  # attach in place of this process

    run_env = {**os.environ, **env}
    if not config_dir:
        run_env.pop("CLAUDE_CONFIG_DIR", None)
    with windows_keep_awake():
        return subprocess.call(keep_awake_prefix(sys.platform) + command, env=run_env)


if __name__ == "__main__":
    sys.exit(main())
