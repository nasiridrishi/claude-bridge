import asyncio

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from ccbridge.hub import BridgeError, Hub, build_mcp
from conftest import agent_client


async def post_events(hub, ip, *events):
    async with agent_client(hub, ip) as c:
        r = await c.post("/agent/events", json={"events": list(events)})
        assert r.status_code == 200
        return r.json()


async def test_unknown_peer_is_refused(hub):
    async with agent_client(hub, "100.9.9.9") as c:
        assert (await c.post("/agent/events", json={"events": []})).status_code == 403
        assert (await c.get("/agent/commands", params={"wait": 0})).status_code == 403


async def test_mac_name_comes_from_ip_not_the_agent(hub):
    await post_events(hub, "100.0.0.2", {"session": "api", "kind": "session_start", "data": {"cwd": "/w", "machine": "laptop"}})
    sessions = (await hub.list_sessions())["sessions"]
    assert [s["session"] for s in sessions] == ["desktop/api"]


async def test_bad_events_are_dropped(hub):
    res = await post_events(hub, "100.0.0.1", {"session": "../etc", "kind": "stop"}, {"session": "ok", "kind": "rm -rf"})
    assert res["accepted"] == []


async def test_push_only_for_bridge_turns_or_watched(hub):
    ip = "100.0.0.1"
    await post_events(hub, ip, {"session": "web", "kind": "session_start", "data": {"cwd": "/w", "claude_session_id": "abc"}})
    await post_events(hub, ip, {"session": "web", "kind": "stop", "text": "done by hand"})
    assert hub.pusher.sent == []

    await hub.watch_session("web")
    await post_events(hub, ip, {"session": "web", "kind": "stop", "text": "again"})
    assert len(hub.pusher.sent) == 1
    await hub.watch_session("web", False)

    # A bridge-started turn pushes once, then the flag clears.
    cid = hub._queue("laptop", "web", "instruction", {"text": "x"})
    await hub.command_report("laptop", cid, "delivered")
    await post_events(hub, ip, {"session": "web", "kind": "stop", "text": "bridge result"})
    await post_events(hub, ip, {"session": "web", "kind": "stop", "text": "later manual turn"})
    assert len(hub.pusher.sent) == 2
    assert "finished" in hub.pusher.sent[-1][0]
    # The push never carries the result text.
    assert all("bridge result" not in t + m for t, m in hub.pusher.sent)


async def test_instruction_round_trip(hub):
    ip = "100.0.0.1"
    await post_events(hub, ip, {"session": "web", "kind": "session_start", "data": {"cwd": "/w"}})
    await post_events(hub, ip, {"session": "web", "kind": "channel_up"})
    send = asyncio.create_task(hub.send_instruction("web", "run the tests", wait_seconds=5))
    async with agent_client(hub, ip) as c:
        cmds = (await c.get("/agent/commands", params={"wait": 2})).json()["commands"]
        assert cmds[0]["kind"] == "instruction" and cmds[0]["payload"]["text"] == "run the tests"
        # Another machine can't report on this machine's command.
        async with agent_client(hub, "100.0.0.2") as other:
            assert (await other.post(f"/agent/commands/{cmds[0]['id']}", json={"status": "delivered"})).status_code == 404
        await c.post(f"/agent/commands/{cmds[0]['id']}", json={"status": "delivered"})
    res = await send
    assert res["status"] == "delivered"
    assert (await hub.list_sessions())["sessions"][0]["state"] == "working"


async def test_cursor_updates_and_full_result(hub):
    ip = "100.0.0.1"
    long_text = "x" * 3000 + " ghp_abcdefghijklmnopqrstuvwxyz0123"
    await post_events(hub, ip, {"session": "web", "kind": "stop", "text": long_text})
    up = await hub.get_updates(0)
    assert up["next_cursor"] == up["events"][0]["id"]
    assert len(up["events"][0]["text"]) < 600
    assert (await hub.get_updates(up["next_cursor"]))["events"] == []
    full = (await hub.get_result("web"))["result"]
    assert full.startswith("x" * 3000) and "ghp_" not in full


