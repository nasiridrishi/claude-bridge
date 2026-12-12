"""Several Claude Code profiles (config folders) on one machine, as Claude Spaces sets up."""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from ccbridge.agent import Agent, config_dir_of, resume_env
from ccbridge.config import AgentConfig
from ccbridge.install import claude_env, cmd_hooks, profile_folders, settings_files
from ccbridge.launcher import Options, default_profile_prefix, name_in_use, parse_args, session_env
from ccbridge.local import current_config_dir, profile_dir, profile_name
from ccbridge.store import Store
from test_agent import FakeHub, drain


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path


def test_profile_names(home):
    assert profile_dir("work") == home / ".claude-work"
    assert profile_dir("default") is None
    assert profile_name(None) == profile_name("") == profile_name(home / ".claude") == "default"
    assert profile_name(home / ".claude-work") == "work"
    assert profile_name("/somewhere/else") == "else"
    assert current_config_dir({}) == ""
    assert current_config_dir({"CLAUDE_CONFIG_DIR": str(home / ".claude")}) == ""
    assert current_config_dir({"CLAUDE_CONFIG_DIR": str(home / ".claude-work")}) == str(home / ".claude-work")


def test_open_options(home):
    work = str(home / ".claude-work")
    assert parse_args(["web"]) == Options(name="web")
    assert parse_args(["--profile", "work", "web", "--model", "x"]) == Options(name="web", rest=["--model", "x"], config_dir=work)
    assert parse_args(["--profile=default", "--no-tmux", "web"]) == Options(name="web", no_tmux=True, config_dir="")
    assert parse_args(["--config-dir", work, "web"]).config_dir == work
    assert parse_args(["web", "--profile", "work"]).rest == ["--profile", "work"]  # after the name, it's claude's
    assert parse_args(["--profile", "a/b", "web"]).startswith("bad profile")
    assert parse_args(["--profile", "a", "--config-dir", "/x", "web"]).startswith("use one")
    assert parse_args(["--profile"]).endswith("needs a value")
    assert parse_args(["--bogus", "web"]).startswith("unknown option")
    assert parse_args(["--profile", "work"]) == ""


def test_open_env(home):
    work = str(home / ".claude-work")
    assert session_env("web", {}, work) == {"CCB_SESSION": "web", "CLAUDE_CONFIG_DIR": work}
    assert session_env("web", {"CLAUDE_CONFIG_DIR": "/stale"}) == {"CCB_SESSION": "web"}
    assert default_profile_prefix("") == ["env", "-u", "CLAUDE_CONFIG_DIR"]
    assert default_profile_prefix(work) == []


def test_session_names_are_shared_across_profiles(tmp_path):
    reg = tmp_path / "agent-sessions.json"
    assert name_in_use("web", "", reg) is None  # no registry yet
    reg.write_text(json.dumps({"web": {"open": True, "config_dir": "/h/.claude-work"}, "old": {"open": False, "config_dir": "/h/.claude-work"}}))
    assert name_in_use("web", "", reg) == "work"
    assert name_in_use("web", "/h/.claude-work", reg) is None  # same profile: reattach
    assert name_in_use("old", "", reg) is None


def test_setup_profile_folders(home):
    (home / ".claude-work").mkdir()
    (home / ".claude-play").mkdir()
    (home / ".claude-instances").mkdir()  # Claude Desktop data, not a Claude Code profile
    ns = argparse.Namespace
    assert profile_folders(ns(), environ={}) == [""]
    assert profile_folders(ns(), environ={"CLAUDE_CONFIG_DIR": str(home / ".claude-work")}) == [str(home / ".claude-work")]
    assert profile_folders(ns(profile="work")) == [str(home / ".claude-work")]
    assert profile_folders(ns(profile="default")) == [""]
    assert profile_folders(ns(all_profiles=True)) == ["", str(home / ".claude-play"), str(home / ".claude-work")]
    with pytest.raises(SystemExit):
        profile_folders(ns(profile="../x"))
    assert claude_env("/p", {"PATH": "x"}) == {"PATH": "x", "CLAUDE_CONFIG_DIR": "/p"}
    assert claude_env("", {"CLAUDE_CONFIG_DIR": "/p"}) == {}


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra rights on Windows")
def test_hooks_go_once_into_a_shared_settings_file(home, capsys):
    main = home / ".claude"
    main.mkdir()
    (main / "settings.json").write_text(json.dumps({"model": "x"}))
    shared, own = home / ".claude-work", home / ".claude-solo"
    shared.mkdir()
    own.mkdir()
    (shared / "settings.json").symlink_to(main / "settings.json")  # what Claude Spaces does
    folders = ["", str(shared), str(own)]
    assert [p for _, p in settings_files(folders)] == [main / "settings.json", own / "settings.json"]

    assert cmd_hooks(argparse.Namespace(all_profiles=True, dry_run=False)) == 0
    assert (shared / "settings.json").is_symlink()  # still shared
    for f in (main, own):
        data = json.loads((f / "settings.json").read_text())
        assert "SessionStart" in data["hooks"]
    assert json.loads((main / "settings.json").read_text())["model"] == "x"


