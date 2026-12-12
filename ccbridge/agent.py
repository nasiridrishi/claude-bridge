"""The agent: one per machine, run as a login service (launchd, systemd or Task Scheduler).

* Listens locally for Claude Code hooks and for the `ccb` channel server that runs
  inside each bridged session: a Unix socket in a 0700 folder on macOS and Linux, or
  127.0.0.1 with a random per-start token on Windows. Never on a network address.
* Dials out to the hub over Tailscale: sends events, long-polls for commands.
* Holds no secrets. The hub knows this machine by its Tailscale IP.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import __version__
from .config import SESSION_NAME_RE, AgentConfig, expand
from .local import CONFIG_DIR_HEADER, TOKEN_HEADER, profile_name, write_endpoint
from .local import state_dir as default_state_dir
from .redact import MAX_RESULT_CHARS, clean

log = logging.getLogger("ccbridge.agent")

CHANNEL_PICKUP_SECONDS = 60
NEEDS_YOU_TYPES = {"permission_prompt", "elicitation_dialog"}
BRIDGE_TAG = "[via claude-bridge]"


def normalize_hook(payload: dict[str, Any], session: str) -> dict[str, Any] | None:
    """Turn a Claude Code hook input into a bridge event, or None to ignore it."""
    name = payload.get("hook_event_name")
    base = {"cwd": payload.get("cwd", ""), "claude_session_id": payload.get("session_id", "")}
    if name == "SessionStart":
        return {"session": session, "kind": "session_start", "data": {**base, "source": payload.get("source", "")}}
    if name == "SessionEnd":
        return {"session": session, "kind": "session_end", "data": {**base, "reason": payload.get("reason", "")}}
    if name == "Stop":
        return {"session": session, "kind": "stop", "text": payload.get("last_assistant_message") or "", "data": base}
    if name == "StopFailure":
        text = payload.get("error") or payload.get("error_message") or payload.get("message") or ""
        if isinstance(text, (dict, list)):
            text = json.dumps(text)
        return {
            "session": session,
            "kind": "stop_failure",
            "text": str(text),
            "data": {**base, "error_type": payload.get("error_type") or payload.get("reason") or ""},
        }
    if name == "Notification":
        ntype = payload.get("notification_type", "")
        if ntype not in NEEDS_YOU_TYPES:
            return None
        return {"session": session, "kind": "needs_you", "text": payload.get("message", ""), "data": {**base, "notification_type": ntype}}
    return None


class Registry:
    """What this agent knows about its sessions. Kept on disk so a restart keeps cwd and ids."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data: dict[str, dict[str, Any]] = json.loads(path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def update(self, session: str, exact: dict[str, Any] | None = None, **fields: Any) -> None:
        """Set fields, skipping empty ones. Fields in `exact` are set even when empty."""
        self.data.setdefault(session, {}).update({k: v for k, v in fields.items() if v not in (None, "")}, **(exact or {}))
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data))
            os.chmod(tmp, 0o600)
            tmp.replace(self.path)
        except OSError as e:
            log.warning("could not save registry: %s", e)

    def get(self, session: str) -> dict[str, Any]:
        return self.data.get(session, {})


