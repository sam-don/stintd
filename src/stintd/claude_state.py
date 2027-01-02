"""Read the live state that Claude Code publishes for each running session.

Claude Code keeps one JSON file per session in <config>/sessions/<pid>.json. The
format is undocumented, so a status this module does not know becomes "unknown"
rather than a guess.
"""

import json
import os
import re
from pathlib import Path

from stintd.platforms import PROC, processes
from stintd.processes import ran_at
from stintd.session import Session

MAX_FILE_BYTES = 256 * 1024
PID_FILE = re.compile(r"[0-9]{1,10}\.json")
# Claude's own helper processes, not sessions a person is running.
SKIPPED_KINDS = {"daemon", "daemon-worker"}

# This table comes from omarchy-claude-sessions. See THIRD_PARTY.md.
REASONS = {
    "permission prompt": "permission",
    "sandbox request": "permission",
    "worker request": "permission",
    "goal proposal": "approval",
    "input needed": "question",
    "dialog open": "dialog",
}


def config_dir(environ=os.environ):
    return Path(environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _text(value):
    return value if isinstance(value, str) and value else None


def classify(record):
    """Return (state, reason) for one session record."""
    status = record.get("status")
    if status == "busy":
        return "working", None
    if status == "waiting":
        waiting_for = record.get("waitingFor")
        return "blocked", REASONS.get(waiting_for, "other") if _text(waiting_for) else "other"
    if status == "shell":
        # The model has stopped, but a command it started is still running.
        return "idle", "background"
    if status == "idle":
        return "idle", None
    return "unknown", None


def _load(path):
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
        record = json.loads(raw) if len(raw) <= MAX_FILE_BYTES else None
    except (OSError, ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def _runs(pid, record, proc):
    """Whether the process that wrote a record still runs, or None if it is not known."""
    system, recorded = processes(proc), _text(record.get("procStart"))
    if recorded is None and system.start_is_recorded:
        return system.start(pid) is not None
    # A different start time means the pid now belongs to another program.
    same = system.same_start(pid, recorded) if recorded else None
    if same is None:
        began = record.get("startedAt")
        same = ran_at(pid, began, proc) if type(began) is int and began > 0 else None
    return False if same is None and system.start(pid) is None else same


def read_session(path, proc=PROC, unclear=None):
    """The session in one <pid>.json, or None if its process has ended.

    If nothing says whether it has ended, it is None too, and the path is added to the list `unclear`.
    """
    record = _load(path)
    if record is None or record.get("kind") in SKIPPED_KINDS:
        return None
    session_id = _text(record.get("sessionId"))
    if session_id is None:
        return None

    pid = int(path.stem)
    runs = _runs(pid, record, proc)
    if runs is None and unclear is not None:
        unclear.append(path)
    if not runs:
        return None

    state, reason = classify(record)
    since = record.get("statusUpdatedAt")
    return Session(
        agent="claude",
        session_id=session_id,
        state=state,
        state_source="native",
        reason=reason,
        since_ms=since if type(since) is int and since >= 0 else None,
        pid=pid,
        cwd=_text(record.get("cwd")),
    )


def read_sessions(config=None, proc=PROC, unclear=None):
    """Return the sessions whose process is still running. See read_session() for `unclear`."""
    directory = (config or config_dir()) / "sessions"
    try:
        paths = sorted(p for p in directory.iterdir() if PID_FILE.fullmatch(p.name))
    except FileNotFoundError:
        return []
    return [session for path in paths if (session := read_session(path, proc, unclear))]
