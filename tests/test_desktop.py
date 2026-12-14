"""Sessions not started with ccbridge-open, such as the Claude desktop app's: named by
folder, and reached through Claude Code's own session messaging."""

import json
import os
import sys
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from ccbridge.agent import Agent, folder_name, helper_args, helper_env, helper_outcome, helper_prompt, scan_transcript
from ccbridge.config import AgentConfig
from ccbridge.hook import headers_for
from test_agent import FakeHub, drain


@pytest.fixture
def agent(tmp_path, monkeypatch):
    # Claude Code's live session list is read from ~/.claude; keep the real one out of tests.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    hub = FakeHub()
    cfg = AgentConfig(hub_url="http://hub", state_dir=tmp_path)
    a = Agent(cfg, client=httpx.AsyncClient(transport=hub.transport(), base_url="http://hub"))
    local = httpx.AsyncClient(transport=httpx.ASGITransport(app=a.app()), base_url="http://agent")
    return a, hub, local, tmp_path


def hook(event, sid, cwd, **extra):
    return json.dumps({"hook_event_name": event, "session_id": sid, "cwd": cwd, **extra})


def test_folder_name():
    assert folder_name("/Users/n/work/api") == "api"
    assert folder_name("C:\\Users\\n\\My Project\\") == "My-Project"
    assert folder_name("/w/.claude/worktrees/fix login!") == "fix-login"
    assert folder_name("/") == folder_name("") == "session"
    assert len(folder_name("/w/" + "x" * 80)) == 36


def test_hook_headers():
    assert headers_for({"CCB_HEADLESS": "1", "CCB_SESSION": "web"}) is None
    assert headers_for({}) == {}
    assert headers_for({"CCB_SESSION": "../x"}) == {}
    h = headers_for({"CCB_SESSION": "web", "CLAUDE_CODE_MESSAGING_SOCKET": "/tmp/s"})
    assert h == {"X-CCB-Session": "web", "X-CCB-Messaging": "1"}


async def test_unnamed_sessions_are_named_by_folder(agent):
    a, hub, local, tmp = agent
    m = {"x-ccb-messaging": "1"}
    await local.post("/hook", headers=m, content=hook("SessionStart", "d1", "/w/api", source="startup", permission_mode="default"))
    await local.post("/hook", headers=m, content=hook("SessionStart", "d2", "/w/api", source="startup"))
    await local.post("/hook", headers=m, content=hook("Stop", "d1", "/w/api", last_assistant_message="done"))
    await local.post("/hook", content=hook("SessionEnd", "unknown", "/w/x"))  # never seen: ignored
    await local.post("/hook", headers={"x-ccb-headless": "1"}, content=hook("Stop", "d3", "/w/web"))
    await drain(a, hub)
    assert [(e["session"], e["kind"]) for e in hub.events] == [("api", "session_start"), ("api-2", "session_start"), ("api", "stop")]
    assert hub.events[0]["data"]["origin"] == "auto" and hub.events[0]["data"]["messaging"] is True
    rec = a.registry.get("api")
    assert rec["origin"] == "auto" and rec["messaging"] and rec["open"] and rec["permission_mode"] == "default"

    # Once the first closes, a new session in the folder takes the plain name again.
    await local.post("/hook", content=hook("SessionEnd", "d1", "/w/api"))
    await local.post("/hook", headers=m, content=hook("SessionStart", "d4", "/w/api", source="startup"))
    assert a.registry.find("d4") == "api"

    # A session first seen mid-turn (started before the bridge) is still picked up.
    await local.post("/hook", headers=m, content=hook("Stop", "d5", "/w/docs", last_assistant_message="x"))
    assert a.registry.get("docs")["open"]


async def test_tracking_all_sessions_can_be_turned_off(agent):
    a, hub, local, _ = agent
    a.cfg.track_all_sessions = False
    assert (await local.post("/hook", content=hook("SessionStart", "d1", "/w/api"))).json() == {"ignored": True}
    r = await local.post("/hook", headers={"x-ccb-session": "web"}, content=hook("SessionStart", "d2", "/w/web"))
    assert r.json() == {"ok": True}


