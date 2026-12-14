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
    with pytest.raises(BridgeError, match="matches several sessions"):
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


async def test_sessions_are_picked_by_id(hub):
    """Two sessions in one folder (a fork): listed apart, each reachable by its id."""
    ip = "100.0.0.2"
    for name, sid, title in (("veolia", "0b081d8c-aaaa", "Veolia"), ("veolia-2", "11ca0f74-bbbb", "Veolia (fork)")):
        await post_events(hub, ip, {"session": name, "kind": "session_start", "data": {"cwd": "/w/veolia", "claude_session_id": sid, "title": title, "messaging": True}})
    listed = {s["id"]: (s["title"], s["name"]) for s in (await hub.list_sessions())["sessions"]}
    assert listed == {"0b081d8c-aaaa": ("Veolia", "veolia"), "11ca0f74-bbbb": ("Veolia (fork)", "veolia-2")}

    assert hub.resolve("11ca0f74-bbbb")["name"] == "veolia-2"
    assert hub.resolve("11CA0F74")["name"] == "veolia-2"
    assert hub.resolve("desktop/11ca0f74")["name"] == "veolia-2"
    assert hub.resolve("Veolia (fork)")["name"] == "veolia-2"
    for ambiguous in ("/w/veolia", "veolia"):
        with pytest.raises(BridgeError, match="0b081d8c-aaaa .*11ca0f74-bbbb|11ca0f74-bbbb .*0b081d8c-aaaa"):
            hub.resolve(ambiguous)
    with pytest.raises(BridgeError, match="No session"):
        hub.resolve("12345678")

    res = await hub.send_instruction("11ca0f74", "status?", wait_seconds=0)
    assert res["session"] == "desktop/veolia-2"


async def test_a_name_works_when_one_open_session_matches(hub):
    ip = "100.0.0.2"
    await post_events(hub, ip, {"session": "api", "kind": "session_start", "data": {"cwd": "/w/api", "claude_session_id": "old-session-1"}})
    await post_events(hub, ip, {"session": "api", "kind": "session_end"})
    await post_events(hub, ip, {"session": "api-2", "kind": "session_start", "data": {"cwd": "/w/api", "claude_session_id": "new-session-2"}})
    # The closed session in the same folder doesn't make the open one ambiguous.
    assert hub.resolve("/w/api")["name"] == "api-2"
    assert hub.resolve("api")["name"] == "api-2"


async def test_wait_for_result_returns_as_soon_as_the_session_replies(hub):
    ip = "100.0.0.2"
    await post_events(hub, ip, {"session": "web", "kind": "session_start", "data": {"cwd": "/w", "claude_session_id": "web-session-1"}})
    # An earlier turn's result must not count as the reply.
    await post_events(hub, ip, {"session": "web", "kind": "stop", "text": "old turn"})

    send = asyncio.create_task(hub.send_instruction("web-session-1", "status?", wait_for_reply=30))
    async with agent_client(hub, ip) as c:
        cmd = (await c.get("/agent/commands", params={"wait": 2})).json()["commands"][0]
        await c.post(f"/agent/commands/{cmd['id']}", json={"status": "sent"})
        await asyncio.sleep(0.2)
        assert not send.done()
        started = asyncio.get_running_loop().time()
        await post_events(hub, ip, {"session": "web", "kind": "stop", "text": "all green"})
    res = await asyncio.wait_for(send, 5)
    assert asyncio.get_running_loop().time() - started < 1
    assert res["replied"] is True and res["result"] == "all green" and res["command_id"] == cmd["id"]

    # Asked again later, the same command still gives its own reply.
    again = await hub.wait_for_result(cmd["id"], timeout=0)
    assert again["result"] == "all green"


async def test_wait_for_result_times_out_and_reports_failure(hub):
    ip = "100.0.0.2"
    await post_events(hub, ip, {"session": "web", "kind": "session_start", "data": {"cwd": "/w", "claude_session_id": "web-session-1"}})
    cid = hub._queue("desktop", "web", "instruction", {"text": "x"})
    res = await hub.wait_for_result(cid, timeout=0.3)
    assert res["replied"] is False and "wait_for_result again" in res["note"]

    waiting = asyncio.create_task(hub.wait_for_result(cid, timeout=30))
    await asyncio.sleep(0.1)
    await hub.command_report("desktop", cid, "failed", "the session is closed")
    res = await asyncio.wait_for(waiting, 5)
    assert res["replied"] is False and res["status"] == "failed" and res["detail"] == "the session is closed"

    with pytest.raises(BridgeError):
        await hub.wait_for_result(99999)


async def test_mcp_wait_tools(hub):
    async with Client(build_mcp(hub)) as client:
        tools = {t.name: t for t in await client.list_tools()}
        assert "wait_for_result" in tools
        assert {"wait", "timeout"} <= set(tools["send_instruction"].input_schema["properties"])


async def test_wait_for_result_still_finds_a_reply_after_a_failed_report(hub):
    """An agent that reported failed for an instruction that did get through: a reply that
    arrives later is still picked up by wait_for_result."""
    ip = "100.0.0.2"
    await post_events(hub, ip, {"session": "web", "kind": "session_start", "data": {"cwd": "/w", "claude_session_id": "web-session-1"}})
    cid = hub._queue("desktop", "web", "instruction", {"text": "x"})
    await hub.command_report("desktop", cid, "failed", "not delivered: SENT: delivered, but I have not seen its reply")
    await post_events(hub, ip, {"session": "web", "kind": "stop", "text": "OK /w"})
    res = await hub.wait_for_result(cid, timeout=0)
    assert res["replied"] is True and res["result"] == "OK /w"


async def test_a_reply_goes_to_the_instruction_its_turn_took_in(hub):
    """Two instructions queued seconds apart: the turn answering the first is not the
    second's reply, even though it ended after the second was queued."""
    ip = "100.0.0.2"
    await post_events(hub, ip, {"session": "web", "kind": "session_start", "data": {"cwd": "/w", "claude_session_id": "web-session-1"}})
    first = hub._queue("desktop", "web", "instruction", {"text": "a"})
    second = hub._queue("desktop", "web", "instruction", {"text": "b"})
    for cid in (first, second):
        await hub.command_report("desktop", cid, "sent")
    await post_events(hub, ip, {"session": "web", "kind": "stop", "text": "answer a", "data": {"commands": [first]}})
    assert (await hub.wait_for_result(first, timeout=0))["result"] == "answer a"
    assert (await hub.wait_for_result(second, timeout=0))["replied"] is False
    await post_events(hub, ip, {"session": "web", "kind": "stop", "text": "answer b", "data": {"commands": [second]}})
    assert (await hub.wait_for_result(second, timeout=0))["result"] == "answer b"


async def test_without_a_list_a_turn_counts_only_once_the_instruction_was_passed_on(hub):
    ip = "100.0.0.2"
    await post_events(hub, ip, {"session": "web", "kind": "session_start", "data": {"cwd": "/w", "claude_session_id": "web-session-1"}})
    cid = hub._queue("desktop", "web", "instruction", {"text": "a"})
    await hub.command_report("desktop", cid, "with_agent", "passing it on")
    await post_events(hub, ip, {"session": "web", "kind": "stop", "text": "an earlier turn"})
    assert (await hub.wait_for_result(cid, timeout=0))["replied"] is False
    await hub.command_report("desktop", cid, "sent")
    await post_events(hub, ip, {"session": "web", "kind": "stop", "text": "answer a"})
    assert (await hub.wait_for_result(cid, timeout=0))["result"] == "answer a"
