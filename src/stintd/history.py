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
from functools import partial
from pathlib import Path, PurePath
from urllib.parse import quote

from stintd import inputs, live
from stintd.events import DEFAULT_CONTENT, clean_event, clean_project, clean_text
from stintd.orchestrator import label, remember
from stintd.source import SourceError
from stintd.store import SCHEMA_VERSION, better, ready_at, saved_origins
from stintd.sync import STATE, state_dir
from stintd.transcript import originals_first

SECOND = 1_000_000_000
MILLISECOND = 1_000_000
BY_FIELDS = ("agent", "model", "project", "day")
TURN_COLUMNS = "agent, id, session_id, client, project, origin, outcome, start_ns, end_ns, orchestrator"
CALL_COLUMNS = (
    "agent, id, session_id, turn_id, client, project, model, provider, subagent_id, "
    "start_ns, end_ns, calls, error, input, cache_read, cache_write_5m, cache_write_1h, "
    "output, reasoning, cost_nano_usd, orchestrator"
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


def parse_day(text, today=None, relative=True):
    today = today or datetime.now().date()
    if text == "today":
        return today
    if text.endswith("d") and text[:-1].isdigit() and int(text[:-1]) > 0:
        if not relative:
            raise ReportError(f"not a date: {text}", 2)
        try:
            return today - timedelta(days=int(text[:-1]) - 1)
        except (OverflowError, ValueError, OSError):
            raise ReportError(f"not a date: {text}", 2) from None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ReportError(f"not a date: {text}", 2) from None


def parse_range(since=None, until=None, today=None):
    today = today or datetime.now().date()
    try:
        start = parse_day(since, today) if since else None
        end = parse_day(until, today, relative=False) if until else None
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
    except ReportError:
        raise
    except (OverflowError, ValueError, OSError):
        raise ReportError(f"not a date: {until or since}", 2) from None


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


def _collect_transcripts(sources, now_ns, wanted=None, periods=None):
    """Parse sessions, keep originals, and return ready events plus problems."""
    problems, complete = [], True
    grouped = {}
    for source in sources:
        if getattr(source, "duplicate", False):
            continue
        grouped.setdefault(getattr(source, "id", source.agent), []).append(source)
    events, hints, sessions = [], {}, 0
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
        ordered = sorted(transcripts, key=originals_first)
        for transcript in ordered:
            for event in transcript.events():
                key = (event.agent, event.type, event.id)
                if key not in best or better(event, best[key]):
                    best[key] = event
                    hint = transcript.hints.get((event.type, event.id))
                    if hint:
                        hints[key] = hint
                    else:
                        hints.pop(key, None)
        try:
            kept = [item for _, item in group[0].originals(transcripts)]
        except SourceError as error:
            problems.append(f"cannot read {group[0].name} sessions: {error}")
            complete = False
            continue
        seen = set()
        for transcript in kept:
            for event in transcript.events():
                if not inputs.counts_from(event, transcript.input, periods or {}):
                    continue
                key = (event.agent, event.type, event.id)
                if key in seen:
                    continue
                seen.add(key)
                chosen = best.get(key, event)
                if chosen is not event and getattr(chosen, "session_id", None) != event.session_id:
                    chosen = replace(chosen, session_id=event.session_id)
                if _ready(chosen, now_ns):
                    events.append(chosen)
    return events, hints, sessions, problems, complete


def _changed_sessions(sources, files, now_ns):
    """Sessions that changed, or whose saved due time has arrived."""
    wanted, problems, complete = set(), [], True
    for source in sources:
        if getattr(source, "duplicate", False):
            continue
        try:
            paths = source.find()
        except OSError as error:
            problems.append(f"cannot read {source.directory}: {error.strerror}")
            complete = False
            continue
        for path in paths:
            try:
                stat = source.stat(path)
            except OSError as error:
                problems.append(f"cannot read {path}: {error.strerror}")
                complete = False
                continue
            saved = files.get(str(path))
            if saved is None or saved[:2] != stat:
                wanted.add(path)
            elif saved[2] is not None and saved[2] <= now_ns:
                wanted.add(path)
    return wanted, problems, complete


def _saved_files(db):
    return {path: (size, mtime, due) for path, size, mtime, due in db.execute(
        "SELECT path, size, mtime_ns, due_ns FROM files"
    )}


def _insert_events(db, events):
    halves = {tuple(row) for row in db.execute("SELECT agent, id FROM main.halves")} if "halves" in _tables(db) else set()
    for event in events:
        event = clean_event(event)
        if event.type == "model_call" and event.complete and (event.agent, event.id) in halves:
            # The rest of it arrived, and the service has not saved that yet.
            db.execute("INSERT OR IGNORE INTO completed VALUES (?, ?)", (event.agent, event.id))
        project = clean_project(getattr(event, "project", None))
        if event.type == "turn":
            db.execute(
                f"INSERT OR IGNORE INTO extra_turns ({TURN_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (clean_text(event.agent), clean_text(event.id), clean_text(event.session_id),
                 clean_text(event.client), project, clean_text(event.origin), clean_text(event.outcome),
                 event.start_ns, event.end_ns, event.orchestrator),
            )
        elif event.type == "model_call":
            tokens = event.tokens
            buckets = (None,) * 6 if tokens is None else (
                tokens.input, tokens.cache_read, tokens.cache_write_5m,
                tokens.cache_write_1h, tokens.output, tokens.reasoning,
            )
            db.execute(
                f"INSERT OR IGNORE INTO extra_calls ({CALL_COLUMNS}) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (clean_text(event.agent), clean_text(event.id), clean_text(event.session_id),
                 clean_text(event.turn_id), clean_text(event.client), project,
                 clean_text(event.model), clean_text(event.provider), clean_text(event.subagent_id),
                 event.start_ns, event.end_ns, event.calls, int(event.error), *buckets, event.cost_nano_usd,
                 event.orchestrator),
            )
        elif event.type == "tool_call" and event.end_ns is not None:
            db.execute(
                f"INSERT OR IGNORE INTO extra_tools ({TOOL_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (clean_text(event.agent), clean_text(event.id), clean_text(event.session_id),
                 clean_text(event.turn_id), clean_text(event.name),
                 event.start_ns, event.end_ns, int(event.error)),
            )


