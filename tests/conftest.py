import httpx
import pytest

from ccbridge.hub import Hub
from ccbridge.push import Pusher
from ccbridge.store import Store

AGENTS = {"100.0.0.1": "laptop", "100.0.0.2": "desktop"}


@pytest.fixture
def hub(tmp_path):
    return Hub(Store(tmp_path / "hub.db"), Pusher("none"), dict(AGENTS))


def agent_client(hub: Hub, ip: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=hub.agent_app(), client=(ip, 5000)), base_url="http://hub")
