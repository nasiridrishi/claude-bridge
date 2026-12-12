import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import httpx
import pytest

from ccbridge.agent import Agent, _parse_print_json, normalize_hook
from ccbridge.config import AgentConfig, load_env_file


class FakeHub:
    def __init__(self):
        self.events, self.reports = [], []

    def transport(self):
        def handle(request: httpx.Request):
            body = json.loads(request.content or b"{}")
            if request.url.path == "/agent/events":
                self.events.extend(body["events"])
            elif request.url.path.startswith("/agent/commands/"):
                self.reports.append((int(request.url.path.rsplit("/", 1)[1]), body["status"], body.get("detail", "")))
            return httpx.Response(200, json={"ok": True})

        return httpx.MockTransport(handle)


@pytest.fixture
def setup(tmp_path):
    hub = FakeHub()
    cfg = AgentConfig(hub_url="http://hub", state_dir=tmp_path, resume_allowlist=[tmp_path.resolve() / "ok"])
    agent = Agent(cfg, client=httpx.AsyncClient(transport=hub.transport(), base_url="http://hub"))
    local = httpx.AsyncClient(transport=httpx.ASGITransport(app=agent.app()), base_url="http://agent")
    return agent, hub, local, tmp_path


async def drain(agent, hub):
    task = asyncio.create_task(agent.sender())
    await asyncio.sleep(0.05)
    task.cancel()


def test_normalize_hook():
    assert normalize_hook({"hook_event_name": "Stop", "last_assistant_message": "hi", "session_id": "s", "cwd": "/w"}, "web") == {
        "session": "web",
        "kind": "stop",
        "text": "hi",
        "data": {"cwd": "/w", "claude_session_id": "s"},
    }
    assert normalize_hook({"hook_event_name": "Notification", "notification_type": "idle_prompt"}, "web") is None
    assert normalize_hook({"hook_event_name": "Notification", "notification_type": "permission_prompt", "message": "m"}, "web")["kind"] == "needs_you"
    assert normalize_hook({"hook_event_name": "PreToolUse"}, "web") is None


async def test_hooks_reach_the_hub(setup):
    agent, hub, local, tmp = setup
    h = {"x-ccb-session": "web"}
    await local.post("/hook", headers=h, content=json.dumps({"hook_event_name": "SessionStart", "session_id": "abc", "cwd": str(tmp), "source": "startup"}))
    await local.post("/hook", headers={**h, "x-ccb-headless": "1"}, content=json.dumps({"hook_event_name": "Stop", "last_assistant_message": "x"}))
    await local.post("/hook", headers={"x-ccb-session": "../bad"}, content="{}")
    await drain(agent, hub)
    assert [e["kind"] for e in hub.events] == ["session_start"]
    assert agent.registry.get("web") == {
        "cwd": str(tmp),
        "claude_session_id": "abc",
        "open": True,
        "config_dir": "",
        "profile": "default",
        "origin": "bridge",
        "messaging": False,
        "title": "",
    }
    assert hub.events[0]["data"]["profile"] == "default"


async def test_channel_flow(setup):
    agent, hub, local, _ = setup
    await local.post("/channel/hello", json={"session": "web"})
    await agent.handle_command({"id": 7, "session": "web", "kind": "instruction", "payload": {"text": "do it"}})
    item = (await local.get("/channel/next", params={"session": "web", "wait": 1})).json()["item"]
    assert item == {"type": "instruction", "command_id": 7, "text": "do it"}
    await local.post("/channel/status", json={"command_id": 7, "status": "sent"})
    await local.post("/channel/status", json={"command_id": 7, "status": "delivered"})
    assert hub.reports == [(7, "sent", ""), (7, "delivered", "")]
    assert (await local.get("/channel/next", params={"session": "web", "wait": 0.1})).json()["item"] is None


async def test_unpicked_instruction_fails(setup, monkeypatch):
    agent, hub, local, _ = setup
    monkeypatch.setattr("ccbridge.agent.CHANNEL_PICKUP_SECONDS", 0.05)
    await agent.handle_command({"id": 8, "session": "web", "kind": "instruction", "payload": {"text": "x"}})
    await asyncio.sleep(0.2)
    assert hub.reports[-1][:2] == (8, "failed")
    assert agent.queues["web"].empty()