def test_helper_command():
    args = helper_args("claude", "haiku")
    assert args[:2] == ["claude", "-p"]
    assert args[args.index("--tools") + 1] == "ListAgents,SendMessage"
    assert "--strict-mcp-config" in args and "--no-session-persistence" in args
    assert args[args.index("--permission-prompts") + 1] == "none"
    assert args[-2:] == ["--model", "haiku"]
    assert "--model" not in helper_args("claude", "")
    assert "--dangerously-skip-permissions" not in args and "bypassPermissions" not in args

    env = helper_env({"CLAUDE_CONFIG_DIR": "/a", "CCB_SESSION": "x", "CLAUDE_CODE_MESSAGING_TOKEN": "t", "PATH": "/bin"}, "/h/.claude-work")
    assert env == {"CLAUDE_CONFIG_DIR": "/h/.claude-work", "CCB_HEADLESS": "1", "PATH": "/bin"}
    assert "CLAUDE_CONFIG_DIR" not in helper_env({"CLAUDE_CONFIG_DIR": "/a"}, "")

    prompt = helper_prompt("/w/api", "", "run the tests\nand fix them")
    assert "/w/api" in prompt and "run the tests\nand fix them\n----- END MESSAGE -----" in prompt
    assert "[via claude-bridge]" in prompt


def test_helper_outcome():
    assert helper_outcome("Found it.\nSENT") == (True, "")
    assert helper_outcome("**SENT**") == (True, "")
    assert helper_outcome("NOT_SENT: two sessions in that folder") == (False, "two sessions in that folder")
    assert helper_outcome("NOT_SENT") == (False, "the helper did not send it")
    assert helper_outcome("I sent nothing") == (False, "")
    assert helper_outcome("") == (False, "")


def test_helper_outcome_with_commentary_after_sent():
    """The helper often explains what it did on the SENT line; that is still a delivery."""
    assert helper_outcome("SENT: delivered to session a30x1 [a54552] (exact name match, the only one).") == (True, "")
    truist = (
        'SENT: delivered the connection-check message to the "Truist" session [00c529]. '
        "Its inbox confirmed receipt, but I have not seen its reply."
    )
    assert helper_outcome(truist) == (True, "")
    assert helper_outcome("SENT\nThe session will reply when its turn ends.") == (True, "")
    assert helper_outcome("SENTENCE without an answer") == (False, "")


async def test_a_sent_line_with_commentary_counts_as_delivered(agent):
    a, hub, local, tmp = agent
    a.cfg.claude_bin = fake_claude(
        tmp,
        "import json,sys\nsys.stdin.read()\n"
        "print(json.dumps({'result':'SENT: delivered to session api [a54552] (exact name match, the only one).','is_error':False}))\n",
    )
    await local.post("/hook", headers={"x-ccb-messaging": "1"}, content=hook("SessionStart", "d1", "/w/api"))
    await a.handle_command({"id": 21, "session": "api", "kind": "instruction", "payload": {"text": "x"}})
    assert hub.reports[-1][:2] == (21, "sent")


def fake_claude(tmp: Path, body: str) -> str:
    script = tmp / "fake_helper.py"
    script.write_text(body, encoding="utf-8")
    if os.name == "nt":
        fake = tmp / "fake-claude.cmd"
        fake.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        fake = tmp / "fake-claude"
        fake.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{script}' \"$@\"\n")
        fake.chmod(0o755)
    return str(fake)


async def test_instruction_goes_through_session_messaging(agent):
    a, hub, local, tmp = agent
    work = tmp / ".claude-work"
    work.mkdir()
    log = tmp / "helper-log.json"
    a.cfg.claude_bin = fake_claude(
        tmp,
        "import json,os,sys\n"
        "prompt=sys.stdin.read()\n"
        f"json.dump({{'args':sys.argv[1:],'cwd':os.getcwd(),'config':os.environ.get('CLAUDE_CONFIG_DIR'),"
        f"'headless':os.environ.get('CCB_HEADLESS'),'prompt':prompt}}, open({str(log)!r},'w'))\n"
        "print(json.dumps({'type':'result','result':'Found the session.\\nSENT','is_error':False}))\n",
    )
    h = {"x-ccb-messaging": "1", "x-ccb-config-dir": quote(str(work))}
    await local.post("/hook", headers=h, content=hook("SessionStart", "d1", "/w/api", source="startup"))
    await a.handle_command({"id": 5, "session": "api", "kind": "instruction", "payload": {"text": "run the tests"}})
    assert hub.reports[-1][:2] == (5, "sent")
    seen = json.loads(log.read_text())
    assert seen["config"] == str(work) and seen["headless"] == "1"
    assert Path(seen["cwd"]).resolve() == (tmp / "helper").resolve()
    assert "/w/api" in seen["prompt"] and "run the tests" in seen["prompt"]
    assert a.queues["api"].empty()  # not queued for a channel


