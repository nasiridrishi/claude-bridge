"""ccbridge-open: start a Claude Code session that claude-bridge can reach.

    ccbridge-open <name> [--no-tmux] [claude args...]

Sets CCB_SESSION=<name> so the hooks and the `ccb` channel know which session they
belong to, loads the channel, and keeps the machine from idle sleep while it runs.

* macOS and Linux with tmux: runs in a tmux session called ccb-<name>, so it stays open
  when you close the terminal. Running it again attaches.
* Windows, or without tmux: runs in this terminal. Closing the terminal ends it.

A short alias such as `ccb` helps (see the README).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator

from .config import SESSION_NAME_RE

USAGE = "usage: ccbridge-open <name> [--no-tmux] [claude args...]   (name: letters, digits, - and _, up to 40)"


def claude_command(claude: str, name: str, rest: list[str]) -> list[str]:
    return [claude, "--dangerously-load-development-channels", "server:ccb", "-n", name, *rest]


def keep_awake_prefix(platform: str, which=shutil.which) -> list[str]:
    """A command prefix that blocks idle sleep while the session runs (macOS, Linux)."""
    if platform == "darwin" and which("caffeinate"):
        return ["caffeinate", "-i"]
    if platform.startswith("linux") and which("systemd-inhibit"):
        return ["systemd-inhibit", "--what=idle:sleep", "--who=claude-bridge", "--why=Claude Code session", "--mode=block"]
    return []


def session_env(name: str, environ: dict[str, str]) -> dict[str, str]:
    env = {"CCB_SESSION": name}
    for key in ("CCB_PERMISSION_RELAY", "CCB_HOME"):
        if environ.get(key):
            env[key] = environ[key]
    return env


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
    args = list(sys.argv[1:] if argv is None else argv)
    no_tmux = "--no-tmux" in args[:2]
    if no_tmux:
        args.remove("--no-tmux")
    if not args or not SESSION_NAME_RE.match(args[0]):
        print(USAGE, file=sys.stderr)
        return 2
    name, rest = args[0], args[1:]
    claude = shutil.which(os.environ.get("CCB_CLAUDE", "claude"))
    if not claude:
        print("ccbridge-open: claude is not on PATH", file=sys.stderr)
        return 1
    env = session_env(name, dict(os.environ))
    command = claude_command(claude, name, rest)
    tmux = None if (os.name == "nt" or no_tmux) else shutil.which("tmux")

    if tmux:
        exists = subprocess.run([tmux, "has-session", "-t", f"=ccb-{name}"], capture_output=True).returncode == 0
        steps = tmux_plan(tmux, name, keep_awake_prefix(sys.platform) + command, env, os.getcwd(), exists, bool(os.environ.get("TMUX")))
        for step in steps[:-1]:
            if subprocess.run(step).returncode != 0:
                return 1
        os.execv(tmux, steps[-1])  # attach in place of this process

    with windows_keep_awake():
        return subprocess.call(keep_awake_prefix(sys.platform) + command, env={**os.environ, **env})


if __name__ == "__main__":
    sys.exit(main())
