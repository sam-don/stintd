"""Read-only local reports from saved history, and from transcripts when needed.

The CLI never migrates or writes state.db. Temporary tables hold sessions the
database does not yet reflect, and a view joins both sets for the queries.
"""

import os
import sqlite3
import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from datetime import time as clock
from pathlib import Path, PurePath
from urllib.parse import quote

from stintd import live
from stintd.events import DEFAULT_CONTENT, clean_project
from stintd.store import SCHEMA_VERSION, better, ready_at
from stintd.sync import STATE, state_dir

SECOND = 1_000_000_000
MILLISECOND = 1_000_000
BY_FIELDS = ("agent", "model", "project", "day")
TURN_COLUMNS = "agent, id, session_id, client, project, origin, outcome, start_ns, end_ns"
CALL_COLUMNS = (
    "agent, id, session_id, turn_id, client, project, model, provider, subagent_id, "
    "start_ns, end_ns, calls, error, input, cache_read, cache_write_5m, cache_write_1h, "
    "output, reasoning, cost_nano_usd"
)
TOOL_COLUMNS = "agent, id, session_id, turn_id, name, start_ns, end_ns, error"


class ReportError(ValueError):
    """A report could not be produced. `code` is the process exit status."""

    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


@dataclass
class Range:
    since: str | None
    until: str | None
    start_ns: int | None
    end_ns: int | None
    timezone: str


def local_midnight_ns(day):
    """Start of a local calendar day, including 23- and 25-hour days."""
    return int(datetime.combine(day, clock()).timestamp()) * SECOND


def parse_day(text, today=None):
    today = today or datetime.now().date()
    if text == "today":
        return today
    if text.endswith("d") and text[:-1].isdigit() and int(text[:-1]) > 0:
        return today - timedelta(days=int(text[:-1]) - 1)
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ReportError(f"not a date: {text}", 2) from None


def parse_range(since=None, until=None, today=None):
    today = today or datetime.now().date()
    start = parse_day(since, today) if since else None
    end = parse_day(until, today) if until else None
    if start and end and start > end:
        raise ReportError("--since is later than --until", 2)
    zone = datetime.now().astimezone().tzname() or "local"
    return Range(
        since=start.isoformat() if start else None,
        until=end.isoformat() if end else None,
        start_ns=local_midnight_ns(start) if start else None,
        end_ns=local_midnight_ns(end + timedelta(days=1)) if end else None,
        timezone=zone,
    )


def parse_by(text):
    if not text:
        return None
    fields = [part.strip() for part in text.split(",") if part.strip()]
    if not fields or any(field not in BY_FIELDS for field in fields) or len(fields) != len(set(fields)):
        raise ReportError(f"--by must be one or more of {', '.join(BY_FIELDS)}", 2)
    return fields


def project_matches(project, wanted):
    if not wanted:
        return True
    if project is None:
        return False
    if "/" in wanted or wanted == ".":
        path = str(Path(wanted).expanduser())
        if not path.startswith("/"):
            path = str(Path(path).absolute())
        return project == path
    return PurePath(project).name == wanted


def service_running(directory):
    """Whether a stintd holds the lock, without taking it."""
    try:
        inode = os.stat(Path(directory) / "lock").st_ino
        held = live.lock_holders().get(inode, [])
    except OSError:
        return False
    return any(kind == "FLOCK" for kind, _, _ in held)


def _connect_ro(path):
    db = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    return db


