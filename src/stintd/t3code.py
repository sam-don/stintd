"""Which agent sessions T3 Code runs, and what they are doing.

T3 Code keeps its threads in an SQLite database and names the native session of each
one, so nothing has to be guessed from folders. The format is undocumented. It was read
from version 0.1.18, and a word this module does not know becomes "unknown".

This only reads. It knows nothing about stintd's store or the other orchestrators, so it
can become a plugin later.
"""

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from stintd.platforms import processes
from stintd.processes import MARGIN_MS, PROC, process_start, started_ms
from stintd.session import Session
from stintd.source import home_dir
from stintd.transcript import as_dict, as_text, parse_time, read_only

NAME = "t3code"
DATABASE = "statev2.sqlite"
# What the running server writes down about itself on every system, and removes when it stops.
RUNNING = "server-runtime.json"
# Which processes each server has started. T3 Code writes this on Linux only.
PROCESSES = "provider-processes"
# T3 Code sets this for every agent it starts.
VARIABLE = "T3CODE_THREAD_ID"
# What T3 Code calls each agent that stintd can read. It still calls Grok Build "cursor".
AGENTS = {"claudeAgent": "claude", "antigravity": "antigravity", "cursor": "grok", "opencode": "opencode",
          "codex": "codex", "githubCopilot": "copilot-cli"}
TABLE = "orchestration_v2_projection_"
OPEN = ("starting", "ready", "running", "waiting", "error")
WORKING = ("preparing", "starting", "running")
ENDED = ("completed", "interrupted", "cancelled", "rolled_back")
REASONS = {"user_input": "question", "mcp-elicitation": "question", "command": "permission", "file-read": "permission",
           "file-change": "permission", "permission": "permission"}
MILLISECOND = 1_000_000


def state_dir(environ=os.environ):
    home = (environ.get("T3CODE_HOME") or "").strip()
    return Path(home or home_dir(environ) / ".t3") / "userdata"


def antigravity_dir(environ=os.environ):
    """The folder in which T3 Code keeps a data folder for each of its Antigravity instances."""
    return state_dir(environ) / "providers" / "antigravity"


@dataclass(frozen=True)
class Server:
    """The running T3 Code servers that own this folder."""

    # Every process known to belong to them, the servers included.
    pids: frozenset = frozenset()
    pid: int | None = None
    started_ms: int = 0


def _server_by_time(directory, proc):
    """The server, where T3 Code does not write down which processes are its own.

    Then only the server is known to belong to it. What it started is found from the parents, or from VARIABLE.
    """
    try:
        about = as_dict(json.loads((directory / RUNNING).read_bytes()))
    except (OSError, ValueError, RecursionError):
        return None
    pid = about.get("pid")
    # Asked once, because another program can get the number in between.
    began = started_ms(pid, proc) if type(pid) is int else 0
    written = parse_time(about.get("startedAt")) // MILLISECOND
    # After a crash or a restart of the computer, a program that has the number now has started later.
    return Server(frozenset({pid}), pid, began) if began and written and began <= written + MARGIN_MS else None


def server(directory=None, proc=PROC):
    """The server that is running now, or None. A record left by a crash does not count."""
    directory = directory or state_dir()
    if not processes(proc).start_is_recorded:
        return _server_by_time(directory, proc)
    try:
        boot = processes(proc).boot_id()
        paths = sorted((directory / PROCESSES).glob("*.json"))
    except OSError:
        return None

    def runs(about):
        about = as_dict(about)
        pid = about.get("pid")
        start = process_start(pid, proc) if type(pid) is int else None
        # A pid is used again, so the start time and the boot must match too.
        return pid if start and about.get("startTime") == f"{boot}:{start}" else None

    owners, pids = set(), set()
    for path in paths:
        try:
            record = as_dict(json.loads(path.read_bytes()))
        except (OSError, ValueError, RecursionError):
            continue
        owner = runs(record.get("owner"))
        if owner:
            owners.add(owner)
            children = record.get("processes")
            pids |= {runs(child) for child in children} if isinstance(children, list) else set()
    # One that ended just now has no start time.
    began = {pid: start for pid in owners if (start := started_ms(pid, proc))}
    if not began:
        return None
    first = min(began, key=began.get)
    return Server(frozenset(pids | began.keys()) - {None}, first, began[first])


def _rows(db, sql):
    """The rows, or None when this version of T3 Code has no such table or column."""
    try:
        return db.execute(sql).fetchall()
    except sqlite3.OperationalError as error:
        if "no such" in str(error):
            return None
        raise


def _field(name):
    """One value of the JSON that every table keeps beside its columns."""
    return f"CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.{name}') END"


