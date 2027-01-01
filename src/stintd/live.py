"""What each agent's running sessions are doing right now.

Nothing here writes to an agent's files, and every format is undocumented, so each
reader was built from what running agents were seen to do. See docs/design.md.

Each source calls its own reader in live(). They are here, and not beside the source, because
they share how to read locks and processes.
"""

import base64
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from stintd import claude_state, grok_app, hook, orchestrator, t3code
from stintd.sources import default_sources, is_dir
from stintd.antigravity import Antigravity, AntigravityAcp, AntigravityApp
from stintd.codex import BEGAN, LOCKS, THREAD, Codex, client_of, helper_of, session_of
from stintd.copilot import CLIENTS as COPILOT_CLIENTS
from stintd.copilot import CopilotCli, workspace
from stintd.grok import DATABASE, USAGE, Grok
from stintd.grok_sdk import GrokSdk, database, load
from stintd.opencode import NAME, OpenCode
from stintd.processes import PROC, arguments, command, process_start, started_ms
from stintd.sender import _NoRedirects
from stintd.session import Session
from stintd.transcript import as_count, as_dict, as_text, parse_time, read_only
from stintd.wire import fields, message, whole

MILLISECOND = 1_000_000


def claude(config=None, proc=PROC):
    return claude_state.read_sessions(config, proc)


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


# The byte of the -shm file that SQLite keeps locked in every program that has the
# database open.
OPEN_BYTE = "128"


def _programs(path, proc, names):
    """The processes with one of these names that have an SQLite database open."""
    try:
        locks = lock_holders(proc).get(os.stat(f"{path}-shm").st_ino, [])
    except FileNotFoundError:
        return set()
    return {pid for _, pid, first in locks if first == OPEN_BYTE and command(pid, proc).startswith(names)}


def _root_of(session_id, parents):
    """The session at the top of a chain of subagents."""
    seen = set()
    while parents.get(session_id) and session_id not in seen:
        seen.add(session_id)
        session_id = parents[session_id]
    return session_id


def _modified_ms(path):
    try:
        return os.stat(path).st_mtime_ns // MILLISECOND
    except OSError:
        return None


# Antigravity, both the CLI and the app. It locks presence/<id>.lock while a conversation is open, and keeps the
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


def antigravity(home=None, proc=PROC, now_ms=None, kind=Antigravity):
    source = kind(home)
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
        sessions.append(Session("antigravity", lock.stem, state, "native", reason, since, pid, cwd,
                                client=source.client))
    return sessions


def antigravity_app(home=None, proc=PROC, now_ms=None):
    return antigravity(home, proc, now_ms, AntigravityApp)


# The Grok CLI. It locks session-writers/<id>.lock while a session is open, and keeps a file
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
        sessions.append(Session("grok", lock.stem, state, "native", reason, since, pid, cwd, client="cli"))
    return sessions


# The Grok Build app. Its database says how far the last turn of each session is.

def grok_build(home=None, proc=PROC):
    path = grok_app.GrokApp(home).root / grok_app.NAME
    running = _programs(path, proc, ("cursor", "grok"))
    if not running:
        return []
    # A turn from before the app started was cut off by a crash.
    began = min(started_ms(pid, proc) for pid in running)
    turns, parents, folders = {}, {}, {}
    with read_only(path) as db:
        for session_id, about, headers, _ in grok_app.descriptions(db):
            parents[session_id] = as_text(as_dict(about.get("subagentInfo")).get("parentComposerId"))
            last = [n for n, h in enumerate(headers) if h.get("type") == 1][-1:]
            # Every message of a turn in progress is newer than the app.
            if last and (as_count(headers[-1].get("startedAtMs")) or began) >= began:
                found = grok_app.read_turns(db, session_id, grok_app._Session(), about, headers[last[0]:])
                if found and found[0].outcome is None and found[0].start_ns >= began * MILLISECOND:
                    turns[session_id] = found[0]
        for session_id in turns:
            row = db.execute("SELECT value FROM composerHeaders WHERE composerId = ?", (_root_of(session_id, parents),)).fetchone()
            about = as_dict(json.loads(row[0])) if row and row[0] else {}
            folders[session_id] = as_text(as_dict(as_dict(about.get("workspaceIdentifier")).get("uri")).get("fsPath"))
    sessions = {}
    # Those that wait come last, so a subagent that asks blocks its session.
    for session_id, turn in sorted(turns.items(), key=lambda item: item[1].waits is not None):
        root = _root_of(session_id, parents)
        state, reason, since = "working", None, turns.get(root, turn).start_ns
        if turn.waits:
            name, since = turn.waits
            state, reason = "blocked", "question" if name == grok_app.QUESTION else "permission"
        sessions[root] = Session("grok", root, state, "native", reason, since // MILLISECOND or None, min(running),
                                 folders[session_id], client="app")
    return [sessions[i] for i in sorted(sessions)]


