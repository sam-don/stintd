"""What each agent's running sessions are doing right now.

Nothing here writes to an agent's files, and every format is undocumented, so each
reader was built from what running agents were seen to do. See docs/design.md.
"""

import base64
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from stintd import claude_state
from stintd.antigravity import Antigravity
from stintd.grok import DATABASE, USAGE, Grok
from stintd.opencode import NAME, OpenCode
from stintd.sender import _NoRedirects
from stintd.session import Session
from stintd.transcript import as_dict, as_text, read_only
from stintd.wire import fields, message, whole

PROC = Path("/proc")
MILLISECOND = 1_000_000


def lock_holders(proc=PROC):
    """Return {inode: [(kind, pid, first byte)]} for every file lock now held."""
    found = {}
    for line in (proc / "locks").read_text().splitlines():
        parts = line.split()
        # A line with "->" is a program waiting for the lock, not holding it.
        if len(parts) == 8 and parts[1] != "->":
            found.setdefault(int(parts[5].rpartition(":")[2]), []).append((parts[1], int(parts[4]), parts[6]))
    return found


def _holder(path, locks):
    """The process that holds a lock file, or None."""
    try:
        held = locks.get(os.stat(path).st_ino, [])
    except OSError:
        return None
    return next((pid for kind, pid, _ in held if kind == "FLOCK"), None)


def _modified_ms(path):
    try:
        return os.stat(path).st_mtime_ns // MILLISECOND
    except OSError:
        return None


# Antigravity. It locks presence/<id>.lock while a conversation is open, and keeps the
# status of each step in the conversation's database.

ASKED, REPLIED = 14, 15
DONE, CANCELED, ERROR, WAITING, INTERRUPTED = 3, 6, 7, 9, 12
# A reply is saved a moment before the tools it asks for.
SETTLED_MS = 1000


def _stamp_ms(data):
    parts = fields(data)
    return whole(parts, 1) * 1000 + whole(parts, 2) // MILLISECOND


def _antigravity_state(steps, now_ms):
    """steps: (kind, status, metadata) in order. Return (state, reason, since)."""
    if not steps:
        return "idle", None, None
    parsed = [(kind, status, fields(data or b"")) for kind, status, data in steps]
    for kind, status, about in parsed:
        if status == WAITING:
            tool = message(fields(message(about, 4)), 2)
            changes = [fields(c) for c in fields(message(about, 26)).get(1, []) if isinstance(c, bytes)]
            asked = [_stamp_ms(message(c, 2)) for c in changes if whole(c, 1) == WAITING]
            since = asked[-1] if asked else _stamp_ms(message(about, 1)) or None
            return "blocked", "question" if tool == b"ask_question" else "permission", since
    kind, status, about = parsed[-1]
    ended = _stamp_ms(message(about, 8)) or None
    if status in (CANCELED, INTERRUPTED):
        return "idle", None, ended
    if kind == REPLIED and status == ERROR:
        return "error", None, ended
    if kind == REPLIED and status == DONE and (ended is None or now_ms - ended >= SETTLED_MS):
        return "idle", None, ended
    began = [_stamp_ms(message(about, 1)) for kind, _, about in parsed if kind == ASKED]
    return "working", None, (began[-1] if began else 0) or None


def antigravity(home=None, proc=PROC, now_ms=None):
    source = Antigravity(home)
    folder = source.root.parent
    now_ms = time.time_ns() // MILLISECOND if now_ms is None else now_ms
    locks, sessions = lock_holders(proc), []
    for lock in sorted((folder / "presence").glob("*.lock")):
        pid = _holder(lock, locks)
        if pid is None or next(source.root.glob(f"*/.system_generated/subagents/{lock.stem}.json"), None):
            continue
        state, reason, since, cwd = "unknown", None, None, None
        try:
            with read_only(folder / "conversations" / f"{lock.stem}.db") as db:
                # Everything since the last question.
                steps = db.execute(
                    "SELECT step_type, status, metadata FROM steps WHERE idx >= "
                    "(SELECT coalesce(max(idx), 0) FROM steps WHERE step_type = ?) ORDER BY idx", (ASKED,)
                ).fetchall()
                about = db.execute("SELECT data FROM trajectory_metadata_blob").fetchone()
            state, reason, since = _antigravity_state(steps, now_ms)
            address = message(fields(about[0] or b""), 7).decode(errors="replace") if about else ""
            cwd = unquote(urlsplit(address).path) or None if address.startswith("file:") else None
        except (sqlite3.Error, ValueError, TypeError):
            # Open, but not in a form this module knows.
            pass
        sessions.append(Session("antigravity", lock.stem, state, "native", reason, since, pid, cwd))
    return sessions


# Grok. It locks session-writers/<id>.lock while a session is open, and keeps a file
# called grok-started-run in the session's folder during a turn.

STARTED = "grok-started-run"


def _grok_asks(folder):
    """Whether the tool that Grok is waiting for is a question to the user."""
    with read_only(folder / DATABASE) as db:

        def blob(name):
            row = db.execute("SELECT value FROM cursorDiskKV WHERE key = ?", (f"agentKv:blob:{name}",)).fetchone()
            value = row[0] if row else b""
            return value.encode() if isinstance(value, str) else value or b""

        row = db.execute("SELECT value FROM ItemTable WHERE key = 'agentHost:sessionManifest'").fetchone()
        root = as_text(as_dict(json.loads(row[0])).get("latestRootBlobIdHex")) if row else None
        for pending in fields(blob(root)).get(4, []) if root else []:
            parts = as_dict(json.loads(pending)).get("content")
            if isinstance(parts, list) and any(as_dict(p).get("toolName") == "AskQuestion" for p in parts):
                return True
    return False


