"""claude-bridge hook. Claude Code runs it for SessionStart, SessionEnd, Stop,
StopFailure and Notification, with the hook's JSON on stdin. It forwards that JSON
to the local agent. It never blocks or fails a session: it always exits 0.

`ccbridge-setup hooks` adds it to ~/.claude/settings.json.
"""

from __future__ import annotations

import os
import re
import sys

from .local import request

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,39}$")


def main() -> None:
    session = os.environ.get("CCB_SESSION", "")
    if not NAME.match(session) or os.environ.get("CCB_HEADLESS") == "1":
        sys.exit(0)  # only sessions started with ccbridge-open; headless resumes report on their own
    try:
        body = sys.stdin.buffer.read(1024 * 1024)
        request("POST", "/hook", body, {"X-CCB-Session": session}, timeout=1.0)
    except Exception:  # noqa: BLE001 - a hook must never break Claude Code
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
