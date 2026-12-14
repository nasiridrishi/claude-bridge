"""Hub state in SQLite: sessions, an append-only event log, commands and an audit log.

Readers page the event log with a cursor (the last event id they saw), so nothing is
marked read and a failed call loses nothing.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  machine TEXT NOT NULL,
  name TEXT NOT NULL,
  account TEXT NOT NULL DEFAULT '',
  profile TEXT NOT NULL DEFAULT '',
  origin TEXT NOT NULL DEFAULT '',
  messaging INTEGER NOT NULL DEFAULT 0,
  cwd TEXT NOT NULL DEFAULT '',
  claude_session_id TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'unknown',
  channel_connected INTEGER NOT NULL DEFAULT 0,
  watched INTEGER NOT NULL DEFAULT 0,
  bridge_turn_pending INTEGER NOT NULL DEFAULT 0,
  last_event_id INTEGER NOT NULL DEFAULT 0,
  last_event_kind TEXT NOT NULL DEFAULT '',
  updated_at REAL NOT NULL,
  PRIMARY KEY (machine, name)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  machine TEXT NOT NULL,
  session TEXT NOT NULL,
  kind TEXT NOT NULL,
  text TEXT NOT NULL DEFAULT '',
  data TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_session ON events (machine, session, id);
CREATE TABLE IF NOT EXISTS commands (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  machine TEXT NOT NULL,
  session TEXT NOT NULL,
  kind TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  updated_at REAL NOT NULL,
  after_event INTEGER NOT NULL DEFAULT 0,
  passed_after INTEGER
);
CREATE INDEX IF NOT EXISTS commands_machine_status ON commands (machine, status);
CREATE TABLE IF NOT EXISTS agents (
  machine TEXT PRIMARY KEY,
  account TEXT NOT NULL DEFAULT '',
  version TEXT NOT NULL DEFAULT '',
  last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  detail TEXT NOT NULL
);
"""

# Command statuses, in order.
QUEUED = "queued"          # waiting for the agent to pick it up
WITH_AGENT = "with_agent"  # the agent has it
SENT = "sent"              # the channel pushed it into the session
DELIVERED = "delivered"    # Claude called the ack tool
DONE = "done"              # resume finished
FAILED = "failed"
OPEN_STATUSES = (QUEUED, WITH_AGENT, SENT)

# Session columns added after the first release, with their definitions.
NEW_SESSION_COLUMNS = (
    ("profile", "TEXT NOT NULL DEFAULT ''"),
    ("origin", "TEXT NOT NULL DEFAULT ''"),  # "bridge" (ccbridge-open) or "auto" (named by folder)
    ("messaging", "INTEGER NOT NULL DEFAULT 0"),  # has Claude Code's session messaging inbox
    ("title", "TEXT NOT NULL DEFAULT ''"),  # the session's name in Claude Code (desktop app title)
)


# Command columns added after the first release.
NEW_COMMAND_COLUMNS = (
    # The last event id when the command was queued: its result is the session's first
    # finished turn after this.
    ("after_event", "INTEGER NOT NULL DEFAULT 0"),
    # The last event id when the agent first said it passed the command to the session.
    ("passed_after", "INTEGER"),
)


