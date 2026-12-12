import time

from ccbridge.store import QUEUED, WITH_AGENT, Store


def test_cursor_paging(tmp_path):
    s = Store(tmp_path / "x.db")
    s.upsert_session("m", "a")
    ids = [s.add_event("m", "a", "stop", f"t{i}") for i in range(5)]
    first = s.events_after(0, 2)
    assert [e["id"] for e in first] == ids[:2]
    rest = s.events_after(first[-1]["id"], 10)
    assert [e["id"] for e in rest] == ids[2:]
    # Reading again from the same cursor gives the same events: nothing is marked read.
    assert [e["id"] for e in s.events_after(first[-1]["id"], 10)] == ids[2:]


def test_take_commands_redelivers_stale(tmp_path):
    s = Store(tmp_path / "x.db")
    cid = s.add_command("m", "a", "instruction", {"text": "hi"})
    assert [c["id"] for c in s.take_commands("m")] == [cid]
    assert s.command(cid)["status"] == WITH_AGENT
    assert s.take_commands("m") == []
    # Pretend the agent died holding it for 3 minutes.
    s._x("UPDATE commands SET updated_at = ? WHERE id = ?", (time.time() - 180, cid))
    assert [c["id"] for c in s.take_commands("m")] == [cid]


def test_commands_are_per_mac(tmp_path):
    s = Store(tmp_path / "x.db")
    s.add_command("m1", "a", "instruction", {})
    assert s.take_commands("m2") == []
    assert s.command(1)["status"] == QUEUED