def _prepare_views(db, from_disk):
    db.execute("""
        CREATE TEMP TABLE extra_turns (
            agent TEXT, id TEXT, session_id TEXT, client TEXT, project TEXT,
            origin TEXT, outcome TEXT, start_ns INTEGER, end_ns INTEGER, orchestrator TEXT,
            PRIMARY KEY (agent, id)
        )
    """)
    db.execute("""
        CREATE TEMP TABLE extra_calls (
            agent TEXT, id TEXT, session_id TEXT, turn_id TEXT, client TEXT, project TEXT,
            model TEXT, provider TEXT, subagent_id TEXT, start_ns INTEGER, end_ns INTEGER,
            calls INTEGER, error INTEGER, input INTEGER, cache_read INTEGER, cache_write_5m INTEGER,
            cache_write_1h INTEGER, output INTEGER, reasoning INTEGER, cost_nano_usd INTEGER, orchestrator TEXT,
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
    # Calls that replace the half of them that was saved.
    db.execute("CREATE TEMP TABLE completed (agent TEXT, id TEXT, PRIMARY KEY (agent, id))")
    if from_disk:
        # The database is not upgraded here, and version 3 has no orchestrator.
        old = db.execute("PRAGMA user_version").fetchone()[0] < 4

        def orchestrator(columns):
            return columns.replace(", orchestrator", ", NULL AS orchestrator") if old else columns

        db.execute(f"""
            CREATE TEMP VIEW turns AS
            SELECT {orchestrator(TURN_COLUMNS)} FROM main.turns
            UNION ALL
            SELECT * FROM extra_turns e
            WHERE NOT EXISTS (SELECT 1 FROM main.turns t WHERE t.agent = e.agent AND t.id = e.id)
        """)
        db.execute(f"""
            CREATE TEMP VIEW model_calls AS
            SELECT {orchestrator(CALL_COLUMNS)} FROM main.model_calls t
            WHERE NOT EXISTS (SELECT 1 FROM completed c WHERE c.agent = t.agent AND c.id = t.id)
            UNION ALL
            SELECT * FROM extra_calls e
            WHERE NOT EXISTS (SELECT 1 FROM main.model_calls t WHERE t.agent = e.agent AND t.id = e.id)
            OR EXISTS (SELECT 1 FROM completed c WHERE c.agent = e.agent AND c.id = e.id)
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
    disk, version, has_history, history_ready, files, periods = None, None, False, False, {}, {}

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
        if version in (3, SCHEMA_VERSION):
            names = _tables(disk)
            has_history = {"turns", "model_calls", "tool_calls"} <= names
            if has_history:
                row = disk.execute("SELECT value FROM meta WHERE key = 'history_complete_ns'").fetchone()
                history_ready = bool(row)
                files = _saved_files(disk)
                periods = inputs.load(disk)

    saved_since = partial(inputs.received_since, disk) if has_history else lambda agent: None
    periods = inputs.with_readers(periods, inputs.readers(sources), now_ns, saved_since)
    running = service_running(directory)
    wanted, parse_all = None, False
    if disk is None or version in (0, 1, 2) or not has_history:
        parse_all = True
        notes.append("no saved history yet, so every session was read")
    elif running and history_ready:
        wanted = set()
    else:
        wanted, scan_problems, scan_complete = _changed_sessions(sources, files, now_ns)
        problems.extend(scan_problems)
        complete = complete and scan_complete

    extra, hints, sessions = [], {}, 0
    if parse_all:
        extra, hints, sessions, problems_found, collected = _collect_transcripts(sources, now_ns, periods=periods)
        problems.extend(problems_found)
        complete = complete and collected
    elif wanted:
        extra, hints, sessions, problems_found, collected = _collect_transcripts(sources, now_ns, wanted, periods)
        problems.extend(problems_found)
        complete = complete and collected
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

    origins = {}
    if extra:
        saved = saved_origins(db) if from_disk and version == SCHEMA_VERSION else {}
        live_found = live.origins(sources)
        origins = remember(saved, live_found)
        for key, origin in live_found.items():
            if origin.orchestrator is None:
                origins.setdefault(key, origin)
    # Parsing is finished, so a slow read cannot hold up WAL cleanup.
    db.execute("BEGIN")
    _prepare_views(db, from_disk)
    _insert_events(db, [label(event, origins, hints) for event in extra])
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


def _known_ns(value):
    return value is not None and value > 0


def _start_ms(start_ns):
    return None if not _known_ns(start_ns) else start_ns // MILLISECOND


def _end_ms(end_ns):
    return None if not _known_ns(end_ns) else end_ns // MILLISECOND


def _duration_ns(start_ns, end_ns):
    if not _known_ns(start_ns) or not _known_ns(end_ns) or end_ns < start_ns:
        return None
    return end_ns - start_ns


CALL_USAGE_COLUMNS = (
    "agent, client, project, model, end_ns, calls, input, cache_read, cache_write_5m, "
    "cache_write_1h, output, reasoning, cost_nano_usd"
)
TURN_USAGE_COLUMNS = "agent, project, end_ns"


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
    calls = [row for row in history.db.execute(f"SELECT {CALL_USAGE_COLUMNS} FROM model_calls{where}", args) if _keep_project(row, project)]
    turns = []
    if "model" not in (by or []):
        tparts, targs = _filters(span, agent)
        twhere = (" WHERE " + " AND ".join(tparts)) if tparts else ""
        turns = [row for row in history.db.execute(f"SELECT {TURN_USAGE_COLUMNS} FROM turns{twhere}", targs) if _keep_project(row, project)]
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
    for row in history.db.execute(f"SELECT {CALL_USAGE_COLUMNS} FROM model_calls{where}", args):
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
    agent_clause = " WHERE agent = ?" if agent else ""
    agent_args = [agent] if agent else []
    having, having_args = ["last_ns > 0"], []
    if span.start_ns is not None:
        having.append("last_ns >= ?")
        having_args.append(span.start_ns)
    if span.end_ns is not None:
        having.append("last_ns < ?")
        having_args.append(span.end_ns)
    union = " UNION ALL ".join(
        f"SELECT agent, session_id, end_ns FROM {table}{agent_clause}"
        for table in ("turns", "model_calls", "tool_calls")
    )
    last_rows = list(history.db.execute(
        f"SELECT agent, session_id, MAX(end_ns) AS last_ns FROM ({union}) "
        f"GROUP BY agent, session_id HAVING {' AND '.join(having)}",
        [*agent_args, *agent_args, *agent_args, *having_args],
    ))
    meta_union = " UNION ALL ".join(
        f"SELECT agent, session_id, project, client, orchestrator, end_ns, start_ns, id FROM {table}{agent_clause}"
        for table in ("turns", "model_calls")
    )
    projects, latest, clients, orchestrators = {}, {}, {}, {}
    for row in history.db.execute(
        f"SELECT agent, session_id, project, client, orchestrator, end_ns, start_ns, id FROM ({meta_union}) "
        "ORDER BY agent, session_id, end_ns, start_ns, id",
        [*agent_args, *agent_args],
    ):
        key = (row["agent"], row["session_id"])
        if row["project"]:
            paths = projects.setdefault(key, [])
            if row["project"] not in paths:
                paths.append(row["project"])
            latest[key] = row["project"]
        if row["client"] and key not in clients:
            clients[key] = row["client"]
        if row["orchestrator"]:
            orchestrators[key] = row["orchestrator"]
    chosen = []
    for row in last_rows:
        key = (row["agent"], row["session_id"])
        paths = projects.get(key) or [None]
        if project and not any(project_matches(path, project) for path in paths):
            continue
        chosen.append((key, row["last_ns"], latest.get(key), [path for path in paths if path], clients.get(key),
                       orchestrators.get(key)))
    chosen.sort(key=lambda item: (-item[1], item[0][0], item[0][1]))
    return chosen


def _session_usage(history, agent, session_id):
    calls = list(history.db.execute(
        "SELECT * FROM model_calls WHERE session_id = ? AND agent = ?", (session_id, agent)
    ))
    turns = list(history.db.execute(
        "SELECT * FROM turns WHERE session_id = ? AND agent = ?", (session_id, agent)
    ))
    tools = list(history.db.execute(
        "SELECT * FROM tool_calls WHERE session_id = ? AND agent = ?", (session_id, agent)
    ))
    return turns, calls, tools


def session_rows(history, span, agent=None, project=None, limit=20):
    found = _session_ids(history, span, agent, project)
    if limit:
        found = found[:limit]
    rows = []
    for (agent_name, session_id), last_ns, primary, paths, client, orchestrator in found:
        turns, calls, tools = _session_usage(history, agent_name, session_id)
        bucket = _empty_usage()
        starts = [row["start_ns"] for row in (*turns, *calls) if _known_ns(row["start_ns"])]
        ends = [row["end_ns"] for row in (*turns, *calls, *tools) if _known_ns(row["end_ns"])]
        active = 0
        for row in turns:
            took = _duration_ns(row["start_ns"], row["end_ns"])
            if took:
                active += took
        for call in calls:
            _add_call(bucket, call)
        bucket["turns"] = len(turns)
        _finish_usage(bucket)
        last_ms = _end_ms(max(ends) if ends else last_ns)
        rows.append({
            "agent": agent_name, "session_id": session_id, "client": client, "orchestrator": orchestrator,
            "project": primary,
            "projects": paths,
            "start_ms": min(starts) // MILLISECOND if starts else None,
            "end_ms": last_ms,
            "active_ms": active // MILLISECOND,
            **bucket,
        })
    return rows


def _matching_sessions(history, clause, args, agent=None):
    parts, values = [clause], list(args)
    if agent:
        parts.append("agent = ?")
        values.append(agent)
    where = " AND ".join(parts)
    found = set()
    for table in ("turns", "model_calls", "tool_calls"):
        for row in history.db.execute(f"SELECT DISTINCT agent, session_id FROM {table} WHERE {where}", values):
            found.add((row["agent"], row["session_id"]))
    return sorted(found)


def find_session(history, prefix, agent=None):
    if not prefix:
        return []
    found = _matching_sessions(history, "session_id = ?", [prefix], agent)
    if found:
        return found
    try:
        upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
    except ValueError:
        found = _matching_sessions(history, "session_id >= ?", [prefix], agent)
        return [(agent_name, session_id) for agent_name, session_id in found if session_id.startswith(prefix)]
    return _matching_sessions(history, "session_id >= ? AND session_id < ?", [prefix, upper], agent)


def all_session_ids(history):
    found = set()
    for table in ("turns", "model_calls", "tool_calls"):
        for (session_id,) in history.db.execute(f"SELECT DISTINCT session_id FROM {table}"):
            found.add(session_id)
    return found


def show_session(history, agent, session_id):
    turns, calls, tools = _session_usage(history, agent, session_id)
    by_turn = {}
    for turn in turns:
        by_turn[turn["id"]] = {
            "id": turn["id"], "origin": turn["origin"], "outcome": turn["outcome"],
            "project": turn["project"], "start_ns": turn["start_ns"], "end_ns": turn["end_ns"],
            "calls": [], "tools": [],
        }
    unfinished = {}
    orphan_none = {
        "id": None, "origin": None, "outcome": None, "project": None,
        "start_ns": None, "end_ns": None, "calls": [], "tools": [], "label": "no turn",
    }

    def orphan(turn_id):
        return unfinished.setdefault(turn_id, {
            "id": turn_id, "origin": None, "outcome": None, "project": None,
            "start_ns": None, "end_ns": None, "calls": [], "tools": [], "label": "unfinished",
        })

    def touch(item, start, end, project=None):
        if project:
            item["project"] = item["project"] or project
        if _known_ns(start):
            item["start_ns"] = start if item["start_ns"] is None else min(item["start_ns"], start)
        if _known_ns(end):
            item["end_ns"] = end if item["end_ns"] is None else max(item["end_ns"], end)

    for call in calls:
        if call["turn_id"] and call["turn_id"] in by_turn:
            by_turn[call["turn_id"]]["calls"].append(call)
        elif call["turn_id"]:
            item = orphan(call["turn_id"])
            item["calls"].append(call)
            touch(item, call["start_ns"], call["end_ns"], call["project"])
        else:
            orphan_none["calls"].append(call)
            touch(orphan_none, call["start_ns"], call["end_ns"], call["project"])
    for tool in tools:
        if tool["turn_id"] and tool["turn_id"] in by_turn:
            by_turn[tool["turn_id"]]["tools"].append(tool)
        elif tool["turn_id"]:
            item = orphan(tool["turn_id"])
            item["tools"].append(tool)
            touch(item, tool["start_ns"], tool["end_ns"])
        else:
            orphan_none["tools"].append(tool)
            touch(orphan_none, tool["start_ns"], tool["end_ns"])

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
        bucket["turns"] = 0 if item.get("label") else 1
        _finish_usage(bucket)
        start, end = item["start_ns"], item["end_ns"]
        return {
            "number": number,
            "id": item["id"],
            "origin": item["origin"],
            "outcome": item["outcome"] or item.get("label") or "unfinished",
            "project": item["project"],
            "start_ms": _start_ms(start),
            "end_ms": _end_ms(end),
            "models": [{"model": name, "calls": count} for name, count in sorted(models.items())],
            "tools": [tools_out[name] for name in sorted(tools_out)],
            **bucket,
        }

    ordered = sorted(by_turn.values(), key=lambda item: (item["start_ns"] or 0, item["id"] or ""))
    packed = [pack(item, index) for index, item in enumerate(ordered, 1)]
    for item in sorted(unfinished.values(), key=lambda row: (row["start_ns"] or 0, row["id"] or "")):
        packed.append(pack(item, None))
    if orphan_none["calls"] or orphan_none["tools"]:
        packed.append(pack(orphan_none, None))
    projects, latest, client, orchestrator = [], None, None, None
    rows = sorted(
        (*turns, *calls),
        key=lambda row: (row["end_ns"] or 0, row["start_ns"] or 0, row["id"] or ""),
    )
    for row in rows:
        if row["project"]:
            if row["project"] not in projects:
                projects.append(row["project"])
            latest = row["project"]
        client = client or row["client"]
        # A session can move, so this is where it ran last.
        orchestrator = row["orchestrator"] or orchestrator
    starts = [row["start_ns"] for row in (*turns, *calls) if _known_ns(row["start_ns"])]
    ends = [row["end_ns"] for row in (*turns, *calls, *tools) if _known_ns(row["end_ns"])]
    session = {
        "agent": agent, "session_id": session_id, "client": client, "orchestrator": orchestrator,
        "project": latest, "projects": projects,
        "start_ms": min(starts) // MILLISECOND if starts else None,
        "end_ms": max(ends) // MILLISECOND if ends else None,
        "turns": len(turns),
    }
    return session, packed


def unique_prefixes(session_ids):
    """Shortest unique prefix of each id, at least 8 characters."""
    ids = sorted(set(session_ids))
    chosen = {}
    for index, session_id in enumerate(ids):
        size = min(8, len(session_id))
        neighbors = []
        if index:
            neighbors.append(ids[index - 1])
        if index + 1 < len(ids):
            neighbors.append(ids[index + 1])
        while size < len(session_id) and any(other.startswith(session_id[:size]) for other in neighbors):
            size += 1
        chosen[session_id] = session_id[:size]
    return {session_id: chosen[session_id] for session_id in session_ids}


def folder_labels(paths):
    """Folder names, or full paths when two projects share a name."""
    names = {}
    shown = {}
    for path in paths:
        if not path:
            continue
        name = "".join(c for c in PurePath(path).name if c.isprintable())
        shown[path] = name or path
        names.setdefault(shown[path], set()).add(path)
    labels = {}
    for path in paths:
        if not path:
            labels[path] = None
            continue
        name = shown[path]
        labels[path] = path if path == "/" or len(names.get(name, ())) > 1 else name
    return labels