# OpenCode. Its database says which sessions are busy. Only its own server knows whether
# one waits for the user.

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


def opencode(root=None, proc=PROC, state_home=None):
    path = OpenCode(root).root / NAME
    running = _programs(path, proc, ("opencode",))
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


# Grok Build's SDK. Its index has the status of each run and the process that runs it. While an agent is
# open, that process also has the database with its messages open.

SDK_STATES = {"FINISHED": "idle", "CANCELLED": "idle", "EXPIRED": "idle", "ERROR": "error"}


def _sdk_owner(run_id, about, resume, proc):
    """The process of a run, or None if it is gone."""
    owners = [as_dict(load(about).get("localRunOwner")), as_dict(load(resume).get("owner"))]
    owner = next((o for o in owners if o.get("runId") == run_id), {})
    pid, ticks = as_count(owner.get("pid")), owner.get("startTimeTicks")
    start = process_start(pid, proc) if pid else None
    # A pid is used again, so the start time must match too. The SDK only leaves it out if it cannot read it.
    return pid if start is not None and (ticks is None or type(ticks) is int and ticks == int(start)) else None


def grok_sdk(home=None, proc=PROC):
    sessions, locks = [], None
    for path in GrokSdk(home).find():
        try:
            with read_only(path, keep_index=True) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
                if not columns:
                    # The SDK made the file just now.
                    continue
                # Older versions do not have it.
                resume = "r.resume" if "resume" in columns else "NULL"
                rows = db.execute(f"""
                    SELECT a.agent_id, a.workspace_ref, a.metadata_json, r.run_id, r.status, r.started_at, r.updated_at, {resume}
                    FROM agents a JOIN runs r ON r.agent_id = a.agent_id AND r.turn_number = (
                        SELECT max(turn_number) FROM runs WHERE agent_id = a.agent_id AND status != 'QUEUED')
                    ORDER BY a.agent_id
                """).fetchall()
        except (OSError, sqlite3.Error):
            # It must not hide the others. The collector reports it.
            continue
        for agent_id, cwd, about, run_id, status, started, updated, resume in rows:
            pid = _sdk_owner(run_id, about, resume, proc)
            if pid is None:
                continue
            state, since = "working", started
            if status != "RUNNING":
                locks = lock_holders(proc) if locks is None else locks
                try:
                    held = locks.get(os.stat(f"{database(path, agent_id)}-shm").st_ino, [])
                except OSError:
                    held = []
                if not any(holder == pid and first == OPEN_BYTE for _, holder, first in held):
                    continue
                state, since = SDK_STATES.get(status, "unknown"), updated
            # Whether a tool waits for the user is not written down. T3 Code knows it for its own sessions.
            sessions.append(Session("grok", agent_id, state, "native", None, parse_time(since) // MILLISECOND or None,
                                    pid, as_text(cwd), client="sdk"))
    return sessions


# Codex. It locks thread-writer-locks/<id>.lock while a thread is open, and writes down when each turn began and
# ended. A question to the user is never written down, so a session that waits looks like one that works. A
# subagent is a thread of its own.