def _tables(db):
    return {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _ready(event, now_ns):
    when = ready_at(event)
    return when is not None and when <= now_ns


def _collect_transcripts(sources, now_ns, wanted=None):
    """Parse sessions, keep originals, and return ready events plus problems."""
    problems, complete = [], True
    grouped = {}
    for source in sources:
        if getattr(source, "duplicate", False):
            continue
        grouped.setdefault(getattr(source, "id", source.agent), []).append(source)
    events, sessions = [], 0
    for group in grouped.values():
        transcripts = []
        owners = []
        for source in group:
            try:
                paths = source.find()
            except OSError as error:
                problems.append(f"cannot read {source.directory}: {error.strerror}")
                complete = False
                continue
            for path in paths:
                if wanted is not None and path not in wanted and str(path) not in wanted:
                    continue
                try:
                    transcripts.append(source.read(path, content=DEFAULT_CONTENT))
                    owners.append(path)
                    sessions += 1
                except (OSError, ValueError) as error:
                    reason = f"cannot read {path}: {error.strerror}" if isinstance(error, OSError) else str(error)
                    problems.append(reason)
                    complete = False
        best = {}
        for transcript in transcripts:
            for event in transcript.events():
                key = (event.agent, event.type, event.id)
                if key not in best or better(event, best[key]):
                    best[key] = event
        kept = [item for _, item in group[0].originals(transcripts)]
        seen = set()
        for transcript in kept:
            for event in transcript.events():
                key = (event.agent, event.type, event.id)
                if key in seen:
                    continue
                seen.add(key)
                chosen = best.get(key, event)
                if chosen is not event and getattr(chosen, "session_id", None) != event.session_id:
                    chosen = replace(chosen, session_id=event.session_id)
                if _ready(chosen, now_ns):
                    events.append(chosen)
    return events, sessions, problems, complete


def _changed_sessions(sources, files, missing_ok=False):
    """Sessions whose saved size or time is missing or different."""
    wanted = set()
    for source in sources:
        if getattr(source, "duplicate", False):
            continue
        try:
            paths = source.find()
        except OSError:
            continue
        for path in paths:
            try:
                stat = source.stat(path)
            except OSError:
                continue
            saved = files.get(str(path))
            if saved is None:
                if not missing_ok:
                    wanted.add(path)
            elif saved != stat:
                wanted.add(path)
    return wanted


def _saved_files(db):
    try:
        return {path: (size, mtime) for path, size, mtime, _due in db.execute(
            "SELECT path, size, mtime_ns, due_ns FROM files"
        )}
    except sqlite3.Error:
        return {}


def _insert_events(db, events):
    for event in events:
        project = clean_project(getattr(event, "project", None))
        if event.type == "turn":
            db.execute(
                f"INSERT OR IGNORE INTO extra_turns ({TURN_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (event.agent, event.id, event.session_id, event.client, project,
                 event.origin, event.outcome, event.start_ns, event.end_ns),
            )
        elif event.type == "model_call":
            tokens = event.tokens
            buckets = (None,) * 6 if tokens is None else (
                tokens.input, tokens.cache_read, tokens.cache_write_5m,
                tokens.cache_write_1h, tokens.output, tokens.reasoning,
            )
            db.execute(
                f"INSERT OR IGNORE INTO extra_calls ({CALL_COLUMNS}) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (event.agent, event.id, event.session_id, event.turn_id, event.client, project,
                 event.model, event.provider, event.subagent_id, event.start_ns, event.end_ns,
                 event.calls, int(event.error), *buckets, event.cost_nano_usd),
            )
        elif event.type == "tool_call" and event.end_ns is not None:
            db.execute(
                f"INSERT OR IGNORE INTO extra_tools ({TOOL_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (event.agent, event.id, event.session_id, event.turn_id, event.name,
                 event.start_ns, event.end_ns, int(event.error)),
            )


