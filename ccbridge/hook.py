"""claude-bridge hook. Claude Code runs it for SessionStart, SessionEnd, Stop,
StopFailure and Notification, with the hook's JSON on stdin. It forwards that JSON
to the local agent. It never blocks or fails a session: it always exits 0.

It also tells the agent which Claude Code config folder (CLAUDE_CONFIG_DIR) the
session runs under, so a resume uses the same profile.

`ccbridge-setup hooks` adds it to the profile's settings.json.
"""

from __future__ import annotations

import os
import re
import sys
from urllib.parse import quote

from .local import CONFIG_DIR_HEADER, current_config_dir, request

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,39}$")


def main() -> None:
    session = os.environ.get("CCB_SESSION", "")
    if not NAME.match(session) or os.environ.get("CCB_HEADLESS") == "1":
        sys.exit(0)  # only sessions started with ccbridge-open; headless resumes report on their own
    try:
        body = sys.stdin.buffer.read(1024 * 1024)
        headers = {"X-CCB-Session": session}
        config_dir = current_config_dir()
        if config_dir:
            headers[CONFIG_DIR_HEADER] = quote(config_dir)
        request("POST", "/hook", body, headers, timeout=1.0)
    except Exception:  # noqa: BLE001 - a hook must never break Claude Code
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
