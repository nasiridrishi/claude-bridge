"""claude-bridge hook. Claude Code runs it for SessionStart, SessionEnd, Stop,
StopFailure and Notification, with the hook's JSON on stdin. It forwards that JSON
to the local agent. It never blocks or fails a session: it always exits 0.

Sessions started with ccbridge-open carry their bridge name in CCB_SESSION. Any
other session, such as one in the Claude desktop app, is sent without a name and
the agent names it after its folder.

It also tells the agent which Claude Code config folder (CLAUDE_CONFIG_DIR) the
session runs under, so a resume uses the same profile, and whether the session has
Claude Code's session messaging inbox, so the agent knows it can pass instructions
to it without a bridge channel.

`ccbridge-setup hooks` adds it to the profile's settings.json.
"""

from __future__ import annotations

import os
import re
import sys
from urllib.parse import quote

from .local import CONFIG_DIR_HEADER, MESSAGING_HEADER, SESSION_HEADER, current_config_dir, request

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,39}$")


def headers_for(environ: dict[str, str]) -> dict[str, str] | None:
    """Headers for the agent, or None when this hook should stay quiet."""
    if environ.get("CCB_HEADLESS") == "1":
        return None  # the bridge's own headless runs report on their own
    headers: dict[str, str] = {}
    session = environ.get("CCB_SESSION", "")
    if NAME.match(session):
        headers[SESSION_HEADER] = session
    config_dir = current_config_dir(environ)
    if config_dir:
        headers[CONFIG_DIR_HEADER] = quote(config_dir)
    if environ.get("CLAUDE_CODE_MESSAGING_SOCKET"):
        headers[MESSAGING_HEADER] = "1"
    return headers


def main() -> None:
    headers = headers_for(dict(os.environ))
    if headers is None:
        sys.exit(0)
    try:
        body = sys.stdin.buffer.read(1024 * 1024)
        request("POST", "/hook", body, headers, timeout=1.0)
    except Exception:  # noqa: BLE001 - a hook must never break Claude Code
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