@pytest.fixture
def agent(tmp_path):
    hub = FakeHub()
    cfg = AgentConfig(hub_url="http://hub", state_dir=tmp_path, resume_allowlist=[tmp_path.resolve() / "ok"])
    a = Agent(cfg, client=httpx.AsyncClient(transport=hub.transport(), base_url="http://hub"))
    local = httpx.AsyncClient(transport=httpx.ASGITransport(app=a.app()), base_url="http://agent")
    return a, hub, local, tmp_path


async def test_hook_records_the_profile(agent):
    a, hub, local, tmp = agent
    work = str(tmp / ".claude-work")
    h = {"x-ccb-session": "web", "x-ccb-config-dir": quote(work)}
    start = json.dumps({"hook_event_name": "SessionStart", "session_id": "abc", "cwd": str(tmp)})
    assert (await local.post("/hook", headers=h, content=start)).json() == {"ok": True}
    assert (await local.post("/hook", headers={**h, "x-ccb-config-dir": "relative"}, content=start)).status_code == 400
    await drain(a, hub)
    assert a.registry.get("web")["config_dir"] == work
    assert hub.events[0]["data"]["profile"] == "work"
    # The same name reopened on the default profile forgets the old folder.
    await local.post("/hook", headers={"x-ccb-session": "web"}, content=start)
    assert a.registry.get("web")["config_dir"] == ""


def test_config_dir_header():
    absolute = str(Path(os.path.abspath(os.sep)) / "h" / ".claude-é")
    assert config_dir_of(None) == ""
    assert config_dir_of(quote(absolute)) == absolute
    assert config_dir_of("rel/x") is None
    assert config_dir_of("/" + "x" * 1001) is None


def test_resume_env():
    assert resume_env({"CLAUDE_CONFIG_DIR": "/agent"}, "web", "/h/.claude-work")["CLAUDE_CONFIG_DIR"] == "/h/.claude-work"
    env = resume_env({"CLAUDE_CONFIG_DIR": "/agent", "X": "1"}, "web", "")
    assert "CLAUDE_CONFIG_DIR" not in env and env["X"] == "1" and env["CCB_HEADLESS"] == "1"


async def test_resume_uses_the_sessions_profile(agent):
    a, hub, _, tmp = agent
    work_dir = tmp / ".claude-work"
    work_dir.mkdir()
    proj = tmp / "ok" / "proj"
    proj.mkdir(parents=True)
    script = tmp / "fake_claude.py"
    script.write_text(
        "import json,os,sys\nsys.stdin.read()\n"
        "print(json.dumps({'type':'result','result':os.environ.get('CLAUDE_CONFIG_DIR','none'),'is_error':False}))\n"
    )
    if os.name == "nt":
        fake = tmp / "fake-claude.cmd"
        fake.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        fake = tmp / "fake-claude"
        fake.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{script}' \"$@\"\n")
        fake.chmod(0o755)
    a.cfg.claude_bin = str(fake)
    a.registry.update("job", exact={"config_dir": str(work_dir)}, cwd=str(proj), claude_session_id="s1", open=False)
    await a.handle_command({"id": 1, "session": "job", "kind": "resume", "payload": {"text": "go", "claude_session_id": "s1"}})
    await drain(a, hub)
    assert hub.reports[-1] == (1, "done", "")
    assert hub.events[-1]["text"] == str(work_dir)
    assert hub.events[-1]["data"]["profile"] == "work"

    a.registry.update("gone", exact={"config_dir": str(tmp / ".claude-gone")}, cwd=str(proj), claude_session_id="s2", open=False)
    await a.handle_command({"id": 2, "session": "gone", "kind": "resume", "payload": {"text": "go", "claude_session_id": "s2"}})
    assert hub.reports[-1][1] == "failed" and "profile folder is gone" in hub.reports[-1][2]


def test_old_hub_database_gets_the_profile_column(tmp_path):
    db = tmp_path / "hub.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE sessions (machine TEXT NOT NULL, name TEXT NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (machine, name))")
    con.commit()
    con.close()
    s = Store(db)
    s.upsert_session("m", "a", profile="work")
    assert s.session("m", "a")["profile"] == "work"
