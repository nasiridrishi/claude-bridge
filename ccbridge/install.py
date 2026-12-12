"""ccbridge-setup: wire claude-bridge into this machine. You run it; it changes only
what each subcommand says.

    ccbridge-setup hooks   [PROFILE] [--dry-run]   add the bridge hooks to a profile's settings.json
    ccbridge-setup channel [PROFILE] [--dry-run]   install the channel and register it with Claude Code
    ccbridge-setup service hub|agent [--dry-run] [--uninstall]
                                             run the hub or agent at login:
                                             launchd (macOS), systemd --user (Linux),
                                             Task Scheduler (Windows)

PROFILE picks which Claude Code config folders to change:
    (nothing)            CLAUDE_CONFIG_DIR if set, else ~/.claude
    --profile NAME       ~/.claude-NAME (Claude Spaces layout); "default" is ~/.claude
    --config-dir PATH    any folder
    --all-profiles       ~/.claude and every ~/.claude-* folder
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from .config import SESSION_NAME_RE
from .local import PROFILE_PREFIX, current_config_dir, default_claude_dir, profile_dir, profile_name, state_dir

REPO = Path(__file__).resolve().parent.parent
HOOK_EVENTS = {"SessionStart": 5, "SessionEnd": 2, "Stop": 5, "StopFailure": 5, "Notification": 5}
NOTIFICATION_MATCHER = "permission_prompt|elicitation_dialog"
HOOK_MARKERS = ("ccbridge-hook", "ccb-hook.sh")


# --------------------------------------------------------------------------- hooks
def script_path(name: str) -> Path:
    """A console script installed next to this Python (works for venvs and `uv tool`)."""
    folder = Path(sys.executable).parent
    for candidate in (folder / f"{name}.exe", folder / name):
        if candidate.exists():
            return candidate
    found = shutil.which(name)
    return Path(found) if found else folder / name


def hook_command(path: Path, windows: bool = os.name == "nt") -> str:
    # Claude Code runs hook commands in a shell (Git Bash on Windows), so use forward
    # slashes and quote the path.
    return f'"{path.as_posix()}"' if windows else shlex.quote(str(path))


def merge_hooks(settings: dict[str, Any], command: str) -> dict[str, Any]:
    """Replace any earlier claude-bridge hooks with ours; leave every other hook alone."""
    hooks = settings.setdefault("hooks", {})
    for event in list(hooks):
        groups = []
        for group in hooks[event]:
            kept = [h for h in group.get("hooks", []) if not any(m in str(h.get("command", "")) for m in HOOK_MARKERS)]
            if kept:
                groups.append({**group, "hooks": kept})
            elif not group.get("hooks"):
                groups.append(group)
        hooks[event] = groups
    for event, timeout in HOOK_EVENTS.items():
        group: dict[str, Any] = {"hooks": [{"type": "command", "command": command, "timeout": timeout}]}
        if event == "Notification":
            group = {"matcher": NOTIFICATION_MATCHER, **group}
        hooks.setdefault(event, []).append(group)
    for event in [e for e, g in hooks.items() if not g]:
        del hooks[event]
    return settings


# ------------------------------------------------------------------------ profiles
def profile_folders(args: argparse.Namespace, home: Path | None = None, environ: dict[str, str] | None = None) -> list[str]:
    """The Claude Code config folders a command applies to. "" is the default folder."""
    home = home or Path.home()
    if getattr(args, "all_profiles", False):
        found = sorted(str(p) for p in home.glob(f"{PROFILE_PREFIX}*") if p.is_dir() and not p.name.startswith(f"{PROFILE_PREFIX}instances"))
        return ["", *found]
    if getattr(args, "profile", None):
        if not SESSION_NAME_RE.match(args.profile):
            raise SystemExit(f"ccbridge-setup: bad profile name {args.profile!r}")
        folder = profile_dir(args.profile)
        return [str(folder) if folder else ""]
    if getattr(args, "config_dir", None):
        return [current_config_dir({"CLAUDE_CONFIG_DIR": args.config_dir})]
    return [current_config_dir(environ)]


def claude_env(config_dir: str, environ: dict[str, str] | None = None) -> dict[str, str]:
    """Environment that makes `claude` use this config folder."""
    env = dict(os.environ if environ is None else environ)
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)
    return env


def settings_files(folders: list[str]) -> list[tuple[str, Path]]:
    """(profile, settings.json) per folder, once per real file: Claude Spaces links a
    shared settings.json into each profile, and that file needs the hooks only once."""
    seen: set[str] = set()
    out = []
    for folder in folders:
        path = Path(folder or default_claude_dir()) / "settings.json"
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        out.append((profile_name(folder), path))
    return out


# --------------------------------------------------------------------------- hooks
def cmd_hooks(args: argparse.Namespace) -> int:
    folders = profile_folders(args)
    for folder in folders:
        if folder and not Path(folder).is_dir():
            print(f"ccbridge-setup: no Claude Code profile folder at {folder}", file=sys.stderr)
            return 1
    command = hook_command(script_path("ccbridge-hook"))
    for profile, path in settings_files(folders):
        settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        text = json.dumps(merge_hooks(settings, command), indent=2) + "\n"
        shared = f" (shared from {os.path.realpath(path)})" if path.is_symlink() else ""
        if args.dry_run:
            print(f"# {path}{shared}\n{text}")
            continue
        if path.exists():
            backup = path.with_name(f"settings.json.bak-{int(time.time())}")
            shutil.copy2(path, backup)
            print(f"backup: {backup}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")  # follows a symlink, so a shared file stays shared
        print(f"claude-bridge hooks added to {path} (profile {profile}){shared}")
    return 0


# ------------------------------------------------------------------------- channel
def channel_steps(bun: str, claude: str, channel_dir: Path) -> list[tuple[list[str], Path | None, bool]]:
    """(command, cwd, must_succeed) steps that install and register the channel."""
    script = str(channel_dir / "channel.ts")
    return [
        ([bun, "install", "--frozen-lockfile"], channel_dir, True),
        ([claude, "mcp", "remove", "--scope", "user", "ccb"], None, False),
        ([claude, "mcp", "add", "--scope", "user", "ccb", "--", bun, script], None, True),
    ]


def cmd_channel(args: argparse.Namespace) -> int:
    bun, claude = shutil.which("bun"), shutil.which("claude")
    if not bun or not claude:
        print("ccbridge-setup: bun and claude must both be on PATH", file=sys.stderr)
        return 1
    channel_dir = REPO / "channel"
    if not (channel_dir / "channel.ts").exists():
        print(f"ccbridge-setup: no channel at {channel_dir}; install with `uv tool install --editable <repo>`", file=sys.stderr)
        return 1
    folders = profile_folders(args)
    for folder in folders:
        if folder and not Path(folder).is_dir():
            print(f"ccbridge-setup: no Claude Code profile folder at {folder}", file=sys.stderr)
            return 1
    steps = channel_steps(bun, claude, channel_dir)
    install, register = steps[:1], steps[1:]
    for folder in folders:
        for command, cwd, must in (install if folder == folders[0] else []) + register:
            note = "" if command[0] == bun else f"   # profile {profile_name(folder)}"
            print("$", " ".join(command) + note)
            if args.dry_run:
                continue
            rc = subprocess.run(command, cwd=cwd, env=claude_env(folder), capture_output=not must).returncode
            if must and rc != 0:
                return rc
    return 0


# ------------------------------------------------------------------------- service
def service_args(role: str, folder: Path) -> list[str]:
    return ["--config", str(folder / f"{role}.toml")]


def launchd_plist(role: str, exe: Path, folder: Path, path_env: str) -> str:
    args = "".join(f"\n    <string>{escape(a)}</string>" for a in [str(exe), *service_args(role, folder)])
    log = escape(str(folder / f"{role}.log"))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>dev.ccbridge.{role}</string>
  <key>ProgramArguments</key>
  <array>{args}
  </array>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>{escape(path_env)}</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict>
</plist>
"""


