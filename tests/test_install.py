import json
import plistlib
from pathlib import Path, PurePosixPath

from ccbridge.install import channel_steps, hook_command, merge_hooks, service_plan

FOLDER = PurePosixPath("/home/u/.ccbridge")
EXE = PurePosixPath("/home/u/.local/share/uv/tools/ccbridge/bin/ccbridge-agent")


def test_merge_hooks_keeps_other_hooks_and_replaces_ours():
    settings = {
        "model": "x",
        "hooks": {
            "Stop": [
                {"hooks": [{"type": "command", "command": "say done"}]},
                {"hooks": [{"type": "command", "command": "$HOME/.ccbridge/ccb-hook.sh"}]},
            ]
        },
    }
    out = merge_hooks(json.loads(json.dumps(settings)), "'/v/bin/ccbridge-hook'")
    assert out["model"] == "x"
    stop = [h["command"] for g in out["hooks"]["Stop"] for h in g["hooks"]]
    assert stop == ["say done", "'/v/bin/ccbridge-hook'"]
    assert set(out["hooks"]) == {"SessionStart", "SessionEnd", "Stop", "StopFailure", "Notification"}
    assert out["hooks"]["Notification"][0]["matcher"] == "permission_prompt|elicitation_dialog"
    again = merge_hooks(json.loads(json.dumps(out)), "'/v/bin/ccbridge-hook'")
    assert again == out  # running it twice changes nothing


def test_hook_command_quoting():
    assert hook_command(PurePosixPath("/a b/ccbridge-hook"), windows=False) == "'/a b/ccbridge-hook'"
    assert hook_command(Path("C:/Users/A B/ccbridge-hook.exe"), windows=True) == '"C:/Users/A B/ccbridge-hook.exe"'


def test_launchd_plan():
    plan = service_plan("agent", "darwin", FOLDER, EXE, EXE, "/usr/bin:/bin", 501, False)
    assert plan["file"].name == "dev.ccbridge.agent.plist"
    data = plistlib.loads(plan["content"].encode())
    assert data["ProgramArguments"] == [str(EXE), "--config", str(FOLDER / "agent.toml")]
    assert data["KeepAlive"] is True and data["EnvironmentVariables"]["PATH"] == "/usr/bin:/bin"
    assert plan["run"][-1] == ["launchctl", "bootstrap", "gui/501", str(plan["file"])]


def test_systemd_plan():
    plan = service_plan("hub", "linux", FOLDER, EXE, EXE, "/usr/bin", 1000, False)
    assert plan["file"].name == "ccbridge-hub.service"
    assert f"ExecStart={EXE} --config {FOLDER / 'hub.toml'}" in plan["content"]
    assert "Restart=always" in plan["content"]
    assert plan["run"][-1] == ["systemctl", "--user", "enable", "--now", "ccbridge-hub"]


def test_windows_plan():
    pythonw = Path("C:/Users/A B/uv/ccbridge/Scripts/pythonw.exe")
    plan = service_plan("agent", "win32", Path("C:/Users/A B/.ccbridge"), EXE, pythonw, "", 0, False)
    script = plan["run"][0][-1]
    assert plan["file"] is None
    assert "-AtLogOn" in script and "ccbridge-agent" in script and "pythonw.exe" in script
    assert "-m ccbridge.agent" in script and "--log-file" in script
    assert '"C:/Users/A B/.ccbridge/agent.toml"' in script.replace("\\", "/")
    off = service_plan("agent", "win32", FOLDER, EXE, pythonw, "", 0, True)
    assert "Unregister-ScheduledTask" in off["run"][0][-1]


def test_channel_steps(tmp_path):
    steps = channel_steps("/bin/bun", "/bin/claude", tmp_path)
    assert steps[0][0] == ["/bin/bun", "install", "--frozen-lockfile"]
    assert steps[-1][0] == ["/bin/claude", "mcp", "add", "--scope", "user", "ccb", "--", "/bin/bun", str(tmp_path / "channel.ts")]