async def test_failed_delivery_says_why(agent):
    a, hub, local, tmp = agent
    a.cfg.claude_bin = fake_claude(
        tmp, "import json,sys\nsys.stdin.read()\nprint(json.dumps({'result':'NOT_SENT: no session in that folder','is_error':False}))\n"
    )
    m = {"x-ccb-messaging": "1"}
    await local.post("/hook", headers=m, content=hook("SessionStart", "d1", "/w/api", permission_mode="bypassPermissions"))
    await a.handle_command({"id": 6, "session": "api", "kind": "instruction", "payload": {"text": "x"}})
    status, detail = hub.reports[-1][1:]
    assert status == "failed" and "no session in that folder" in detail and "crossSessionInbound" in detail

    await local.post("/hook", content=hook("SessionEnd", "d1", "/w/api"))
    await a.handle_command({"id": 7, "session": "api", "kind": "instruction", "payload": {"text": "x"}})
    assert hub.reports[-1] == (7, "failed", "the session is closed")


async def test_a_bridge_channel_wins_over_session_messaging(agent):
    a, hub, local, _ = agent
    await local.post("/hook", headers={"x-ccb-session": "web", "x-ccb-messaging": "1"}, content=hook("SessionStart", "d9", "/w/web"))
    await local.post("/channel/hello", json={"session": "web"})
    await a.handle_command({"id": 8, "session": "web", "kind": "instruction", "payload": {"text": "go"}})
    item = (await local.get("/channel/next", params={"session": "web", "wait": 1})).json()["item"]
    assert item["command_id"] == 8


async def test_helper_not_signed_in_says_how_to_fix_it(agent):
    a, hub, local, tmp = agent
    work = tmp / ".claude-work"
    work.mkdir()
    a.cfg.claude_bin = fake_claude(
        tmp, "import json,sys\nsys.stdin.read()\nprint(json.dumps({'result':'Not logged in \u00b7 Please run /login','is_error':True}))\n"
    )
    h = {"x-ccb-messaging": "1", "x-ccb-config-dir": quote(str(work))}
    await local.post("/hook", headers=h, content=hook("SessionStart", "d1", "/w/api", permission_mode="bypassPermissions"))
    await a.handle_command({"id": 9, "session": "api", "kind": "instruction", "payload": {"text": "x"}})
    status, detail = hub.reports[-1][1:]
    assert status == "failed" and "profile work" in detail
    assert detail.endswith(f"CLAUDE_CONFIG_DIR={work} claude auth login")
    assert "crossSessionInbound" not in detail