def systemd_unit(role: str, exe: Path, folder: Path, path_env: str) -> str:
    cmd = " ".join(shlex.quote(a) for a in [str(exe), *service_args(role, folder)]).replace("%", "%%")
    path_env = path_env.replace("%", "%%")  # systemd treats % as a specifier
    return f"""[Unit]
Description=claude-bridge {role}
After=network-online.target
Wants=network-online.target

[Service]
ExecStart={cmd}
Environment=PATH={path_env}
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
"""


def _ps(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def windows_task_script(role: str, pythonw: Path, folder: Path) -> str:
    """PowerShell that registers a logon task running the hub or agent with no window."""
    args = " ".join(
        f'"{a}"' if " " in a else a for a in ["-m", f"ccbridge.{role}", *service_args(role, folder), "--log-file", str(folder / f"{role}.log")]
    )
    return "\n".join(
        [
            f"$action = New-ScheduledTaskAction -Execute {_ps(str(pythonw))} -Argument {_ps(args)}",
            "$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME",
            "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
            "-ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)",
            f"Register-ScheduledTask -TaskName 'ccbridge-{role}' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null",
            f"Start-ScheduledTask -TaskName 'ccbridge-{role}'",
            f"Write-Output 'ccbridge-{role} is registered and running. Logs: {folder / f'{role}.log'}'",
        ]
    )


def service_plan(role: str, platform: str, folder: Path, exe: Path, pythonw: Path, path_env: str, uid: int, uninstall: bool) -> dict[str, Any]:
    """What `service` does on this OS: a file to write (or remove) and commands to run."""
    if platform == "darwin":
        target = Path.home() / "Library" / "LaunchAgents" / f"dev.ccbridge.{role}.plist"
        domain = f"gui/{uid}"
        boot_out = ["launchctl", "bootout", f"{domain}/dev.ccbridge.{role}"]
        if uninstall:
            return {"file": target, "content": None, "run": [boot_out]}
        # bootout returns before launchd has finished removing the job, and a bootstrap
        # in that window fails with "5: Input/output error". So wait until the job is
        # gone, and retry the bootstrap a few times.
        return {
            "file": target,
            "content": launchd_plist(role, exe, folder, path_env),
            "run": [boot_out, ["launchctl", "bootstrap", domain, str(target)]],
            "optional": [0],
            "wait_gone": {0: ["launchctl", "print", f"{domain}/dev.ccbridge.{role}"]},
            "retry": [1],
        }
    if platform.startswith("linux"):
        target = Path.home() / ".config" / "systemd" / "user" / f"ccbridge-{role}.service"
        if uninstall:
            return {"file": target, "content": None, "run": [["systemctl", "--user", "disable", "--now", f"ccbridge-{role}"]]}
        return {
            "file": target,
            "content": systemd_unit(role, exe, folder, path_env),
            "run": [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "--now", f"ccbridge-{role}"]],
        }
    if platform == "win32":
        if uninstall:
            script = f"Unregister-ScheduledTask -TaskName 'ccbridge-{role}' -Confirm:$false"
        else:
            script = windows_task_script(role, pythonw, folder)
        return {"file": None, "content": None, "run": [["powershell", "-NoProfile", "-NonInteractive", "-Command", script]]}
    raise SystemExit(f"ccbridge-setup: no service support for {platform}")


