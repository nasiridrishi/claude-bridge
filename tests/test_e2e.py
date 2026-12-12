"""End to end on one machine: real hub agent API, real agent (Unix socket or tcp + token),
the real hook, and the real channel.ts driven by a stand-in for Claude Code."""

import asyncio
import json
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path

import pytest
import uvicorn

from ccbridge.agent import Agent, local_server
from ccbridge.config import AgentConfig
from ccbridge.hub import Hub
from ccbridge.local import write_endpoint
from ccbridge.push import Pusher
from ccbridge.store import Store

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not shutil.which("bun"), reason="needs bun")
TRANSPORTS = ["tcp"] if os.name == "nt" else ["unix", "tcp"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def wait_for(pred, timeout=15):
    for _ in range(int(timeout / 0.1)):
        if pred():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("timed out")


async def run_hook(home: Path, session: str, payload: dict, config_dir: Path | None = None) -> None:
    env = {**os.environ, "CCB_SESSION": session, "CCB_HOME": str(home)}
    env.pop("CLAUDE_CONFIG_DIR", None)
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = str(config_dir)
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "ccbridge.hook", stdin=asyncio.subprocess.PIPE, env=env)
    await proc.communicate(json.dumps(payload).encode())
    assert proc.returncode == 0


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_end_to_end(tmp_path, transport):
    port = free_port()
    hub = Hub(Store(tmp_path / "hub.db"), Pusher(), {"127.0.0.1": "test-machine"})
    hub_server = uvicorn.Server(uvicorn.Config(hub.agent_app(), host="127.0.0.1", port=port, log_level="warning"))
    home = tmp_path / "state"
    # A Unix socket path must stay short (macOS allows about 104 bytes).
    sock = Path(tempfile.gettempdir() if os.name == "nt" else "/tmp") / f"ccb-e2e-{os.getpid()}.sock"
    cfg = AgentConfig(
        hub_url=f"http://127.0.0.1:{port}", account="test", state_dir=home, local_transport=transport, socket_path=sock, local_port=free_port()
    )
    agent = Agent(cfg)
    agent_server, endpoint = local_server(agent, cfg)
    write_endpoint(endpoint, home)
    tasks = [asyncio.create_task(t) for t in (hub_server.serve(), agent_server.serve(), agent.sender(), agent.poller())]
    try:
        await wait_for(lambda: agent_server.started and hub_server.started)

        profile = tmp_path / ".claude-work"
        await run_hook(home, "e2e", {"hook_event_name": "SessionStart", "session_id": "cc-1", "cwd": str(tmp_path), "source": "startup"}, profile)
        await wait_for(lambda: hub.store.session("test-machine", "e2e") is not None)
        await wait_for(lambda: hub.store.session("test-machine", "e2e")["profile"] == "work")
        assert agent.registry.get("e2e")["config_dir"] == str(profile)

        env = {**os.environ, "CCB_SESSION": "e2e", "CCB_HOME": str(home)}
        client = await asyncio.create_subprocess_exec(
            "bun", str(ROOT / "channel" / "test" / "e2e-client.ts"), env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        await wait_for(lambda: (hub.store.session("test-machine", "e2e") or {}).get("channel_connected") == 1, timeout=20)

        status = await hub.send_instruction("e2e", "say hello", wait_seconds=15)
        assert status["status"] == "delivered", status

        out, err = await asyncio.wait_for(client.communicate(), timeout=30)
        assert client.returncode == 0, err.decode()
        got = json.loads(out.decode().strip().splitlines()[-1])
        assert got["params"]["content"] == "say hello"
        assert got["params"]["meta"] == {"from": "claude_bridge", "command_id": str(status["command_id"])}
        assert "claude/channel" in got["caps"]["experimental"]
        assert "claude/channel/permission" not in got["caps"]["experimental"]
        assert got["tools"] == ["ack"]

        await run_hook(home, "e2e", {"hook_event_name": "Stop", "session_id": "cc-1", "cwd": str(tmp_path), "last_assistant_message": "hello!"})
        await wait_for(lambda: hub.store.latest_event("test-machine", "e2e", ("stop",)) is not None)
        assert (await hub.get_result("e2e"))["result"] == "hello!"
        assert hub.pusher.sent and "finished" in hub.pusher.sent[-1][0]  # bridge-started turn pushes
        # The channel said goodbye when its client went away.
        await wait_for(lambda: hub.store.session("test-machine", "e2e")["channel_connected"] == 0)
    finally:
        hub_server.should_exit = agent_server.should_exit = True
        await asyncio.sleep(0.3)
        for t in tasks:
            t.cancel()
        if sock.exists():
            sock.unlink()