def live(config: Path, pid: int, sid: str, name: str, cwd: str) -> None:
    """A Claude Code live-session record, as Claude Code writes it to <config>/sessions/<pid>.json."""
    (config / "sessions").mkdir(parents=True, exist_ok=True)
    (config / "sessions" / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": sid, "name": name, "cwd": cwd, "kind": "interactive"}))


async def test_a_fork_in_the_same_folder_is_reached_by_its_id(agent):
    a, hub, local, tmp = agent
    work = tmp / ".claude-work"
    work.mkdir()
    # Two running sessions in one folder: the original and a fork. Both pids are alive (this test process).
    live(work, os.getpid(), "id-original", "Veolia", "/w/veolia")
    live(work, os.getppid(), "id-fork", "Veolia (fork)", "/w/veolia")
    log = tmp / "helper-log.json"
    a.cfg.claude_bin = fake_claude(
        tmp,
        "import json,sys\n"
        f"json.dump({{'prompt':sys.stdin.read()}}, open({str(log)!r},'w'))\n"
        "print(json.dumps({'type':'result','result':'SENT','is_error':False}))\n",
    )
    h = {"x-ccb-messaging": "1", "x-ccb-config-dir": quote(str(work))}
    await local.post("/hook", headers=h, content=hook("SessionStart", "id-original", "/w/veolia"))
    await local.post("/hook", headers=h, content=hook("SessionStart", "id-fork", "/w/veolia"))
    await drain(a, hub)
    assert [(e["session"], e["data"]["title"]) for e in hub.events] == [("veolia", "Veolia"), ("veolia-2", "Veolia (fork)")]

    await a.handle_command({"id": 9, "session": "veolia-2", "kind": "instruction", "payload": {"text": "status?"}})
    assert hub.reports[-1][:2] == (9, "sent")
    prompt = json.loads(log.read_text())["prompt"]
    assert "\nVeolia (fork)\n" in prompt and "letter for letter" in prompt
    assert "working directory" not in prompt


async def test_a_session_claude_code_no_longer_lists_is_not_guessed(agent):
    a, hub, local, tmp = agent
    work = tmp / ".claude-work"
    work.mkdir()
    live(work, os.getpid(), "someone-else", "Other", "/w/api")
    a.cfg.claude_bin = fake_claude(tmp, "import sys\nsys.exit('the helper must not run')\n")
    h = {"x-ccb-messaging": "1", "x-ccb-config-dir": quote(str(work))}
    await local.post("/hook", headers=h, content=hook("SessionStart", "gone-123456", "/w/api"))
    await a.handle_command({"id": 10, "session": "api", "kind": "instruction", "payload": {"text": "x"}})
    assert hub.reports[-1] == (10, "failed", "Claude Code doesn't list session gone-123 as running on this machine")


def test_helper_prompt_by_name():
    p = helper_prompt("/w/veolia", "", "hello", name="Veolia (fork)")
    assert "\nVeolia (fork)\n" in p and "working directory" not in p and "hello" in p
    assert "working directory" in helper_prompt("/w/veolia", "", "hello")


def peer_entry(text: str) -> dict:
    """A transcript line for a message another session sent, as Claude Code writes it."""
    return {"type": "user", "isMeta": True, "origin": {"kind": "peer", "body": text}, "message": {"role": "user", "content": f"Another Claude session sent a message:\n{text}"}}


def write_lines(path: Path, entries: list[dict]) -> None:
    with open(path, "a", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def test_scan_transcript_finds_only_prompts_and_picks_up_where_it_left_off(tmp_path):
    t = tmp_path / "t.jsonl"
    tool_output = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "[via claude-bridge #9] from a log"}]}}
    write_lines(t, [peer_entry("[via claude-bridge #30] An instruction ..."), tool_output, {"type": "assistant", "message": {"content": "[via claude-bridge #8]"}}])
    found, offset = scan_transcript(str(t), -1)
    assert found == {30}
    write_lines(t, [{"type": "user", "message": {"content": "[via claude-bridge #31] typed"}}])
    assert scan_transcript(str(t), offset)[0] == {31}
    assert scan_transcript(str(tmp_path / "missing.jsonl"), -1) is None


async def test_a_stop_names_the_instructions_its_turn_took_in(agent):
    """Two instructions in quick succession: the turn that answers the first must not be
    taken as the reply to the second, which the session hadn't received yet."""
    a, hub, local, tmp = agent
    a.cfg.claude_bin = fake_claude(tmp, "import json,sys\nsys.stdin.read()\nprint(json.dumps({'result':'SENT','is_error':False}))\n")
    t = tmp / "session.jsonl"
    write_lines(t, [peer_entry("[via claude-bridge #3] long ago")])
    h = {"x-ccb-messaging": "1"}
    await local.post("/hook", headers=h, content=hook("SessionStart", "d1", "/w/api"))
    await a.handle_command({"id": 30, "session": "api", "kind": "instruction", "payload": {"text": "first"}})
    await a.handle_command({"id": 31, "session": "api", "kind": "instruction", "payload": {"text": "second"}})

    write_lines(t, [peer_entry("[via claude-bridge #30] An instruction ...\n\nfirst")])
    await local.post("/hook", headers=h, content=hook("Stop", "d1", "/w/api", last_assistant_message="one", transcript_path=str(t)))
    write_lines(t, [peer_entry("[via claude-bridge #31] An instruction ...\n\nsecond")])
    await local.post("/hook", headers=h, content=hook("Stop", "d1", "/w/api", last_assistant_message="two", transcript_path=str(t)))
    # With nothing awaited, a stop carries no list, and the hub falls back to timing.
    await local.post("/hook", headers=h, content=hook("Stop", "d1", "/w/api", last_assistant_message="three", transcript_path=str(t)))
    await drain(a, hub)
    stops = [(e["text"], e["data"].get("commands")) for e in hub.events if e["kind"] == "stop"]
    assert stops == [("one", [30]), ("two", [31]), ("three", None)]


def test_helper_prompt_names_the_command():
    assert "[via claude-bridge #31] An instruction" in helper_prompt("/w", "", "hi", command_id=31)
    assert "[via claude-bridge] An instruction" in helper_prompt("/w", "", "hi")