async def test_resume_rules(hub):
    ip = "100.0.0.1"
    await post_events(hub, ip, {"session": "web", "kind": "session_start", "data": {"cwd": "/w", "claude_session_id": "abc"}})
    with pytest.raises(BridgeError, match="still open"):
        await hub.resume_session("web", "go on")
    await post_events(hub, ip, {"session": "web", "kind": "session_end"})
    with pytest.raises(BridgeError, match="closed"):
        await hub.send_instruction("web", "hi", wait_seconds=0)
    res = await hub.resume_session("web", "go on")
    assert hub.store.command(res["command_id"])["payload"] == {"text": "go on", "claude_session_id": "abc"}


async def test_ambiguous_names_need_mac(hub):
    await post_events(hub, "100.0.0.1", {"session": "api", "kind": "session_start"})
    await post_events(hub, "100.0.0.2", {"session": "api", "kind": "session_start"})
    with pytest.raises(BridgeError, match="several machines"):
        await hub.get_result("api")
    assert (await hub.get_result("desktop/api"))["session"] == "desktop/api"


async def test_mcp_tools_and_permission_relay_off(hub):
    mcp = build_mcp(hub)
    async with Client(mcp) as client:
        names = {t.name for t in await client.list_tools()}
        assert {"list_sessions", "get_updates", "get_result", "send_instruction", "resume_session"} <= names
        assert "answer_permission" not in names
        res = await client.call_tool("list_sessions", {})
        assert res.data["sessions"] == []
        with pytest.raises(ToolError):
            await client.call_tool("get_result", {"session": "nope"})
    assert [a["action"] for a in hub.store.audit_rows()][:2] == ["get_result", "list_sessions"]


async def test_permission_relay_when_on(tmp_path):
    from ccbridge.push import Pusher
    from ccbridge.store import Store

    hub = Hub(Store(tmp_path / "h.db"), Pusher(), {"100.0.0.1": "m"}, allow_permission_relay=True)
    hub.store.upsert_session("m", "web")
    with pytest.raises(BridgeError):
        await hub.answer_permission("web", "abcde", "maybe")
    res = await hub.answer_permission("web", "ABCDE", "allow")
    assert hub.store.command(res["command_id"])["payload"] == {"request_id": "abcde", "behavior": "allow"}
    async with Client(build_mcp(hub)) as client:
        assert "answer_permission" in {t.name for t in await client.list_tools()}


async def test_sessions_show_their_profile(hub):
    await post_events(hub, "100.0.0.2", {"session": "api", "kind": "session_start", "data": {"cwd": "/w", "profile": "work"}})
    await post_events(hub, "100.0.0.2", {"session": "web", "kind": "session_start", "data": {"cwd": "/w"}})
    got = {s["name"]: s["profile"] for s in (await hub.list_sessions())["sessions"]}
    assert got == {"api": "work", "web": "default"}


async def test_desktop_sessions_take_instructions_by_session_messaging(hub):
    ip = "100.0.0.2"
    await post_events(hub, ip, {"session": "api", "kind": "session_start", "data": {"cwd": "/w/api", "origin": "auto", "messaging": True}})
    await post_events(hub, ip, {"session": "old", "kind": "session_start", "data": {"cwd": "/w/old", "origin": "auto", "messaging": False}})
    await post_events(hub, ip, {"session": "web", "kind": "session_start", "data": {"cwd": "/w/web", "origin": "bridge", "messaging": True}})
    await post_events(hub, ip, {"session": "web", "kind": "channel_up", "data": {}})
    got = {s["name"]: s for s in (await hub.list_sessions())["sessions"]}
    assert got["api"]["instructions_via"] == "session messaging" and got["api"]["can_receive_instructions"]
    assert got["api"]["started_with"].startswith("Claude Code")
    assert not got["old"]["can_receive_instructions"]
    assert got["web"]["instructions_via"] == "channel" and got["web"]["started_with"] == "ccbridge-open"
    await post_events(hub, ip, {"session": "api", "kind": "session_end", "data": {}})
    got = {s["name"]: s for s in (await hub.list_sessions())["sessions"]}
    assert got["api"]["instructions_via"] == "" and not got["api"]["can_receive_instructions"]