class Agent:
    def __init__(self, cfg: AgentConfig, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.client = client or httpx.AsyncClient(base_url=cfg.hub_url, timeout=httpx.Timeout(40, connect=10))
        self.registry = Registry(cfg.state_dir / "agent-sessions.json")
        self.outbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=2000)
        self.queues: dict[str, asyncio.Queue[dict[str, Any]]] = defaultdict(asyncio.Queue)
        self.channels: dict[str, int] = defaultdict(int)  # session -> connected channel count
        self.picked: set[int] = set()

    # ---------------------------------------------------------------- outbound
    def emit(self, event: dict[str, Any]) -> None:
        try:
            self.outbox.put_nowait(event)
        except asyncio.QueueFull:
            log.warning("outbox full, dropping %s", event.get("kind"))

    async def report(self, command_id: int, status: str, detail: str = "") -> None:
        for attempt in range(5):
            try:
                await self.client.post(f"/agent/commands/{command_id}", json={"status": status, "detail": detail})
                return
            except httpx.HTTPError as e:
                log.warning("report failed (%s), retrying", e)
                await asyncio.sleep(2**attempt)

    async def sender(self) -> None:
        while True:
            first = await self.outbox.get()
            batch = [first]
            while not self.outbox.empty() and len(batch) < 50:
                batch.append(self.outbox.get_nowait())
            delay = 1.0
            while True:
                try:
                    r = await self.client.post("/agent/events", json={"events": batch})
                    if r.status_code < 500:
                        break
                except httpx.HTTPError as e:
                    log.warning("hub unreachable (%s); retrying in %.0fs", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def poller(self) -> None:
        delay = 1.0
        while True:
            try:
                await self.client.post("/agent/hello", json={"account": self.cfg.account, "version": __version__})
                r = await self.client.get("/agent/commands", params={"wait": 25})
                r.raise_for_status()
                delay = 1.0
                for cmd in r.json().get("commands", []):
                    asyncio.create_task(self.handle_command(cmd))
            except (httpx.HTTPError, ValueError) as e:
                log.warning("command poll failed (%s); retrying in %.0fs", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    # ---------------------------------------------------------------- commands
    async def handle_command(self, cmd: dict[str, Any]) -> None:
        cid, session, kind, payload = int(cmd["id"]), str(cmd["session"]), cmd["kind"], cmd.get("payload") or {}
        if not SESSION_NAME_RE.match(session):
            await self.report(cid, "failed", "bad session name")
            return
        if kind == "instruction":
            await self.queues[session].put({"type": "instruction", "command_id": cid, "text": str(payload.get("text", ""))})
            asyncio.create_task(self._pickup_deadline(cid, session, str(payload.get("text", ""))))
        elif kind == "permission":
            if not self.cfg.allow_permission_relay:
                await self.report(cid, "failed", "permission relay is off on this machine")
                return
            await self.queues[session].put(
                {"type": "permission", "command_id": cid, "request_id": payload.get("request_id"), "behavior": payload.get("behavior")}
            )
            asyncio.create_task(self._pickup_deadline(cid, session, None))
        elif kind == "resume":
            await self.resume(cid, session, str(payload.get("text", "")), str(payload.get("claude_session_id", "")))
        else:
            await self.report(cid, "failed", f"unknown command {kind}")

    async def _pickup_deadline(self, cid: int, session: str, text: str | None) -> None:
        await asyncio.sleep(CHANNEL_PICKUP_SECONDS)
        if cid in self.picked:
            return
        self._drop_from_queue(session, cid)
        if text is not None and self.cfg.tmux_fallback and await self.tmux_type(session, text):
            await self.report(cid, "sent", "typed into the tmux session (no channel; no confirmation)")
            return
        await self.report(cid, "failed", "no bridge channel picked it up; is the session open with ccbridge-open?")

    def _drop_from_queue(self, session: str, cid: int) -> None:
        q = self.queues[session]
        keep = []
        while not q.empty():
            item = q.get_nowait()
            if item.get("command_id") != cid:
                keep.append(item)
        for item in keep:
            q.put_nowait(item)

    async def tmux_type(self, session: str, text: str) -> bool:
        tmux = shutil.which("tmux")
        if not tmux:
            return False
        target = f"ccb-{session}"
        if subprocess.run([tmux, "has-session", "-t", target], capture_output=True).returncode != 0:
            return False
        line = f"{BRIDGE_TAG} {text}".replace("\n", " ")
        subprocess.run([tmux, "send-keys", "-t", target, "-l", line], check=False)
        subprocess.run([tmux, "send-keys", "-t", target, "Enter"], check=False)
        return True

    def session_open(self, session: str) -> bool:
        if self.registry.get(session).get("open"):
            return True
        tmux = shutil.which("tmux")
        return bool(tmux) and subprocess.run([tmux, "has-session", "-t", f"ccb-{session}"], capture_output=True).returncode == 0

    async def resume(self, cid: int, session: str, text: str, claude_session_id: str) -> None:
        rec = self.registry.get(session)
        cwd = rec.get("cwd", "")
        if not self.cfg.folder_allowed(cwd):
            await self.report(cid, "failed", "this session's folder is not on this machine's resume allowlist")
            return
        if self.session_open(session):
            await self.report(cid, "failed", "the session is open in a terminal; resuming it would fork it")
            return
        known_id = rec.get("claude_session_id", "")
        if not known_id or known_id != claude_session_id:
            await self.report(cid, "failed", "this machine does not know that Claude Code session id")
            return
        await self.report(cid, "with_agent", f"running headless on profile {profile_name(rec.get('config_dir'))}")
        claude = shutil.which(self.cfg.claude_bin) or self.cfg.claude_bin  # finds claude.exe / claude.cmd on Windows
        args = [claude, "-p", "--resume", known_id, "--output-format", "json", "--permission-prompts", "none"]
        config_dir = str(rec.get("config_dir", ""))
        if config_dir and not Path(config_dir).is_dir():
            await self.report(cid, "failed", f"this session's Claude profile folder is gone ({profile_name(config_dir)})")
            return
        env = resume_env(dict(os.environ), session, config_dir)
        extra: dict[str, Any] = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **extra
            )
            out, err = await asyncio.wait_for(proc.communicate(f"{BRIDGE_TAG}\n{text}".encode()), timeout=self.cfg.resume_timeout_seconds)
        except asyncio.TimeoutError:
            proc.kill()
            await self.report(cid, "failed", "timed out")
            return
        except OSError as e:
            await self.report(cid, "failed", f"could not start claude: {e}")
            return
        result, ok, denials = _parse_print_json(out.decode(errors="replace"))
        if not result and err:
            result = err.decode(errors="replace")[-2000:]
        note = f"\n\n[{denials} permission request(s) were denied]" if denials else ""
        self.emit(
            {
                "session": session,
                "kind": "resume_result",
                "text": clean(result, MAX_RESULT_CHARS) + note,
                "data": {"command_id": cid, "cwd": cwd, "profile": profile_name(config_dir)},
            }
        )
        await self.report(cid, "done" if ok and proc.returncode == 0 else "failed", "" if ok else "claude reported an error")

    # ------------------------------------------------------------- socket API
    def app(self, token: str | None = None) -> Starlette:
        """The local API. With a token (tcp transport) every request must carry it."""
        agent = self

        def session_of(value: str | None) -> str | None:
            return value if value and SESSION_NAME_RE.match(value) else None

        async def hook(request: Request):
            session = session_of(request.headers.get("x-ccb-session"))
            if not session or request.headers.get("x-ccb-headless") == "1":
                return JSONResponse({"ignored": True})
            try:
                payload = json.loads(await request.body() or b"{}")
            except ValueError:
                return JSONResponse({"error": "bad json"}, status_code=400)
            event = normalize_hook(payload, session)
            if not event:
                return JSONResponse({"ignored": True})
            config_dir = config_dir_of(request.headers.get(CONFIG_DIR_HEADER.lower()))
            if config_dir is None:
                return JSONResponse({"error": "bad config dir"}, status_code=400)
            profile = {"config_dir": config_dir, "profile": profile_name(config_dir)}
            data = event["data"]
            data["profile"] = profile["profile"]
            if event["kind"] == "session_start":
                agent.registry.update(session, exact=profile, cwd=data.get("cwd"), claude_session_id=data.get("claude_session_id"), open=True)
            elif event["kind"] == "session_end":
                agent.registry.update(session, open=False)
            elif data.get("claude_session_id"):
                agent.registry.update(session, exact=profile, claude_session_id=data.get("claude_session_id"), cwd=data.get("cwd"))
            agent.emit(event)
            return JSONResponse({"ok": True})

        async def hello(request: Request):
            body = json.loads(await request.body() or b"{}")
            session = session_of(body.get("session"))
            if not session:
                return JSONResponse({"error": "bad session"}, status_code=400)
            agent.channels[session] += 1
            agent.emit({"session": session, "kind": "channel_up", "data": {}})
            return JSONResponse({"ok": True, "permission_relay": agent.cfg.allow_permission_relay})

        async def bye(request: Request):
            body = json.loads(await request.body() or b"{}")
            session = session_of(body.get("session"))
            if session:
                agent.channels[session] = max(0, agent.channels[session] - 1)
                if agent.channels[session] == 0:
                    agent.emit({"session": session, "kind": "channel_down", "data": {}})
            return JSONResponse({"ok": True})

        async def next_item(request: Request):
            session = session_of(request.query_params.get("session"))
            if not session:
                return JSONResponse({"error": "bad session"}, status_code=400)
            wait = min(float(request.query_params.get("wait", 25)), 25)
            try:
                item = await asyncio.wait_for(agent.queues[session].get(), timeout=wait)
            except asyncio.TimeoutError:
                return JSONResponse({"item": None})
            agent.picked.add(int(item["command_id"]))
            return JSONResponse({"item": item})

        async def status(request: Request):
            body = json.loads(await request.body() or b"{}")
            st = body.get("status")
            if st not in ("sent", "delivered", "failed", "done"):
                return JSONResponse({"error": "bad status"}, status_code=400)
            await agent.report(int(body["command_id"]), st, str(body.get("detail", ""))[:500])
            return JSONResponse({"ok": True})

        async def permission_request(request: Request):
            body = json.loads(await request.body() or b"{}")
            session = session_of(body.get("session"))
            if not session or not agent.cfg.allow_permission_relay:
                return JSONResponse({"ignored": True})
            agent.emit(
                {
                    "session": session,
                    "kind": "permission_request",
                    "text": f"{body.get('tool_name', '')}: {body.get('description', '')}",
                    "data": {k: body.get(k, "") for k in ("request_id", "tool_name", "description", "input_preview")},
                }
            )
            return JSONResponse({"ok": True})

        middleware = [Middleware(_RequireToken, token=token)] if token else []
        return Starlette(
            middleware=middleware,
            routes=[
                Route("/hook", hook, methods=["POST"]),
                Route("/channel/hello", hello, methods=["POST"]),
                Route("/channel/bye", bye, methods=["POST"]),
                Route("/channel/next", next_item, methods=["GET"]),
                Route("/channel/status", status, methods=["POST"]),
                Route("/channel/permission_request", permission_request, methods=["POST"]),
            ]
        )


def config_dir_of(header: str | None) -> str | None:
    """The CLAUDE_CONFIG_DIR a hook sent: "" for the default folder, None if malformed."""
    if not header:
        return ""
    value = unquote(header)
    if len(value) > 1000 or "\x00" in value or not Path(value).is_absolute():
        return None
    return value


def resume_env(environ: dict[str, str], session: str, config_dir: str) -> dict[str, str]:
    """Environment for a headless resume: the session's own profile, never the agent's."""
    env = {**environ, "CCB_SESSION": session, "CCB_HEADLESS": "1"}
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)
    return env