def _codex_state(look, pid, proc):
    """(state, since) of a thread, from its file."""
    if look.row is None:
        return "idle", None
    about, since = look.row["payload"], parse_time(look.row.get("timestamp")) // MILLISECOND or None
    if about["type"] == BEGAN:
        started = started_ms(pid, proc)
        if not started:
            # The program has just ended, or nothing says when it started.
            return "unknown", None
        # A turn from before the program started was cut off by a crash.
        return ("working", since) if (since or 0) >= started // 1000 * 1000 else ("idle", None)
    return "error" if isinstance(about.get("error"), dict) else "idle", since


def codex(home=None, proc=PROC, source=None):
    source, locks, held = source or Codex(home), lock_holders(proc), {}
    for lock in sorted((source.root / LOCKS).glob("*.lock")):
        pid = _holder(lock, locks) if THREAD.fullmatch(lock.stem) else None
        if pid is not None:
            held[lock.stem] = pid
    if not held:
        return []
    paths, found, tops = source.open_rollouts(held), {}, {}
    looks = source.looks(paths)
    for thread, pid in held.items():
        about, state, since, folder = {}, "idle", None, None
        if thread in paths:
            look = looks[thread]
            if look is None:
                # Codex is writing down what another agent did.
                continue
            if isinstance(look, Exception):
                state = "unknown"
            else:
                about, folder = look.about, look.folder
                state, since = _codex_state(look, pid, proc)
        elif paths.keys() & {other for other, holder in held.items() if holder == pid}:
            # Nothing says yet whose thread this is. It can be a subagent of one that is known.
            continue
        session_id = session_of(about, thread)
        session = Session("codex", session_id, state, "native", None, since, pid, folder or as_text(about.get("cwd")),
                          client=client_of(about))
        if helper_of(about) is None:
            tops[session_id] = session
        elif state == "working":
            found.setdefault(session_id, session)
    # A session works as long as one of its subagents does.
    for session_id, top in tops.items():
        helper = found.get(session_id)
        found[session_id] = replace(top, state="working", since_ms=helper.since_ms) if helper and top.state == "idle" else top
    holders = [session.pid for session in found.values()]
    for session_id, session in found.items():
        # Editors and T3 Code use a server that can run many sessions, so it says nothing about what started each.
        if holders.count(session.pid) > 1 or "app-server" in arguments(session.pid, proc):
            found[session_id] = replace(session, pid=None)
    return [found[session_id] for session_id in sorted(found)]


def copilot(home=None, proc=PROC, source=None):
    source, locks = source or CopilotCli(home), lock_holders(proc)
    # Copilot warns before it opens a session that another program has open, but does it.
    held = {}
    for hold in source.holds():
        if (pid := _holder(hold, locks)) is not None:
            held.setdefault(hold.parent, []).append(pid)
    every, found = [pid for pids in held.values() for pid in pids], []
    for folder, look in source.looks(sorted(held)).items():
        pids, about = held[folder], workspace(folder)
        state, reason, since = ("unknown", None, None) if isinstance(look, Exception) else look.now()
        since = since // MILLISECOND if since else None
        if state in ("working", "blocked"):
            started = min(filter(None, (started_ms(pid, proc) for pid in pids)), default=None)
            if not started:
                # The program has just ended, or nothing says when it started.
                state, reason, since = "unknown", None, None
            elif (since or 0) < started // 1000 * 1000:
                # From before any of the programs started, so it was cut off by a crash.
                state, reason, since = "idle", None, None
        # The program that has it open now, which may not be the one that made it.
        client = COPILOT_CLIENTS.get(about.get("last_client_name") or about.get("client_name"))
        found.append(Session(CopilotCli.agent, folder.name, state, "native", reason, since,
                             # Other programs use a server that can run many sessions, and so does the CLI after a fork.
                             pids[0] if client == "cli" and len(pids) == 1 and every.count(pids[0]) == 1 else None,
                             as_text(about.get("cwd")), client=client))
    return found


def _live_one(source, proc=PROC):
    return source.live(proc)


def folders(sources=None):
    """The folders whose files change when the answer of read_all() may change."""
    found = [folder for source in (default_sources() if sources is None else sources) for folder in source.live_folders()]
    return [folder for folder in [*found, hook.live_dir()] if is_dir(folder)] + orchestrator.folders()


