"""Read the live state that Claude Code publishes for each running session.

Claude Code keeps one JSON file per session in <config>/sessions/<pid>.json. The
format is undocumented, so a status this module does not know becomes "unknown"
rather than a guess.
"""

import json
import os
import re
from pathlib import Path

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


def process_start(pid, proc=Path("/proc")):
    """Return the kernel's start time for a process, or None if it is gone."""
    try:
        stat = (proc / str(pid) / "stat").read_text(errors="replace")
    except OSError:
        return None
    # The command name is in parentheses and may contain spaces, so split after
    # it. Start time is field 22, and the first field after the name is field 3.
    fields = stat.rpartition(")")[2].split()
    return fields[19] if len(fields) > 19 else None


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


def read_sessions(config=None, proc=Path("/proc")):
    """Return the sessions whose process is still running."""
    directory = (config or config_dir()) / "sessions"
    try:
        paths = sorted(p for p in directory.iterdir() if PID_FILE.fullmatch(p.name))
    except FileNotFoundError:
        return []

    sessions = []
    for path in paths:
        record = _load(path)
        if record is None or record.get("kind") in SKIPPED_KINDS:
            continue
        session_id = _text(record.get("sessionId"))
        if session_id is None:
            continue

        pid = int(path.stem)
        started = process_start(pid, proc)
        recorded = _text(record.get("procStart"))
        # A different start time means the pid now belongs to another program.
        if started is None or (recorded is not None and recorded != started):
            continue

        state, reason = classify(record)
        since = record.get("statusUpdatedAt")
        sessions.append(
            Session(
                agent="claude",
                session_id=session_id,
                state=state,
                state_source="native",
                reason=reason,
                since_ms=since if type(since) is int and since >= 0 else None,
                pid=pid,
                cwd=_text(record.get("cwd")),
            )
        )
    return sessions