SERVICE_RETRIES = 4
GONE_TIMEOUT = 15.0


def wait_until_gone(probe: list[str], timeout: float = GONE_TIMEOUT) -> bool:
    """Wait until `probe` fails (the old job is unloaded). True if it went in time."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if subprocess.run(probe, capture_output=True).returncode != 0:
            return True
        time.sleep(0.25)
    return False


def cmd_service(args: argparse.Namespace) -> int:
    folder = state_dir()
    exe = script_path(f"ccbridge-{args.role}")
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    path_env = os.environ.get("PATH", "")
    uid = os.getuid() if hasattr(os, "getuid") else 0
    plan = service_plan(args.role, sys.platform, folder, exe, pythonw, path_env, uid, args.uninstall)
    if not args.uninstall and not (folder / f"{args.role}.toml").exists():
        print(f"note: {folder / f'{args.role}.toml'} does not exist yet; create it before the service starts", file=sys.stderr)
    target, content = plan["file"], plan["content"]
    if args.dry_run:
        if target:
            print(f"# {'remove' if args.uninstall else 'write'} {target}")
        if content:
            print(content)
        for command in plan["run"]:
            print("$", " ".join(command))
        return 0
    if target and content:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        print(f"wrote {target}")
    optional = set(plan.get("optional", []))
    wait_gone = plan.get("wait_gone", {})
    retry = set(plan.get("retry", []))
    for i, command in enumerate(plan["run"]):
        attempts = SERVICE_RETRIES if i in retry else 1
        for attempt in range(attempts):
            rc = subprocess.run(command, capture_output=i in optional or args.uninstall).returncode
            if rc == 0 or attempt == attempts - 1:
                break
            time.sleep(1 + attempt)
        if i in wait_gone:
            wait_until_gone(wait_gone[i])
        if rc != 0 and i not in optional and not args.uninstall:
            print(f"ccbridge-setup: {' '.join(command[:3])} failed ({rc})", file=sys.stderr)
            return rc
    if target and args.uninstall and target.exists():
        target.unlink()
        print(f"removed {target}")
    return 0


def add_profile_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--dry-run", action="store_true")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--profile", metavar="NAME", help="the profile in ~/.claude-NAME (Claude Spaces layout); 'default' is ~/.claude")
    which.add_argument("--config-dir", metavar="PATH", help="any Claude Code config folder")
    which.add_argument("--all-profiles", action="store_true", help="~/.claude and every ~/.claude-* folder")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ccbridge-setup", description="Wire claude-bridge into this machine.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("hooks", help="add the bridge hooks to a profile's settings.json")
    add_profile_args(p)
    p.set_defaults(func=cmd_hooks)
    p = sub.add_parser("channel", help="install the ccb channel and register it with Claude Code")
    add_profile_args(p)
    p.set_defaults(func=cmd_channel)
    p = sub.add_parser("service", help="run the hub or agent at login")
    p.add_argument("role", choices=["hub", "agent"])
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--uninstall", action="store_true")
    p.set_defaults(func=cmd_service)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