def origins(sources, look=None):
    """What runs each session, as {(agent, session id): orchestrator.Origin}."""
    sessions = []
    for source in sources:
        # In the others, one process runs every session, so it says nothing about each.
        # Antigravity's ACP server is one of them.
        if getattr(source, "own_process", False):
            try:
                sessions += _live_one(source)
            except orchestrator.ERRORS:
                # The live view reports this.
                pass
    return (look or orchestrator.Look()).origins(sessions)


def _name_acp(sessions, sources):
    """Fill in the client of the sessions that are in a folder of Antigravity's ACP server.

    Only T3 Code's database lists them, and it does not name the program.
    """
    folders = [AntigravityAcp()] if sources is None else [s for s in sources if getattr(s, "id", None) == AntigravityAcp.id]
    return [
        replace(s, client=AntigravityAcp.client)
        if s.agent == AntigravityAcp.agent and s.client is None and s.orchestrator == t3code.NAME
        and any(folder.holds(s.session_id) for folder in folders) else s
        for s in sessions]


def _add_pushed(sessions, pushed):
    """The same sessions with what their hooks add, and those that only hooks know about.

    An agent's own files know best. But some cannot say that the agent waits for the user.
    """
    found = list(sessions)
    # Such a process runs one session, so a hook that names another is old, or of another agent's settings.
    taken = {s.pid for s in sessions if isinstance(s, Session) and orchestrator.own_process(s)}
    # Other processes run many, so they say nothing about what started each.
    shared = {(s.agent, s.pid): s.client for s in sessions if isinstance(s, Session) and s.pid and not orchestrator.own_process(s)}
    for push in pushed:
        said = push.session
        same = [n for n, s in enumerate(found) if isinstance(s, Session) and (s.agent, s.session_id) == (said.agent, said.session_id)]
        if not same:
            if said.pid not in taken:
                found.append(replace(said, client=shared.get((said.agent, said.pid))))
            continue
        if len(same) > 1:
            # Open twice, so only the process can say which one this is about.
            same = [n for n in same if said.pid and found[n].pid == said.pid]
        for n in same:
            own = found[n]
            waits = (said.state == "blocked" and own.state == "working"
                     and (own.since_ms is None or push.at_ms >= own.since_ms))
            if waits or (own.state == "unknown" and said.state != "unknown"):
                found[n] = replace(own, state=said.state, state_source="hook", reason=said.reason, since_ms=said.since_ms)
    return found


def read_all(readers=None, sources=None, look=None):
    """Return (sessions, problems). An agent that cannot be read does not hide the others.

    `readers` replaces every reader, so then only `look` adds what an orchestrator knows.
    """
    sessions, problems = [], []
    if readers is None:
        for source in default_sources() if sources is None else sources:
            try:
                sessions += _live_one(source)
            except (OSError, ValueError, sqlite3.Error) as error:
                problems.append(f"cannot read {source.name} sessions: {error}")
    else:
        for agent, read in readers.items():
            try:
                sessions += read()
            except (OSError, ValueError, sqlite3.Error) as error:
                problems.append(f"cannot read {agent} sessions: {error}")
    seen, unique = set(), []
    for session in sessions:
        if not hasattr(session, "session_id"):
            unique.append(session)
            continue
        key = (session.agent, session.session_id, session.pid)
        if key not in seen:
            seen.add(key)
            unique.append(session)
    if readers is None:
        try:
            unique = _add_pushed(unique, hook.read())
        except (OSError, ValueError) as error:
            problems.append(f"cannot read hook sessions: {error}")
    if readers is None or look:
        look = look or orchestrator.Look()
        # Someone who left out an agent's usual folder does not want the sessions in it.
        # herdr only knows the command line of an agent, and T3 Code the source that it runs.
        shown = None if sources is None else {s.id for s in sources if getattr(s, "configured", None) == "default"}
        unique = _name_acp(look.add_to(unique, shown), sources)
        problems += look.problems
    return unique, problems