def _threads(db):
    """[(provider thread, T3 thread, provider session, agent, native session)]"""
    rows = _rows(db, f"""
        SELECT provider_thread_id, thread_id, provider_session_id, {_field('driver')},
               {_field('nativeThreadRef.nativeId')}, {_field('nativeThreadRef.strength')}
        FROM {TABLE}provider_threads ORDER BY updated_at, provider_thread_id
    """)
    # A weak reference may not be the agent's own id.
    return [(thread, app, session, AGENTS[driver], native) for thread, app, session, driver, native, strength in rows or []
            if driver in AGENTS and as_text(native) and strength in ("strong", None)]


def _milliseconds(value):
    return parse_time(value) // MILLISECOND or None


def _waiting(requests, helpers, began_ms):
    """{(T3 thread, provider session or None): (kind, since)} for the newest request of each."""
    found = {}
    for app, kind, created, session in requests:
        since = _milliseconds(created)
        if since is not None and since < began_ms:
            # Asked by a server that is gone, so nobody waits for the answer.
            continue
        seen = set()
        while app in helpers and app not in seen:
            seen.add(app)
            app = helpers[app]
        found[app, session] = kind, since
    return found


def _state(session, asked, run, complete, began_ms):
    """Return (state, reason, since)."""
    if asked:
        kind, since = asked
        return "blocked", REASONS.get(kind, "other"), since
    if session == "error":
        return "error", None, None
    if run is None:
        return ("idle" if complete and session == "ready" else "unknown"), None, None
    status, requested, started, ended = run
    if status in WORKING:
        since = _milliseconds(started) or _milliseconds(requested)
        # Without the requests, a run that waits looks like one that works.
        known = complete and (since is None or since >= began_ms)
        return ("working", None, since) if known else ("unknown", None, None)
    if status == "failed":
        return "error", None, _milliseconds(ended)
    if status in ENDED:
        return "idle", None, _milliseconds(ended)
    return "unknown", None, None


def _open(db, threads, latest, running):
    """The sessions that a server has open. `latest` is None when the runs cannot be read."""
    opened = {row[0]: row[1:] for row in _rows(
        db, f"SELECT provider_session_id, status, {_field('cwd')} FROM {TABLE}provider_sessions") or []}
    gone = {row[0] for row in _rows(db, f"SELECT thread_id FROM {TABLE}threads WHERE deleted_at IS NOT NULL") or []}
    # An agent's own subagents belong to the session that started them.
    native_helpers = f"FROM {TABLE}subagents WHERE origin = 'provider_native'"
    hidden = {row[0] for row in _rows(db, f"SELECT provider_thread_id {native_helpers}") or []}
    helpers = dict(_rows(db, f"SELECT child_thread_id, thread_id {native_helpers} AND child_thread_id IS NOT NULL") or [])
    current = dict(_rows(db, f"SELECT thread_id, active_provider_thread_id FROM {TABLE}threads") or [])
    requests = _rows(db, f"""
        SELECT thread_id, kind, created_at, {_field('responseCapability.providerSessionId')}
        FROM {TABLE}runtime_requests WHERE status = 'pending'
          AND coalesce({_field('responseCapability.type')}, '') != 'not_resumable'
        ORDER BY created_at
    """)
    waiting = _waiting(requests or [], helpers, running.started_ms)
    complete = latest is not None and requests is not None
    found = {}
    for thread, app, session, agent, native in threads:
        status, cwd = opened.get(session, (None, None))
        if status not in OPEN or app in gone or thread in hidden:
            continue
        # Several threads can share a provider session, so the thread must match too.
        asked = [waiting.get((app, session)), waiting.get((app, None)) if current.get(app) == thread else None]
        asked = max(filter(None, asked), key=lambda request: request[1] or 0, default=None)
        state, reason, since = _state(status, asked, (latest or {}).get(thread), complete, running.started_ms)
        found[agent, native] = Session(agent, native, state, NAME, reason, since, running.pid, as_text(cwd), orchestrator=NAME)
    return [found[key] for key in sorted(found)]


def read(directory=None, running=None):
    """Every session T3 Code has run, and the ones that a running server has open.

    The first is {(agent, session id): when its last turn here began, in milliseconds, or 0}.
    Both come from one moment, so a session that is open is always in the first too.
    """
    path = (directory or state_dir()) / DATABASE
    if not path.is_file():
        return {}, []
    with read_only(path) as db:
        threads = _threads(db)
        runs = _rows(db, f"""
            SELECT provider_thread_id, status, requested_at, {_field('startedAt')}, completed_at
            FROM {TABLE}runs WHERE status != 'queued' ORDER BY ordinal
        """)
        latest = None if runs is None else {row[0]: row[1:] for row in runs}
        ran = {}
        for thread, _, _, agent, native in threads:
            _, requested, started, _ = (latest or {}).get(thread, (None,) * 4)
            ran[agent, native] = max(ran.get((agent, native), 0), _milliseconds(started) or _milliseconds(requested) or 0)
        return ran, _open(db, threads, latest, running) if running else []
