import asyncio
import os
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from ccbridge.agent import Agent, local_server
from ccbridge.config import AgentConfig
from ccbridge.local import ENDPOINT_FILE, read_endpoint, request, write_endpoint


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_endpoint_round_trip(tmp_path):
    path = write_endpoint({"transport": "tcp", "port": 1, "token": "t"}, tmp_path)
    assert path.name == ENDPOINT_FILE
    assert read_endpoint(tmp_path) == {"transport": "tcp", "port": 1, "token": "t"}
    if os.name != "nt":
        assert path.stat().st_mode & 0o077 == 0
    (tmp_path / ENDPOINT_FILE).write_text('{"transport": "ftp"}')
    assert read_endpoint(tmp_path) is None
    assert request("GET", "/x", folder=tmp_path) is None  # no agent: quietly nothing


async def test_tcp_transport_needs_the_token(tmp_path):
    cfg = AgentConfig(hub_url="http://hub", state_dir=tmp_path, local_transport="tcp")
    agent = Agent(cfg, client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})), base_url="http://hub"))
    _, endpoint = local_server(agent, cfg)
    assert endpoint["transport"] == "tcp" and len(endpoint["token"]) > 30
    app = agent.app(endpoint["token"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent") as c:
        assert (await c.post("/hook", content=b"{}")).status_code == 403
        assert (await c.post("/hook", content=b"{}", headers={"x-ccb-token": "wrong"})).status_code == 403
        ok = await c.post("/hook", content=b"{}", headers={"x-ccb-token": endpoint["token"], "x-ccb-session": "s"})
        assert ok.status_code == 200


@pytest.mark.parametrize("transport", ["tcp"] if os.name == "nt" else ["unix", "tcp"])
def test_request_reaches_a_live_agent(tmp_path, transport):
    import tempfile

    sock = (tempfile.gettempdir() if os.name == "nt" else "/tmp") + f"/ccb-local-{os.getpid()}.sock"
    cfg = AgentConfig(hub_url="http://hub", state_dir=tmp_path, local_transport=transport, socket_path=sock, local_port=free_port())
    agent = Agent(cfg, client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})), base_url="http://hub"))
    server, endpoint = local_server(agent, cfg)
    write_endpoint(endpoint, tmp_path)
    thread = threading.Thread(target=lambda: asyncio.run(server.serve()), daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        status, body = request("POST", "/hook", b'{"hook_event_name": "Stop", "cwd": "/w"}', {"X-CCB-Session": "s1"}, folder=tmp_path)
        assert status == 200 and b"ok" in body
    finally:
        server.should_exit = True
        thread.join(5)
        if transport == "unix" and os.path.exists(sock):
            os.unlink(sock)