class Store:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)
            columns = {r["name"] for r in self._db.execute("PRAGMA table_info(sessions)")}
            for column, kind in NEW_SESSION_COLUMNS:  # databases made by older versions
                if column not in columns:
                    self._db.execute(f"ALTER TABLE sessions ADD COLUMN {column} {kind}")
            columns = {r["name"] for r in self._db.execute("PRAGMA table_info(commands)")}
            for column, kind in NEW_COMMAND_COLUMNS:
                if column not in columns:
                    self._db.execute(f"ALTER TABLE commands ADD COLUMN {column} {kind}")

    # -- helpers -------------------------------------------------------------
    def _q(self, sql: str, args: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _x(self, sql: str, args: tuple[Any, ...] = ()) -> int:
        with self._lock:
            cur = self._db.execute(sql, args)
            return cur.lastrowid or cur.rowcount

    # -- agents --------------------------------------------------------------
    def agent_seen(self, machine: str, account: str = "", version: str = "") -> None:
        self._x(
            "INSERT INTO agents (machine, account, version, last_seen) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(machine) DO UPDATE SET account=excluded.account, version=excluded.version, last_seen=excluded.last_seen",
            (machine, account, version, time.time()),
        )

    def agents(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT * FROM agents ORDER BY machine")]

    # -- sessions ------------------------------------------------------------
    def upsert_session(self, machine: str, name: str, **fields: Any) -> None:
        now = time.time()
        self._x(
            "INSERT INTO sessions (machine, name, updated_at) VALUES (?, ?, ?) ON CONFLICT(machine, name) DO NOTHING",
            (machine, name, now),
        )
        if fields:
            cols = ", ".join(f"{k} = ?" for k in fields)
            self._x(
                f"UPDATE sessions SET {cols}, updated_at = ? WHERE machine = ? AND name = ?",
                (*fields.values(), now, machine, name),
            )

    def session(self, machine: str, name: str) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM sessions WHERE machine = ? AND name = ?", (machine, name))
        return dict(rows[0]) if rows else None

    def sessions(self, machine: str | None = None) -> list[dict[str, Any]]:
        if machine:
            rows = self._q("SELECT * FROM sessions WHERE machine = ? ORDER BY updated_at DESC", (machine,))
        else:
            rows = self._q("SELECT * FROM sessions ORDER BY updated_at DESC")
        return [dict(r) for r in rows]

    # -- events --------------------------------------------------------------
    def add_event(self, machine: str, session: str, kind: str, text: str = "", data: dict[str, Any] | None = None) -> int:
        event_id = self._x(
            "INSERT INTO events (ts, machine, session, kind, text, data) VALUES (?, ?, ?, ?, ?, ?)",
            (time.time(), machine, session, kind, text, json.dumps(data or {})),
        )
        self._x(
            "UPDATE sessions SET last_event_id = ?, last_event_kind = ?, updated_at = ? WHERE machine = ? AND name = ?",
            (event_id, kind, time.time(), machine, session),
        )
        return event_id

    def events_after(self, cursor: int, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._q("SELECT * FROM events WHERE id > ? ORDER BY id LIMIT ?", (cursor, limit))
        return [_event(r) for r in rows]

    def latest_event(self, machine: str, session: str, kinds: tuple[str, ...]) -> dict[str, Any] | None:
        marks = ",".join("?" for _ in kinds)
        rows = self._q(
            f"SELECT * FROM events WHERE machine = ? AND session = ? AND kind IN ({marks}) ORDER BY id DESC LIMIT 1",
            (machine, session, *kinds),
        )
        return _event(rows[0]) if rows else None

    def reply_event(
        self, machine: str, session: str, after: int, kinds: tuple[str, ...], command_id: int, untagged_after: int | None
    ) -> dict[str, Any] | None:
        """A command's reply: the first event after `after` whose agent names the command
        among those the turn took in. An event without that list (an older agent, or one
        that couldn't read the transcript) counts only after event `untagged_after`."""
        marks = ",".join("?" for _ in kinds)
        rows = self._q(
            f"SELECT * FROM events WHERE machine = ? AND session = ? AND id > ? AND kind IN ({marks}) ORDER BY id LIMIT 500",
            (machine, session, after, *kinds),
        )
        for row in rows:
            event = _event(row)
            commands = event["data"].get("commands")
            if commands is None:
                if untagged_after is not None and event["id"] > untagged_after:
                    return event
            elif command_id in commands:
                return event
        return None

    def last_event_id(self) -> int:
        rows = self._q("SELECT COALESCE(MAX(id), 0) AS m FROM events")
        return int(rows[0]["m"])

    # -- commands ------------------------------------------------------------
    def add_command(self, machine: str, session: str, kind: str, payload: dict[str, Any]) -> int:
        now = time.time()
        return self._x(
            "INSERT INTO commands (ts, machine, session, kind, payload, status, updated_at, after_event) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (now, machine, session, kind, json.dumps(payload), QUEUED, now, self.last_event_id()),
        )

    def take_commands(self, machine: str, limit: int = 20) -> list[dict[str, Any]]:
        """Hand queued commands to the agent. Commands it held for over 2 minutes
        without a report (agent restarted) are handed out again."""
        stale = time.time() - 120
        rows = self._q(
            "SELECT * FROM commands WHERE machine = ? AND (status = ? OR (status = ? AND updated_at < ?)) ORDER BY id LIMIT ?",
            (machine, QUEUED, WITH_AGENT, stale, limit),
        )
        out = []
        for r in rows:
            self.set_command_status(r["id"], WITH_AGENT)
            out.append(_command(r))
        return out

    def mark_passed_on(self, command_id: int) -> None:
        self._x("UPDATE commands SET passed_after = ? WHERE id = ? AND passed_after IS NULL", (self.last_event_id(), command_id))

    def set_command_status(self, command_id: int, status: str, detail: str = "") -> None:
        self._x(
            "UPDATE commands SET status = ?, detail = ?, updated_at = ? WHERE id = ?",
            (status, detail, time.time(), command_id),
        )

    def command(self, command_id: int) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM commands WHERE id = ?", (command_id,))
        return _command(rows[0]) if rows else None

    # -- audit ---------------------------------------------------------------
    def audit(self, actor: str, action: str, detail: dict[str, Any]) -> None:
        self._x(
            "INSERT INTO audit (ts, actor, action, detail) VALUES (?, ?, ?, ?)",
            (time.time(), actor, action, json.dumps(detail)[:2000]),
        )

    def audit_rows(self, limit: int = 100) -> list[dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))]


def _event(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    d["data"] = json.loads(d["data"] or "{}")
    return d


def _command(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    d["payload"] = json.loads(d["payload"])
    return d