def grok(home=None, proc=PROC):
    root = Grok(home).root
    locks, sessions = lock_holders(proc), []
    for lock in sorted((root.parent / "session-writers").glob("*.lock")):
        pid = _holder(lock, locks)
        if pid is None:
            continue
        folder = root / lock.stem
        state, reason, since = "idle", None, _modified_ms(folder / USAGE)
        started = _modified_ms(folder / STARTED)
        if started is not None:
            state, since = "working", started
            try:
                if _grok_asks(folder):
                    # When it was asked is not written down.
                    state, reason, since = "blocked", "question", None
            except (sqlite3.Error, ValueError, TypeError, RecursionError):
                pass
        cwd = None
        try:
            paths = as_dict(json.loads((folder / "meta.json").read_bytes())).get("workspacePaths")
            cwd = as_text(paths[0]) if isinstance(paths, list) and paths else None
        except (OSError, ValueError, RecursionError):
            pass
        sessions.append(Session("grok", lock.stem, state, "native", reason, since, pid, cwd))
    return sessions


# OpenCode. Its database says which sessions are busy. Only its own server knows whether
# one waits for the user.

# The byte of the -shm file that SQLite keeps locked in every program that has the
# database open.
OPEN_BYTE = "128"
MAX_ANSWER = 1024 * 1024
TIMEOUT_SECONDS = 1
# A local server must be asked directly, whatever proxy the environment names.
_opener = urllib.request.build_opener(_NoRedirects, urllib.request.ProxyHandler({}))


class _Server:
    """OpenCode's background server, asked the way OpenCode's own command asks it."""

    def __init__(self, record):
        self.pid = record.get("pid")
        self.url = as_text(record.get("url")) or ""
        parts = urlsplit(self.url)
        # Its password must never leave this computer.
        if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("not a local server")
        password = f"opencode:{as_text(record.get('password')) or ''}".encode()
        self.headers = {"Authorization": "Basic " + base64.b64encode(password).decode()}

    def get(self, path):
        request = urllib.request.Request(self.url.rstrip("/") + path, headers=self.headers)
        try:
            with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
                return as_dict(json.loads(response.read(MAX_ANSWER))).get("data")
        except urllib.error.HTTPError as error:
            error.close()
            raise


def _command(pid, proc):
    try:
        return (proc / str(pid) / "comm").read_text().strip()
    except OSError:
        return ""


def _root_of(session_id, parents):
    seen = set()
    while parents.get(session_id) and session_id not in seen:
        seen.add(session_id)
        session_id = parents[session_id]
    return session_id


def opencode(root=None, proc=PROC, state_home=None):
    path = OpenCode(root).root / NAME
    try:
        locks = lock_holders(proc).get(os.stat(f"{path}-shm").st_ino, [])
    except FileNotFoundError:
        return []
    running = {pid for _, pid, first in locks if first == OPEN_BYTE and _command(pid, proc).startswith("opencode")}
    if not running:
        # A session that was busy when OpenCode was killed still says so.
        return []
    with read_only(path) as db:
        rows = {row[0]: row for row in db.execute("SELECT id, parent_id, directory, time_busy, time_idle FROM session_v2")}
    busy = {i for i, row in rows.items() if row[3] and row[3] > (row[4] or 0)}
    if not busy:
        return []

    state_home = Path(state_home or os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    server, active, waiting = None, None, {}
    try:
        server = _Server(as_dict(json.loads((state_home / "opencode" / "service.json").read_bytes())))
        if server.pid in running:
            active = set(as_dict(server.get("/api/session/active")))
            for session_id in sorted(busy & active):
                for kind, reason in (("permission", "permission"), ("form", "question")):
                    if server.get(f"/api/session/{quote(session_id, safe='')}/{kind}"):
                        waiting.setdefault(session_id, reason)
    except (OSError, ValueError, RecursionError):
        # Without the server, a session that waits looks like one that works.
        pass
    if active is not None and running == {server.pid}:
        busy &= active

    parents = {i: row[1] for i, row in rows.items()}
    asked = {_root_of(i, parents): reason for i, reason in waiting.items()}
    sessions = []
    for session_id in sorted({_root_of(i, parents) for i in busy} & rows.keys()):
        _, _, cwd, began, _ = rows[session_id]
        reason = asked.get(session_id)
        # When it was asked is not known.
        sessions.append(Session("opencode", session_id, "blocked" if reason else "working", "native", reason,
                                None if reason else began, server.pid if active and session_id in active else None,
                                as_text(cwd)))
    return sessions


READERS = {"claude": claude_state.read_sessions, "antigravity": antigravity, "grok": grok, "opencode": opencode}


def read_all(readers=None):
    """Return (sessions, problems). An agent that cannot be read does not hide the others."""
    sessions, problems = [], []
    for agent, read in (readers or READERS).items():
        try:
            sessions += read()
        except (OSError, ValueError, sqlite3.Error) as error:
            problems.append(f"cannot read {agent} sessions: {error}")
    return sessions, problems