def _prepare_views(db, from_disk):
    db.execute("""
        CREATE TEMP TABLE extra_turns (
            agent TEXT, id TEXT, session_id TEXT, client TEXT, project TEXT,
            origin TEXT, outcome TEXT, start_ns INTEGER, end_ns INTEGER,
            PRIMARY KEY (agent, id)
        )
    """)
    db.execute("""
        CREATE TEMP TABLE extra_calls (
            agent TEXT, id TEXT, session_id TEXT, turn_id TEXT, client TEXT, project TEXT,
            model TEXT, provider TEXT, subagent_id TEXT, start_ns INTEGER, end_ns INTEGER,
            calls INTEGER, error INTEGER, input INTEGER, cache_read INTEGER, cache_write_5m INTEGER,
            cache_write_1h INTEGER, output INTEGER, reasoning INTEGER, cost_nano_usd INTEGER,
            PRIMARY KEY (agent, id)
        )
    """)
    db.execute("""
        CREATE TEMP TABLE extra_tools (
            agent TEXT, id TEXT, session_id TEXT, turn_id TEXT, name TEXT,
            start_ns INTEGER, end_ns INTEGER, error INTEGER,
            PRIMARY KEY (agent, id)
        )
    """)
    if from_disk:
        db.execute("""
            CREATE TEMP VIEW turns AS
            SELECT * FROM main.turns
            UNION ALL
            SELECT * FROM extra_turns e
            WHERE NOT EXISTS (SELECT 1 FROM main.turns t WHERE t.agent = e.agent AND t.id = e.id)
        """)
        db.execute("""
            CREATE TEMP VIEW model_calls AS
            SELECT * FROM main.model_calls
            UNION ALL
            SELECT * FROM extra_calls e
            WHERE NOT EXISTS (SELECT 1 FROM main.model_calls t WHERE t.agent = e.agent AND t.id = e.id)
        """)
        db.execute("""
            CREATE TEMP VIEW tool_calls AS
            SELECT * FROM main.tool_calls
            UNION ALL
            SELECT * FROM extra_tools e
            WHERE NOT EXISTS (SELECT 1 FROM main.tool_calls t WHERE t.agent = e.agent AND t.id = e.id)
        """)
    else:
        db.execute("CREATE TEMP VIEW turns AS SELECT * FROM extra_turns")
        db.execute("CREATE TEMP VIEW model_calls AS SELECT * FROM extra_calls")
        db.execute("CREATE TEMP VIEW tool_calls AS SELECT * FROM extra_tools")


class History:
    """A read-only snapshot of turns, model calls, and tool calls."""

    def __init__(self, db, notes, complete, close_db=True):
        self.db = db
        self.notes = notes
        self.complete = complete
        self.close_db = close_db

    def close(self):
        if self.close_db:
            self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def open_history(sources, now_ns=None, directory=None):
    """Open saved history without writing. Parse unread sessions first."""
    now_ns = time.time_ns() if now_ns is None else now_ns
    directory = Path(directory or state_dir())
    path = directory / STATE
    notes, problems, complete = [], [], True
    disk, version, has_history, history_ready, files = None, None, False, False, {}

    if path.exists():
        disk = _connect_ro(path)
        try:
            version = disk.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error:
            disk.close()
            raise
        if version > SCHEMA_VERSION:
            disk.close()
            raise ReportError("written by a different version of stintd")
        if version == SCHEMA_VERSION:
            names = _tables(disk)
            has_history = {"turns", "model_calls", "tool_calls"} <= names
            if has_history:
                row = disk.execute("SELECT value FROM meta WHERE key = 'history_complete_ns'").fetchone()
                history_ready = bool(row)
                files = _saved_files(disk)

    running = service_running(directory)
    wanted, parse_all = None, False
    if disk is None or version in (0, 1, 2) or not has_history:
        parse_all = True
        notes.append("no saved history yet, so every session was read")
    elif running and history_ready:
        wanted = set()
    elif not history_ready:
        wanted = _changed_sessions(sources, files)
    else:
        wanted = _changed_sessions(sources, files)

    extra, sessions = [], 0
    if parse_all:
        extra, sessions, problems, complete = _collect_transcripts(sources, now_ns)
    elif wanted:
        extra, sessions, problems, complete = _collect_transcripts(sources, now_ns, wanted)
        if sessions:
            if not history_ready:
                notes.append(f"history is still being built, so {sessions} sessions were read directly")
            elif not running:
                notes.append(f"the service is not running, so {sessions} changed sessions were read directly")

    from_disk = bool(disk is not None and has_history)
    if from_disk:
        db = disk
    else:
        if disk is not None:
            disk.close()
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row

    # Parsing is finished, so a slow read cannot hold up WAL cleanup.
    db.execute("BEGIN")
    _prepare_views(db, from_disk)
    _insert_events(db, extra)
    notes.extend(problems)
    return History(db, notes, complete)