class _RequireToken:
    """Refuse any local request that lacks the per-start token (tcp transport only)."""

    def __init__(self, app: Any, token: str):
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            got = dict(scope.get("headers") or []).get(TOKEN_HEADER.lower().encode(), b"")
            if not hmac.compare_digest(got, self.token):
                await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _parse_print_json(out: str) -> tuple[str, bool, int]:
    """Read `claude -p --output-format json`: (result text, ok, number of permission denials)."""
    try:
        data = json.loads(out.strip().splitlines()[-1]) if out.strip() else {}
    except ValueError:
        return out[-MAX_RESULT_CHARS:], False, 0
    if isinstance(data, list):  # some versions print the whole message list
        data = next((m for m in reversed(data) if isinstance(m, dict) and m.get("type") == "result"), {})
    result = str(data.get("result") or "")
    ok = not data.get("is_error", False)
    denials = len(data.get("permission_denials") or [])
    return result, ok, denials


def local_server(agent: Agent, cfg: AgentConfig) -> tuple[Any, dict[str, Any]]:
    """Build the local uvicorn server and the endpoint record that hooks and the channel read."""
    import uvicorn

    folder = cfg.state_dir
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        os.chmod(folder, 0o700)
    if cfg.transport == "unix":
        sock = cfg.socket
        sock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if sock.exists():
            sock.unlink()
        server = uvicorn.Server(uvicorn.Config(agent.app(), uds=str(sock), log_level="warning"))
        return server, {"transport": "unix", "socket": str(sock)}
    token = secrets.token_urlsafe(32)
    server = uvicorn.Server(uvicorn.Config(agent.app(token), host="127.0.0.1", port=cfg.local_port, log_level="warning"))
    return server, {"transport": "tcp", "host": "127.0.0.1", "port": cfg.local_port, "token": token}


async def run(cfg: AgentConfig) -> None:
    agent = Agent(cfg)
    server, endpoint = local_server(agent, cfg)
    write_endpoint(endpoint, cfg.state_dir)
    where = endpoint.get("socket") or f"127.0.0.1:{endpoint.get('port')}"
    log.info("agent %s listening on %s, hub %s", __version__, where, cfg.hub_url)
    await asyncio.gather(server.serve(), agent.sender(), agent.poller())


def setup_logging(log_file: str | None) -> None:
    """Log to stderr, or to a file when run without a console (Windows Task Scheduler)."""
    if log_file:
        path = expand(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        stream = open(path, "a", buffering=1, encoding="utf-8")  # noqa: SIM115 - lives as long as the process
        sys.stdout = sys.stderr = stream
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", stream=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description="claude-bridge agent")
    parser.add_argument("--config", default=str(default_state_dir() / "agent.toml"))
    parser.add_argument("--log-file", help="write logs here instead of the console")
    args = parser.parse_args()
    setup_logging(args.log_file)
    os.umask(0o077)  # the socket and every file the agent writes are owner-only
    asyncio.run(run(AgentConfig.load(expand(args.config))))


if __name__ == "__main__":
    main()
