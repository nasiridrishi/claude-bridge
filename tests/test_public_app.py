from starlette.testclient import TestClient

from ccbridge.config import HubConfig
from ccbridge.hub import RATE_RULES, RateLimit, build_auth, build_mcp


def make_app(hub):
    cfg = HubConfig(
        public_url="https://host.example.ts.net",
        github_user_id=42,
        agents={},
        secrets={"GITHUB_CLIENT_ID": "id", "GITHUB_CLIENT_SECRET": "secret", "CCB_JWT_SIGNING_KEY": "k" * 32},
    )
    mcp = build_mcp(hub, auth=build_auth(cfg))
    inner = mcp.http_app(path="/mcp", allowed_hosts=["host.example.ts.net"])
    return RateLimit(inner, dict(RATE_RULES))


def test_mcp_needs_a_token_and_oauth_metadata_is_served(hub):
    with TestClient(make_app(hub), base_url="https://host.example.ts.net") as c:
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={"accept": "application/json, text/event-stream"})
        assert r.status_code == 401
        meta = c.get("/.well-known/oauth-authorization-server")
        assert meta.status_code == 200
        assert meta.json()["issuer"].startswith("https://host.example.ts.net")


def test_registration_is_rate_limited(hub):
    with TestClient(make_app(hub), base_url="https://host.example.ts.net") as c:
        codes = [c.post("/register", json={}).status_code for _ in range(RATE_RULES["/register"] + 2)]
        assert codes[-1] == 429 and 429 not in codes[: RATE_RULES["/register"]]