def _time_clause(column, span, args):
    parts = []
    if span.start_ns is not None:
        parts.append(f"{column} >= ?")
        args.append(span.start_ns)
    if span.end_ns is not None:
        parts.append(f"{column} < ?")
        args.append(span.end_ns)
    if span.start_ns is not None or span.end_ns is not None:
        parts.append(f"{column} > 0")
    return parts


def _filters(span, agent=None, project=None, prefix=""):
    args, parts = [], []
    parts += _time_clause(f"{prefix}end_ns", span, args)
    if agent:
        parts.append(f"{prefix}agent = ?")
        args.append(agent)
    return parts, args


def _keep_project(row, project):
    return project_matches(row["project"], project)


def _token_total(row):
    if row["input"] is None and row["output"] is None:
        return None
    return sum(row[name] or 0 for name in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output"))


def _day_of(end_ns):
    if not end_ns:
        return None
    return time.strftime("%Y-%m-%d", time.localtime(end_ns // SECOND))


def _empty_usage():
    return {
        "turns": 0, "calls": 0,
        "tokens": {name: None for name in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output", "reasoning")},
        "cost_nano_usd": 0, "known_cost_nano_usd": 0,
        "unpriced_calls": 0, "calls_without_tokens": 0,
        "_token_known": False, "_reason_missing": False, "_cost_unknown": False,
    }


def _add_call(bucket, row):
    bucket["calls"] += row["calls"] or 1
    total = _token_total(row)
    if total is None:
        bucket["calls_without_tokens"] += row["calls"] or 1
        bucket["_cost_unknown"] = True
        bucket["_reason_missing"] = True
    else:
        bucket["_token_known"] = True
        for name in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output"):
            bucket["tokens"][name] = (bucket["tokens"][name] or 0) + (row[name] or 0)
        if row["reasoning"] is None:
            bucket["_reason_missing"] = True
        else:
            bucket["tokens"]["reasoning"] = (bucket["tokens"]["reasoning"] or 0) + row["reasoning"]
        if row["cost_nano_usd"] is None:
            if total > 0:
                bucket["unpriced_calls"] += row["calls"] or 1
                bucket["_cost_unknown"] = True
        else:
            bucket["cost_nano_usd"] += row["cost_nano_usd"]
            bucket["known_cost_nano_usd"] += row["cost_nano_usd"]


def _finish_usage(bucket, by_model=False):
    if not bucket["_token_known"]:
        bucket["tokens"] = {name: None for name in bucket["tokens"]}
    elif bucket["_reason_missing"]:
        bucket["tokens"]["reasoning"] = None
    if bucket["_cost_unknown"]:
        bucket["cost_nano_usd"] = None
    if by_model:
        bucket["turns"] = None
    for key in ("_token_known", "_reason_missing", "_cost_unknown"):
        bucket.pop(key, None)
    return bucket


def usage_rows(history, span, by, agent=None, project=None):
    parts, args = _filters(span, agent)
    where = (" WHERE " + " AND ".join(parts)) if parts else ""
    calls = [row for row in history.db.execute(f"SELECT * FROM model_calls{where}", args) if _keep_project(row, project)]
    turns = []
    if "model" not in (by or []):
        tparts, targs = _filters(span, agent)
        twhere = (" WHERE " + " AND ".join(tparts)) if tparts else ""
        turns = [row for row in history.db.execute(f"SELECT * FROM turns{twhere}", targs) if _keep_project(row, project)]
    groups = {}
    keys_for = by or ["agent", "model"]

    def key_of(row, kind):
        values = []
        for field in keys_for:
            if field == "day":
                values.append(_day_of(row["end_ns"]))
            elif field == "model":
                values.append(row["model"] if kind == "call" else None)
            else:
                values.append(row[field])
        return tuple(values)

    for row in calls:
        key = key_of(row, "call")
        bucket = groups.setdefault(key, {**dict(zip(keys_for, key)), **_empty_usage()})
        _add_call(bucket, row)
    if "model" not in keys_for:
        for row in turns:
            key = key_of(row, "turn")
            bucket = groups.setdefault(key, {**dict(zip(keys_for, key)), **_empty_usage()})
            bucket["turns"] += 1
    rows = [_finish_usage(groups[key], by_model="model" in keys_for) for key in sorted(groups, key=lambda k: tuple("" if v is None else str(v) for v in k))]
    return rows


def default_usage(history, span, agent=None, project=None):
    """The original usage shape: agents -> models, skipping calls with no tokens."""
    parts, args = _filters(span, agent)
    where = (" WHERE " + " AND ".join(parts)) if parts else ""
    found = {}
    unknown = []
    for row in history.db.execute(f"SELECT * FROM model_calls{where}", args):
        if not _keep_project(row, project):
            continue
        total = _token_total(row)
        if total is None:
            unknown.append((row["agent"], row["client"]))
            continue
        if not total:
            continue
        models = found.setdefault(row["agent"], {})
        name = row["model"] or "unknown"
        bucket = models.setdefault(name, {
            "calls": 0,
            "tokens": {n: 0 for n in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output", "reasoning")},
            "cost_nano_usd": 0,
            "_reason_missing": False,
        })
        bucket["calls"] += row["calls"] or 1
        for field in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output"):
            bucket["tokens"][field] += row[field] or 0
        if row["reasoning"] is None:
            bucket["_reason_missing"] = True
            bucket["tokens"]["reasoning"] = None
        elif bucket["tokens"]["reasoning"] is not None:
            bucket["tokens"]["reasoning"] += row["reasoning"]
        if row["cost_nano_usd"] is None or bucket["cost_nano_usd"] is None:
            bucket["cost_nano_usd"] = None
        else:
            bucket["cost_nano_usd"] += row["cost_nano_usd"]
    for models in found.values():
        for bucket in models.values():
            bucket.pop("_reason_missing", None)
        models_sorted = dict(sorted(models.items()))
        models.clear()
        models.update(models_sorted)
    return dict(sorted(found.items())), unknown


def _session_ids(history, span, agent=None, project=None):
    parts, args = [], []
    if agent:
        parts.append("agent = ?")
        args.append(agent)
    where = (" WHERE " + " AND ".join(parts)) if parts else ""
    last = {}
    projects = {}
    clients = {}
    for table in ("turns", "model_calls", "tool_calls"):
        for row in history.db.execute(f"SELECT agent, session_id, end_ns, {('project, client' if table != 'tool_calls' else 'NULL AS project, NULL AS client')} FROM {table}{where}", args):
            key = (row["agent"], row["session_id"])
            last[key] = max(last.get(key, 0), row["end_ns"] or 0)
            if table != "tool_calls":
                if row["project"]:
                    projects.setdefault(key, [])
                    if row["project"] not in projects[key]:
                        projects[key].append(row["project"])
                if row["client"] and key not in clients:
                    clients[key] = row["client"]
    chosen = []
    for key, end_ns in last.items():
        if span.start_ns is not None and (end_ns < span.start_ns or end_ns == 0):
            continue
        if span.end_ns is not None and (end_ns >= span.end_ns or end_ns == 0):
            continue
        paths = projects.get(key) or [None]
        if project and not any(project_matches(path, project) for path in paths):
            continue
        chosen.append((key, end_ns, paths, clients.get(key)))
    chosen.sort(key=lambda item: (-item[1], item[0][0], item[0][1]))
    return chosen


def _session_usage(history, agent, session_id):
    calls = list(history.db.execute(
        "SELECT * FROM model_calls WHERE session_id = ? AND +agent = ?", (session_id, agent)
    ))
    turns = list(history.db.execute(
        "SELECT * FROM turns WHERE session_id = ? AND +agent = ?", (session_id, agent)
    ))
    tools = list(history.db.execute(
        "SELECT * FROM tool_calls WHERE session_id = ? AND +agent = ?", (session_id, agent)
    ))
    return turns, calls, tools


def session_rows(history, span, agent=None, project=None, limit=20):
    found = _session_ids(history, span, agent, project)
    if limit:
        found = found[:limit]
    rows = []
    for (agent_name, session_id), last_ns, paths, client in found:
        turns, calls, tools = _session_usage(history, agent_name, session_id)
        bucket = _empty_usage()
        starts = [row["start_ns"] for row in (*turns, *calls) if row["start_ns"]]
        ends = [row["end_ns"] for row in (*turns, *calls, *tools) if row["end_ns"]]
        active = sum(max(0, row["end_ns"] - row["start_ns"]) for row in turns)
        for call in calls:
            _add_call(bucket, call)
        bucket["turns"] = len(turns)
        _finish_usage(bucket)
        rows.append({
            "agent": agent_name, "session_id": session_id, "client": client,
            "project": paths[0] if paths and paths[0] else None,
            "projects": [path for path in paths if path],
            "start_ms": min(starts) // MILLISECOND if starts else None,
            "end_ms": (max(ends) if ends else last_ns) // MILLISECOND if (ends or last_ns) else None,
            "active_ms": active // MILLISECOND,
            **bucket,
        })
    return rows


def find_session(history, prefix, agent=None):
    parts, args = ["session_id LIKE ?"], [prefix + "%"]
    if agent:
        parts.append("+agent = ?")
        args.append(agent)
    where = " AND ".join(parts)
    found = set()
    for table in ("turns", "model_calls", "tool_calls"):
        for row in history.db.execute(f"SELECT DISTINCT agent, session_id FROM {table} WHERE {where}", args):
            found.add((row["agent"], row["session_id"]))
    return sorted(found)


def show_session(history, agent, session_id):
    turns, calls, tools = _session_usage(history, agent, session_id)
    by_turn = {}
    for turn in turns:
        by_turn[turn["id"]] = {
            "id": turn["id"], "origin": turn["origin"], "outcome": turn["outcome"],
            "project": turn["project"], "start_ns": turn["start_ns"], "end_ns": turn["end_ns"],
            "calls": [], "tools": [],
        }
    orphan_unfinished = {
        "id": None, "origin": None, "outcome": None, "project": None,
        "start_ns": None, "end_ns": None, "calls": [], "tools": [], "label": "unfinished",
    }
    orphan_none = {
        "id": None, "origin": None, "outcome": None, "project": None,
        "start_ns": None, "end_ns": None, "calls": [], "tools": [], "label": "no turn",
    }
    for call in calls:
        if call["turn_id"] and call["turn_id"] in by_turn:
            by_turn[call["turn_id"]]["calls"].append(call)
        elif call["turn_id"]:
            orphan_unfinished["calls"].append(call)
            orphan_unfinished["project"] = orphan_unfinished["project"] or call["project"]
            start = call["start_ns"]
            orphan_unfinished["start_ns"] = start if orphan_unfinished["start_ns"] is None else min(orphan_unfinished["start_ns"], start)
            orphan_unfinished["end_ns"] = max(orphan_unfinished["end_ns"] or 0, call["end_ns"] or 0)
        else:
            orphan_none["calls"].append(call)
            orphan_none["project"] = orphan_none["project"] or call["project"]
            start = call["start_ns"]
            orphan_none["start_ns"] = start if orphan_none["start_ns"] is None else min(orphan_none["start_ns"], start)
            orphan_none["end_ns"] = max(orphan_none["end_ns"] or 0, call["end_ns"] or 0)
    for tool in tools:
        if tool["turn_id"] and tool["turn_id"] in by_turn:
            by_turn[tool["turn_id"]]["tools"].append(tool)
        elif tool["turn_id"]:
            orphan_unfinished["tools"].append(tool)
        else:
            orphan_none["tools"].append(tool)

    def pack(item, number):
        bucket = _empty_usage()
        models = {}
        for call in item["calls"]:
            _add_call(bucket, call)
            name = call["model"] or "unknown"
            models[name] = models.get(name, 0) + (call["calls"] or 1)
        tools_out = {}
        for tool in item["tools"]:
            entry = tools_out.setdefault(tool["name"], {"name": tool["name"], "calls": 0, "errors": 0})
            entry["calls"] += 1
            entry["errors"] += int(tool["error"] or 0)
        bucket["turns"] = 1 if item.get("id") else 0
        _finish_usage(bucket)
        start, end = item["start_ns"], item["end_ns"]
        return {
            "number": number,
            "id": item["id"],
            "origin": item["origin"],
            "outcome": item["outcome"] or item.get("label") or "unfinished",
            "project": item["project"],
            "start_ms": None if start is None else start // MILLISECOND,
            "end_ms": None if end is None else end // MILLISECOND,
            "models": [{"model": name, "calls": count} for name, count in sorted(models.items())],
            "tools": [tools_out[name] for name in sorted(tools_out)],
            **bucket,
        }

    ordered = sorted(by_turn.values(), key=lambda item: (item["start_ns"] or 0, item["id"] or ""))
    packed = [pack(item, index) for index, item in enumerate(ordered, 1)]
    if orphan_unfinished["calls"] or orphan_unfinished["tools"]:
        packed.append(pack(orphan_unfinished, None))
    if orphan_none["calls"] or orphan_none["tools"]:
        packed.append(pack(orphan_none, None))
    projects = []
    client = None
    for turn in turns:
        if turn["project"] and turn["project"] not in projects:
            projects.append(turn["project"])
        client = client or turn["client"]
    for call in calls:
        if call["project"] and call["project"] not in projects:
            projects.append(call["project"])
        client = client or call["client"]
    starts = [row["start_ns"] for row in (*turns, *calls) if row["start_ns"]]
    ends = [row["end_ns"] for row in (*turns, *calls) if row["end_ns"]]
    session = {
        "agent": agent, "session_id": session_id, "client": client,
        "project": projects[0] if projects else None, "projects": projects,
        "start_ms": min(starts) // MILLISECOND if starts else None,
        "end_ms": max(ends) // MILLISECOND if ends else None,
        "turns": len(turns),
    }
    return session, packed


def unique_prefixes(session_ids):
    """Shortest unique prefix of each id, at least 8 characters."""
    ids = list(session_ids)
    result = {}
    for session_id in ids:
        size = min(8, len(session_id))
        while size < len(session_id) and sum(other.startswith(session_id[:size]) for other in ids) > 1:
            size += 1
        result[session_id] = session_id[:size]
    return result


def folder_labels(paths):
    """Folder names, or full paths when two projects share a name."""
    names = {}
    shown = {}
    for path in paths:
        if not path:
            continue
        name = "".join(c for c in PurePath(path).name if c.isprintable())
        shown[path] = name
        names.setdefault(name, set()).add(path)
    labels = {}
    for path in paths:
        if not path:
            labels[path] = None
            continue
        name = shown[path]
        labels[path] = path if len(names.get(name, ())) > 1 else name
    return labels
