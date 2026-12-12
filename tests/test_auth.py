from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.providers.github import GitHubProvider

from ccbridge.config import HubConfig
from ccbridge.hub import build_auth


async def test_only_the_configured_github_user_gets_in(monkeypatch, tmp_path):
    cfg = HubConfig(
        public_url="https://host.example.ts.net",
        github_user_id=42,
        agents={},
        secrets={"GITHUB_CLIENT_ID": "id", "GITHUB_CLIENT_SECRET": "secret", "CCB_JWT_SIGNING_KEY": "k" * 32},
    )
    provider = build_auth(cfg)

    async def fake(self, token):
        uid = token.split(":")[1]
        return AccessToken(token=token, client_id=uid, scopes=["user"], subject=uid, claims={"login": "x"})

    monkeypatch.setattr(GitHubProvider, "load_access_token", fake)
    assert (await provider.load_access_token("t:42")) is not None
    assert (await provider.load_access_token("t:43")) is None