async def test_permission_relay_off_by_default(setup):
    agent, hub, local, _ = setup
    await agent.handle_command({"id": 9, "session": "web", "kind": "permission", "payload": {"request_id": "abcde", "behavior": "allow"}})
    assert hub.reports == [(9, "failed", "permission relay is off on this machine")]


async def test_resume_refusals(setup):
    agent, hub, local, tmp = setup
    agent.registry.update("out", cwd=str(tmp / "elsewhere"), claude_session_id="s1", open=False)
    await agent.handle_command({"id": 1, "session": "out", "kind": "resume", "payload": {"text": "x", "claude_session_id": "s1"}})
    assert "allowlist" in hub.reports[-1][2]
    (tmp / "ok").mkdir()
    agent.registry.update("in", cwd=str(tmp / "ok"), claude_session_id="s2", open=True)
    await agent.handle_command({"id": 2, "session": "in", "kind": "resume", "payload": {"text": "x", "claude_session_id": "s2"}})
    assert "fork" in hub.reports[-1][2]
    agent.registry.update("in", open=False)
    await agent.handle_command({"id": 3, "session": "in", "kind": "resume", "payload": {"text": "x", "claude_session_id": "other"}})
    assert "does not know" in hub.reports[-1][2]


async def test_resume_runs_claude_headless(setup):
    agent, hub, local, tmp = setup
    work = tmp / "ok" / "proj"
    work.mkdir(parents=True)
    script = tmp / "fake_claude.py"
    script.write_text(
        "import json,os,sys\nprompt=sys.stdin.read()\n"
        "assert sys.argv[1:]==['-p','--resume','s9','--output-format','json','--permission-prompts','none'], sys.argv\n"
        "assert os.environ['CCB_HEADLESS']=='1' and os.environ['CCB_SESSION']=='job'\n"
        "print(json.dumps({'type':'result','result':'all green: '+prompt.splitlines()[-1],'is_error':False,'permission_denials':[{}]}))\n"
    )
    if os.name == "nt":
        fake = tmp / "fake-claude.cmd"
        fake.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        fake = tmp / "fake-claude"
        fake.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{script}' \"$@\"\n")
        fake.chmod(0o755)
    agent.cfg.claude_bin = str(fake)
    agent.registry.update("job", cwd=str(work), claude_session_id="s9", open=False)
    await agent.handle_command({"id": 4, "session": "job", "kind": "resume", "payload": {"text": "run tests", "claude_session_id": "s9"}})
    await drain(agent, hub)
    assert hub.reports[-1] == (4, "done", "")
    assert hub.events[-1]["kind"] == "resume_result"
    assert hub.events[-1]["text"].startswith("all green: run tests")
    assert "1 permission request(s) were denied" in hub.events[-1]["text"]


def test_parse_print_json():
    assert _parse_print_json('{"result":"r","is_error":true}') == ("r", False, 0)
    assert _parse_print_json('[{"type":"system"},{"type":"result","result":"z"}]') == ("z", True, 0)
    assert _parse_print_json("not json")[1] is False


@pytest.mark.skipif(os.name == "nt", reason="Windows has no Unix file modes")
def test_env_file_must_be_private(tmp_path):
    p = tmp_path / "hub.env"
    p.write_text("A=1\nB='two'\n# c\n")
    p.chmod(0o644)
    with pytest.raises(PermissionError):
        load_env_file(p)
    p.chmod(0o600)
    assert load_env_file(p) == {"A": "1", "B": "two"}


def test_folder_allowlist(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    cfg = AgentConfig(hub_url="x", resume_allowlist=[(tmp_path / "a").resolve()])
    assert cfg.folder_allowed(str(tmp_path / "a" / "b"))
    assert not cfg.folder_allowed(str(tmp_path))
    assert not cfg.folder_allowed(str(tmp_path / "a" / ".." ))
    assert not cfg.folder_allowed("")
