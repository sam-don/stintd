"""What stintd remembers between runs, in one SQLite file.

Everything learned from reading files is saved in one transaction: which events
were seen, the running totals, and the traces waiting to be sent. A crash leaves
either all of it or none of it.
"""

import json
import os
import sqlite3
import time
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from urllib.parse import quote

from stintd import inputs, otlp
from stintd.events import DEFAULT_CONTENT, Tokens, clean_event, clean_project, clean_text
from stintd.orchestrator import Origin, label, remember
from stintd.otlp import DEFAULT_PROJECT

SCHEMA_VERSION = 4
DAYS = """
CREATE TABLE days (
    day TEXT, agent TEXT, turns INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0, cost_nano_usd INTEGER DEFAULT 0,
    PRIMARY KEY (day, agent)
) WITHOUT ROWID;
"""
SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value) WITHOUT ROWID;
CREATE TABLE files (
    path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, due_ns INTEGER
) WITHOUT ROWID;
CREATE TABLE seen (agent TEXT, type TEXT, id TEXT, PRIMARY KEY (agent, type, id)) WITHOUT ROWID;
CREATE TABLE counters (
    name TEXT, labels TEXT, start_ns INTEGER, value INTEGER, sent INTEGER DEFAULT 0,
    PRIMARY KEY (name, labels)
) WITHOUT ROWID;
CREATE TABLE outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT, body BLOB, spans INTEGER,
    attempts INTEGER DEFAULT 0, next_try_ns INTEGER DEFAULT 0
);
CREATE TABLE roots (
    source TEXT, path TEXT, since_ns INTEGER, PRIMARY KEY (source, path)
) WITHOUT ROWID;
""" + DAYS
ROOTS = """
CREATE TABLE roots (
    source TEXT, path TEXT, since_ns INTEGER, PRIMARY KEY (source, path)
) WITHOUT ROWID;
"""
HISTORY = """
CREATE TABLE IF NOT EXISTS turns (
    agent TEXT NOT NULL, id TEXT NOT NULL, session_id TEXT NOT NULL,
    client TEXT, project TEXT,
    origin TEXT NOT NULL, outcome TEXT NOT NULL,
    start_ns INTEGER NOT NULL, end_ns INTEGER NOT NULL, orchestrator TEXT,
    PRIMARY KEY (agent, id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS turns_session ON turns (session_id, agent, end_ns);
CREATE INDEX IF NOT EXISTS turns_end ON turns (end_ns);
CREATE TABLE IF NOT EXISTS model_calls (
    agent TEXT NOT NULL, id TEXT NOT NULL, session_id TEXT NOT NULL, turn_id TEXT,
    client TEXT, project TEXT, model TEXT, provider TEXT, subagent_id TEXT,
    start_ns INTEGER NOT NULL, end_ns INTEGER NOT NULL,
    calls INTEGER NOT NULL, error INTEGER NOT NULL,
    input INTEGER, cache_read INTEGER, cache_write_5m INTEGER,
    cache_write_1h INTEGER, output INTEGER, reasoning INTEGER,
    cost_nano_usd INTEGER, orchestrator TEXT,
    PRIMARY KEY (agent, id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS model_calls_session ON model_calls (session_id, agent, end_ns);
CREATE INDEX IF NOT EXISTS model_calls_end ON model_calls (end_ns);
CREATE TABLE IF NOT EXISTS tool_calls (
    agent TEXT NOT NULL, id TEXT NOT NULL, session_id TEXT NOT NULL, turn_id TEXT,
    name TEXT NOT NULL, start_ns INTEGER NOT NULL, end_ns INTEGER NOT NULL,
    error INTEGER NOT NULL,
    PRIMARY KEY (agent, id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS tool_calls_session ON tool_calls (session_id, agent);
CREATE TABLE IF NOT EXISTS orchestrators (
    agent TEXT NOT NULL, session_id TEXT NOT NULL, orchestrator TEXT NOT NULL, since_ns INTEGER NOT NULL,
    PRIMARY KEY (agent, session_id)
) WITHOUT ROWID;
"""
# Saved calls that have only the input or only the output of a period, because metrics can send them apart.
# Nothing else that was saved is ever changed. Version 4 did not always have this table.
HALVES = "CREATE TABLE IF NOT EXISTS halves (agent TEXT, id TEXT, PRIMARY KEY (agent, id)) WITHOUT ROWID"
SPANS_PER_REQUEST = 200
# Many web servers refuse more than 1 MB unless told otherwise.
BYTES_PER_REQUEST = 900_000
MAX_OUTBOX_BYTES = 64 * 1024 * 1024
SECOND = 1_000_000_000
# A turn is sent once, so wait in case a finished reply continues.
TURN_SETTLES_NS = 30 * SECOND
# A model call without an ending is sent after this long, or a crash would lose it.
CALL_GIVES_UP_NS = 600 * SECOND


@dataclass(frozen=True)
class Counter:
    name: str
    labels: dict
    start_ns: int
    value: int
    # The value the backend last accepted, or 0.
    sent: int


def better(new, old):
    return _better(new, old)


def _better(new, old):
    """Whether `new` should replace `old` when both copies are read together."""
    if new.type == "model_call" and old.type == "model_call" and new.complete != old.complete:
        return new.complete
    if new.type == "turn" and old.type == "turn" and (new.outcome is None) != (old.outcome is None):
        return new.outcome is not None
    if new.type == "model_call" and old.type == "model_call":
        new_tokens = new.tokens.total if new.tokens else -1
        old_tokens = old.tokens.total if old.tokens else -1
        if new_tokens != old_tokens:
            return new_tokens > old_tokens
        if (new.cost_nano_usd is None) != (old.cost_nano_usd is None):
            # One of them can know more about the price, such as the service tier.
            return new.cost_nano_usd is not None
    if new.end_ns is None or old.end_ns is None:
        return old.end_ns is None and new.end_ns is not None
    # Equal copies keep the one already chosen, so a fork cannot overwrite the original.
    return new.end_ns > old.end_ns


def ready_at(event):
    """When an event is final enough to send, or None if more must be written first."""
    if event.type == "turn":
        return None if event.outcome is None else event.end_ns + TURN_SETTLES_NS
    if event.type == "model_call":
        if not event.complete:
            return event.end_ns + CALL_GIVES_UP_NS
        return event.end_ns + TURN_SETTLES_NS if event.tokens is None else event.end_ns
    return event.end_ns


def is_half(event):
    """Whether this is a call from metrics without its input or its output. Only those have such an id and an open end."""
    return event.type == "model_call" and not event.complete and event.id.startswith("otlp:")


def counts(event):
    """The counter increases an event causes, as (name, labels, amount)."""
    if event.type == "tool_call":
        return []
    # A label is left out when its value is not known.
    where = {name: value for name in ("client", "orchestrator") if (value := getattr(event, name))}
    if event.type == "turn":
        return [("stintd.turns", {"agent": event.agent, **where, "origin": event.origin, "outcome": event.outcome}, 1)]
    if event.type != "model_call" or event.tokens is None:
        return []
    labels = {"agent": event.agent, **where, "model": event.model or "unknown"}
    tokens = event.tokens
    increases = [
        ("stintd.tokens", {**labels, "type": bucket}, getattr(tokens, bucket))
        for bucket in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output")
    ]
    # A known zero is a real cost. An unknown price creates no cost series.
    if event.cost_nano_usd is not None:
        increases.append(("stintd.cost.usd", labels, event.cost_nano_usd))
    return [i for i in increases if i[2] or i[0] == "stintd.cost.usd"]


def saved_origins(db):
    return {(agent, session_id): Origin(orchestrator, since_ns) for agent, session_id, orchestrator, since_ns in db.execute(
        "SELECT agent, session_id, orchestrator, since_ns FROM orchestrators")}


def local_day(at_ns):
    return time.strftime("%Y-%m-%d", time.localtime(at_ns // SECOND))


def day_usage(path, day):
    """What each agent used on a day, as {agent: {...}}. Safe while the service runs."""
    db = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=1)
    try:
        rows = db.execute("SELECT agent, turns, tokens, cost_nano_usd FROM days WHERE day = ? ORDER BY agent", (day,))
        return {agent: {"turns": turns, "tokens": tokens, "cost_usd": cost / 1e9} for agent, turns, tokens, cost in rows}
    finally:
        db.close()


def _holds(path, root):
    path, root = Path(path), Path(root)
    return path == root or path.is_relative_to(root)


def _guess_root(path):
    """The data root a saved file belonged to, when no configured source owns it."""
    path = Path(path)
    parts = path.parts
    if "projects" in parts:
        index = max(i for i, part in enumerate(parts) if part == "projects")
        root = Path(*parts[: index + 1])
        source = "claude-cowork" if "local-agent-mode-sessions" in parts else "claude"
        return source, root
    if "brain" in parts:
        index = max(i for i, part in enumerate(parts) if part == "brain")
        # <T3 state>/providers/antigravity/<instance>/antigravity-acp/brain
        if parts[max(0, index - 4) : index - 2] == ("providers", "antigravity") and parts[index - 1] == "antigravity-acp":
            return "antigravity-acp", Path(*parts[: index - 2])
        root = Path(*parts[: index + 1])
        source = "antigravity-app" if "antigravity" in parts and "antigravity-cli" not in parts else "antigravity"
        return source, root
    if "agent-host" in parts and "sessions" in parts:
        index = max(i for i, part in enumerate(parts) if part == "sessions")
        return "grok", Path(*parts[: index + 1])
    if path.name in ("state.vscdb", "state.vscdb-wal") or "globalStorage" in parts:
        if "globalStorage" in parts:
            index = max(i for i, part in enumerate(parts) if part == "globalStorage")
            return "grok-app", Path(*parts[: index + 1])
    if path.name in ("opencode.db", "opencode.db-wal"):
        return "opencode", path.parent
    return None


class Store:
    def __init__(self, path, host, now_ns, sources=None):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Create the file first, so SQLite never makes it readable by others.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self.host = host
        self.attributes = {}
        self.sources = list(sources or [])
        # When live detection last saw each session run in neither orchestrator.
        self._cleared = {}
        self.db = sqlite3.connect(path, timeout=10, isolation_level=None)
        self.db.execute("PRAGMA journal_mode = WAL")
        with self._transaction():
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in (SCHEMA + HISTORY).split(";"):
                    if statement.strip():
                        self.db.execute(statement)
                self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                self.db.execute("INSERT INTO meta VALUES ('installed_ns', ?)", (now_ns,))
                self.db.execute("INSERT INTO meta VALUES ('dropped_spans', 0)")
                self.db.execute("INSERT INTO meta VALUES ('roots_ready', 0)")
            elif version in (1, 2):
                if version == 1:
                    # Usage from before this is missing from its days.
                    self.db.execute(DAYS)
                self._upgrade_to_v3()
            elif version in (3, SCHEMA_VERSION) and not all(
                self._has_table(name) for name in ("turns", "model_calls", "tool_calls")
            ):
                # A version 3 database from before local history: keep roots, rebuild files.
                self._ensure_history()
                self.db.execute("DELETE FROM files")
            if version in (1, 2, 3):
                self._upgrade_to_v4()
            if version in (0, 1, 2, 3, SCHEMA_VERSION):
                self.db.execute(HALVES)
        if version not in (0, 1, 2, 3, SCHEMA_VERSION):
            self.close()
            raise ValueError(f"{path} was written by a different version of stintd")
        self.installed_ns = self._meta("installed_ns")
        self._load_identity(host)

    def close(self):
        self.db.close()

    def _transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        # A sqlite3 connection commits on success and rolls back on an exception.
        return self.db

    def _has_table(self, name):
        return self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone() is not None

    def _ensure_history(self):
        for statement in HISTORY.split(";"):
            if statement.strip():
                self.db.execute(statement)

    def _upgrade_to_v3(self):
        """Add roots and identity, then clear files so history can be rebuilt."""
        exists = self.db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'roots'").fetchone()
        if not exists:
            self.db.execute(ROOTS)
        if self.db.execute("SELECT 1 FROM meta WHERE key = 'identity'").fetchone() is None:
            self.db.execute(
                "INSERT INTO meta VALUES ('identity', ?)",
                (json.dumps({"host": self.host, "attributes": {}}, sort_keys=True),),
            )
        self._fill_roots_from_files()
        self._ensure_history()
        self.db.execute("DELETE FROM files")
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('roots_ready', 1)")

    def _upgrade_to_v4(self):
        """Add the orchestrator. Saved rows and totals stay as they are, with an unknown orchestrator."""
        self._ensure_history()
        for table in ("turns", "model_calls"):
            if "orchestrator" not in {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN orchestrator TEXT")
        self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _fill_roots_from_files(self):
        """Record roots the previous version was already reading.

        Default locations keep installation time even when they have no files.
        A configured custom directory is recorded only when saved files belong to it.
        """
        from stintd.sources import default_sources

        installed = self.db.execute("SELECT value FROM meta WHERE key = 'installed_ns'").fetchone()[0]
        known = {(source, path) for source, path in self.db.execute("SELECT source, path FROM roots")}
        files = [Path(path) for (path,) in self.db.execute("SELECT path FROM files")]
        # Those versions could not read grok-sdk, codex, copilot-cli, gemini-cli or antigravity-acp, only one instance of the last that
        # the user had added to antigravity. So their older usage must not count as today's.
        newer = ("antigravity-acp", "grok-sdk", "codex", "copilot-cli", "gemini-cli")
        defaults = [source for source in default_sources() if source.id not in newer]
        default_roots = {str(source.root) for source in defaults}
        customs = [
            source for source in self.sources
            if str(getattr(source, "root", "")) not in default_roots
        ]

        def remember(source, root):
            if source in newer:
                return
            key = (source, str(root))
            if key not in known:
                self.db.execute("INSERT INTO roots VALUES (?, ?, ?)", (*key, installed))
                known.add(key)

        def deepest(path, sources):
            owned = [source for source in sources if _holds(path, source.root)]
            return max(owned, key=lambda source: len(Path(source.root).parts)) if owned else None

        for source in defaults:
            remember(source.id, source.root)
        unmatched = []
        for path in files:
            owner = deepest(path, defaults)
            if owner:
                remember(owner.id, owner.root)
            else:
                unmatched.append(path)
        for path in unmatched:
            guessed = _guess_root(path)
            owner = deepest(path, customs)
            # A new parent must not claim files that belong to a deeper existing root.
            if guessed and owner and len(Path(guessed[1]).parts) >= len(Path(owner.root).parts):
                remember(*guessed)
            elif owner:
                remember(getattr(owner, "id", owner.agent), owner.root)
            elif guessed:
                remember(*guessed)

    def _load_identity(self, fallback):
        row = self.db.execute("SELECT value FROM meta WHERE key = 'identity'").fetchone()
        if row is None:
            self.host, self.attributes = fallback, {}
            self.db.execute(
                "INSERT INTO meta VALUES ('identity', ?)",
                (json.dumps({"host": fallback, "attributes": {}}, sort_keys=True),),
            )
            return
        saved = json.loads(row[0])
        self.host = saved.get("host") or fallback
        self.attributes = dict(saved.get("attributes") or {})

    def _meta(self, key):
        return self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()[0]

    def _roots_ready(self):
        row = self.db.execute("SELECT value FROM meta WHERE key = 'roots_ready'").fetchone()
        return bool(row and row[0])

    @property
    def dropped_spans(self):
        return self._meta("dropped_spans")

    def needs_reading(self, path, stat, now_ns):
        row = self.db.execute("SELECT size, mtime_ns, due_ns FROM files WHERE path = ?", (str(path),)).fetchone()
        if row is None or row[:2] != stat:
            return True
        return row[2] is not None and row[2] <= now_ns

    def forget_file(self, path):
        """The file is gone, so nothing more can come from it."""
        self.db.execute("DELETE FROM files WHERE path = ?", (str(path),))

    def postpone_file(self, path, due_ns):
        """The file could not be read, so do not try again at once."""
        self.db.execute("UPDATE files SET due_ns = ? WHERE path = ?", (due_ns, str(path)))

    def due(self):
        """Unchanged files that will have something ready, as {path: time}."""
        return dict(self.db.execute("SELECT path, due_ns FROM files WHERE due_ns IS NOT NULL"))

    def ensure_roots(self, sources, now_ns):
        """Record when each data root was first seen. Existing roots keep their time."""
        known = {(source, path): since for source, path, since in self.db.execute("SELECT source, path, since_ns FROM roots")}
        ready = self._roots_ready()
        with self._transaction():
            for source in sources:
                key = (getattr(source, "id", source.agent), str(source.root))
                if key in known:
                    continue
                # The first look of a fresh database keeps installation time. After that,
                # a directory that was not already recorded starts counting now, even if
                # an older nested root has files under it.
                since = self.installed_ns if not ready else now_ns
                self.db.execute("INSERT INTO roots VALUES (?, ?, ?)", (*key, since))
                known[key] = since
            if not ready:
                self.db.execute("INSERT OR REPLACE INTO meta VALUES ('roots_ready', 1)")

    def use_inputs(self, chosen, now_ns, sources=()):
        """Remember since when each agent is counted from which input. `chosen` holds what the user picked."""
        saved = inputs.load(self.db)
        periods = inputs.changed(saved, chosen, now_ns, inputs.readers(sources), partial(inputs.received_since, self.db))
        if periods != saved:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (inputs.KEY, json.dumps(periods, sort_keys=True)))

    def input_periods(self):
        return inputs.load(self.db)

    def current_inputs(self):
        """{agent: input} for the agents that do not simply have their default."""
        return {agent: spans[-1][1] for agent, spans in self.input_periods().items()}

    def origins(self):
        """What ran each session, as {(agent, session id): Origin}."""
        return saved_origins(self.db)

    def save_origins(self, found, now_ns):
        """Remember what runs each session, because its last events are saved after it ends.

        That a session runs in neither is only remembered until the service stops.
        """
        cleaned = {tuple(map(clean_text, key)): origin for key, origin in found.items()}
        for key, origin in cleaned.items():
            if origin.orchestrator is None:
                self._cleared[key] = now_ns
            else:
                self._cleared.pop(key, None)
        known = self.origins()
        joined = remember(known, cleaned)
        if joined == known:
            return
        with self._transaction():
            self.db.executemany(
                "DELETE FROM orchestrators WHERE agent = ? AND session_id = ?", known.keys() - joined.keys())
            self.db.executemany(
                "INSERT OR REPLACE INTO orchestrators VALUES (?, ?, ?, ?)",
                [(*key, origin.orchestrator, origin.since_ns) for key, origin in joined.items() if known.get(key) != origin],
            )

    def _root_times(self):
        return list(self.db.execute("SELECT path, since_ns FROM roots"))

    def since_ns(self, path, roots=None):
        """When metrics from this file start counting. Unknown files use installation."""
        path = Path(path)
        rows = self._root_times() if roots is None else roots
        owned = [(root, since) for root, since in rows if path == Path(root) or path.is_relative_to(root)]
        if not owned:
            return self.installed_ns
        return max(owned, key=lambda item: len(Path(item[0]).parts))[1]

    def rewrite_waiting(self, content, project, host, attributes, now_ns):
        """Apply identity, content privacy, and project privacy to waiting traces in one pass."""
        attributes = dict(attributes or {})
        identity_changed = host != self.host or attributes != self.attributes
        host_changed = host != self.host
        privacy = content is not None and project is not None
        if not identity_changed and not privacy:
            return False
        with self._transaction():
            for (row_id,) in self.db.execute("SELECT id FROM outbox").fetchall():
                body = self.db.execute("SELECT body FROM outbox WHERE id = ?", (row_id,)).fetchone()[0]
                rewritten = otlp.rewrite(
                    body,
                    content if privacy else "full",
                    project if privacy else "full",
                    host if identity_changed else None,
                    attributes if identity_changed else None,
                )
                if rewritten != body:
                    self.db.execute("UPDATE outbox SET body = ? WHERE id = ?", (rewritten, row_id))
            if host_changed:
                self._restart_counters(now_ns)
            if identity_changed:
                self.db.execute(
                    "INSERT OR REPLACE INTO meta VALUES ('identity', ?)",
                    (json.dumps({"host": host, "attributes": attributes}, sort_keys=True),),
                )
        if identity_changed:
            self.host, self.attributes = host, attributes
        return identity_changed

    def _restart_counters(self, now_ns):
        sent_ns = self.metrics_sent_ns()
        rows = self.db.execute("SELECT name, labels, start_ns, value, sent FROM counters").fetchall()
        for name, labels, start_ns, value, sent in rows:
            left = value - sent
            start = max(start_ns, sent_ns) if sent > 0 else start_ns
            if left == 0 and not (name == "stintd.cost.usd" and value == 0):
                self.db.execute("DELETE FROM counters WHERE name = ? AND labels = ?", (name, labels))
            else:
                self.db.execute(
                    "UPDATE counters SET start_ns = ?, value = ?, sent = 0 WHERE name = ? AND labels = ?",
                    (start, left, name, labels),
                )

    def record(self, files, now_ns, content=DEFAULT_CONTENT, copies=None, project_path=DEFAULT_PROJECT, hints=None):
        """Save newly finished events. `files` holds (path, stat, events) tuples.

        `stat` is (size, time). It must be from before the file was read, so that a later write is
        noticed next time. `copies` maps (agent, type, id) to every path that held that event.
        `hints` maps (agent, type, id) to a fallback orchestrator used only when a session has no
        saved origin and live detection did not see it run in neither orchestrator since the event started.
        """
        fresh = []
        chosen = {}
        origins = self.origins()
        for key, seen_ns in self._cleared.items():
            origins.setdefault(key, Origin(None, seen_ns=seen_ns))
        cleaned_hints = {tuple(map(clean_text, key)): value for key, value in (hints or {}).items()}
        paths_for = {key: list(paths) for key, paths in (copies or {}).items()}
        with self._transaction():
            for path, stat, events in files:
                due = None
                for event in events:
                    event = clean_event(event)
                    when = ready_at(event)
                    if when is None:
                        continue
                    if when > now_ns:
                        due = min(when, due or when)
                        continue
                    key = (event.agent, event.type, event.id)
                    paths_for.setdefault(key, [])
                    if path not in paths_for[key]:
                        paths_for[key].append(path)
                    previous = chosen.get(key)
                    if previous is None or _better(event, previous):
                        chosen[key] = event
                self.db.execute(
                    "INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?)",
                    (str(path), *stat, due),
                )
            for key, event in chosen.items():
                event = label(event, origins, cleaned_hints)
                self._save_history(event)
                added = self.db.execute(
                    "INSERT OR IGNORE INTO seen VALUES (?, ?, ?)", (event.agent, event.type, event.id)
                )
                if added.rowcount:
                    fresh.append((event, paths_for.get(key) or []))
                    if is_half(event):
                        self.db.execute("INSERT INTO halves VALUES (?, ?)", (event.agent, event.id))
                elif event.type == "model_call" and event.complete and (rest := self._add_half(event)):
                    fresh.append((rest, paths_for.get(key) or []))
            self._count(fresh, now_ns)
            self._count_days([event for event, _ in fresh])
            self._queue([event for event, _ in fresh], content, project_path)
        return len(fresh)

    def _add_half(self, event):
        """Complete a saved half, once. Return a call with only what was missing, or None if that is nothing.

        Counting and sending just the difference keeps every sum right, whether or not the first half was sent.
        """
        key = event.agent, event.id
        if not event.tokens or not self.db.execute("DELETE FROM halves WHERE agent = ? AND id = ?", key).rowcount:
            return None
        was = self.db.execute("SELECT input, output, calls FROM model_calls WHERE agent = ? AND id = ?", key).fetchone()
        now = event.tokens.input, event.tokens.output, event.calls
        read, written, calls = (max(0, new - old) for new, old in zip(now, was))
        if not (read or written or calls):
            return None
        self.db.execute("UPDATE model_calls SET input = input + ?, output = output + ?, calls = calls + ? "
                        "WHERE agent = ? AND id = ?", (read, written, calls, *key))
        # Its span needs an id of its own, or a backend would keep one of the two, or count one twice.
        return replace(event, id=f"{event.id}:rest", tokens=Tokens(read, output=written, reasoning=None), calls=calls)

    def _save_history(self, event):
        """Keep one metadata row per finished event. Only an unknown project can be filled later."""
        event = clean_event(event)
        project = clean_project(getattr(event, "project", None))
        if event.type == "turn":
            self.db.execute(
                "INSERT INTO turns VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (agent, id) DO UPDATE SET project = excluded.project "
                "WHERE project IS NULL AND excluded.project IS NOT NULL",
                (clean_text(event.agent), clean_text(event.id), clean_text(event.session_id),
                 clean_text(event.client), project, clean_text(event.origin), clean_text(event.outcome),
                 event.start_ns, event.end_ns, clean_text(event.orchestrator)),
            )
        elif event.type == "model_call":
            tokens = event.tokens
            buckets = (None,) * 6 if tokens is None else (
                tokens.input, tokens.cache_read, tokens.cache_write_5m,
                tokens.cache_write_1h, tokens.output, tokens.reasoning,
            )
            self.db.execute(
                "INSERT INTO model_calls VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (agent, id) DO UPDATE SET project = excluded.project "
                "WHERE project IS NULL AND excluded.project IS NOT NULL",
                (clean_text(event.agent), clean_text(event.id), clean_text(event.session_id),
                 clean_text(event.turn_id), clean_text(event.client), project,
                 clean_text(event.model), clean_text(event.provider), clean_text(event.subagent_id),
                 event.start_ns, event.end_ns, event.calls, int(event.error), *buckets, event.cost_nano_usd,
                 clean_text(event.orchestrator)),
            )
        elif event.type == "tool_call":
            self.db.execute(
                "INSERT OR IGNORE INTO tool_calls VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (clean_text(event.agent), clean_text(event.id), clean_text(event.session_id),
                 clean_text(event.turn_id), clean_text(event.name),
                 event.start_ns, event.end_ns, int(event.error)),
            )

    def mark_history_complete(self, now_ns):
        """Remember that every source has been looked at once."""
        if self.db.execute("SELECT 1 FROM meta WHERE key = 'history_complete_ns'").fetchone() is None:
            self.db.execute("INSERT INTO meta VALUES ('history_complete_ns', ?)", (now_ns,))

    def _count(self, events, now_ns):
        roots = self._root_times()
        since_for = {}
        for event, paths in events:
            # Count the event if any copy belongs to a root where it already counts.
            times = []
            for path in paths:
                key = str(path)
                if key not in since_for:
                    since_for[key] = self.since_ns(path, roots)
                times.append(since_for[key])
            since = min(times, default=self.installed_ns)
            if event.end_ns < since:
                continue
            for name, labels, amount in counts(event):
                self.db.execute(
                    "INSERT INTO counters (name, labels, start_ns, value) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT DO UPDATE SET value = value + excluded.value",
                    (name, json.dumps(labels, sort_keys=True), now_ns - SECOND, amount),
                )

    def _count_days(self, events):
        """Add to the days on which things happened, however long ago."""
        for event in events:
            if event.type == "turn":
                amounts = 1, 0, 0
            elif event.type == "model_call" and event.tokens:
                amounts = 0, event.tokens.total, event.cost_nano_usd or 0
            else:
                continue
            self.db.execute(
                "INSERT INTO days VALUES (?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET turns = turns + excluded.turns, "
                "tokens = tokens + excluded.tokens, cost_nano_usd = cost_nano_usd + excluded.cost_nano_usd",
                (local_day(event.end_ns), event.agent, *amounts),
            )

    def _queue(self, events, content=DEFAULT_CONTENT, project_path=DEFAULT_PROJECT):
        by_agent = {}
        for event in events:
            by_agent.setdefault(event.agent, []).append(event)
        for group in by_agent.values():
            self._insert(otlp.traces(
                group, self.host, content, SPANS_PER_REQUEST, BYTES_PER_REQUEST, self.attributes, project_path,
            ))
        size = self.db.execute("SELECT coalesce(sum(length(body)), 0) FROM outbox").fetchone()[0]
        if size > MAX_OUTBOX_BYTES:
            # Content goes first, because a turn without its text is better than no turn.
            for (row_id,) in self.db.execute("SELECT id FROM outbox ORDER BY id").fetchall():
                size -= self._limit_row(row_id, DEFAULT_CONTENT)
                if size <= MAX_OUTBOX_BYTES:
                    break
        for row_id, length, spans in self.db.execute(
            "SELECT id, length(body), spans FROM outbox ORDER BY id"
        ).fetchall():
            if size <= MAX_OUTBOX_BYTES:
                break
            self._drop(row_id, spans)
            size -= length

    def _insert(self, requests):
        self.db.executemany("INSERT INTO outbox (body, spans) VALUES (?, ?)", requests)

    def _limit_row(self, row_id, mode):
        """Remove content from one request. Return how many bytes that saved."""
        body = self.db.execute("SELECT body FROM outbox WHERE id = ?", (row_id,)).fetchone()[0]
        limited = otlp.limit_content(body, mode)
        if limited != body:
            self.db.execute("UPDATE outbox SET body = ? WHERE id = ?", (limited, row_id))
        return len(body) - len(limited)

    def _drop(self, row_id, spans):
        self.db.execute("DELETE FROM outbox WHERE id = ?", (row_id,))
        self.db.execute("UPDATE meta SET value = value + ? WHERE key = 'dropped_spans'", (spans,))

    def next_trace(self, now_ns):
        """The next (id, body, spans, attempts) that is due, or None.

        One that failed goes behind the others, so it cannot block them.
        """
        return self.db.execute(
            "SELECT id, body, spans, attempts FROM outbox WHERE next_try_ns <= ? "
            "ORDER BY attempts, id LIMIT 1", (now_ns,)
        ).fetchone()

    def next_trace_ns(self):
        """When the next trace is due, or None."""
        return self.db.execute("SELECT min(next_try_ns) FROM outbox").fetchone()[0]

    def try_now(self):
        """Forget earlier failures, because the settings changed."""
        self.db.execute("UPDATE outbox SET attempts = 0, next_try_ns = 0")

    def waiting_spans(self):
        return self.db.execute("SELECT coalesce(sum(spans), 0) FROM outbox").fetchone()[0]

    def _sent(self, signal, now_ns):
        """Remember when a backend last accepted something, for `stintd doctor`."""
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"{signal}_sent_ns", now_ns))

    def metrics_sent_ns(self):
        row = self.db.execute("SELECT value FROM meta WHERE key = 'metrics_sent_ns'").fetchone()
        return row[0] if row else 0

    def traces_accepted(self, identity):
        """Whether this server, path, encoding and compression have accepted a trace request."""
        row = self.db.execute("SELECT value FROM meta WHERE key = 'traces_accepted'").fetchone()
        return bool(row and row[0] == identity)

    def trace_sent(self, row_id, now_ns, accepted=None):
        with self._transaction():
            self.db.execute("DELETE FROM outbox WHERE id = ?", (row_id,))
            self._sent("traces", now_ns)
            if accepted:
                self.db.execute("INSERT OR REPLACE INTO meta VALUES ('traces_accepted', ?)", (accepted,))

    def trace_too_large(self, row_id, body):
        """Replace a request with smaller ones. Return whether that was possible."""
        requests = otlp.smaller(body)
        if requests:
            with self._transaction():
                self.db.execute("DELETE FROM outbox WHERE id = ?", (row_id,))
                self._insert(requests)
        return bool(requests)

    def backing_off(self, now_ns):
        """Whether the last try failed, so that sending should wait."""
        return (self.db.execute("SELECT max(next_try_ns) FROM outbox").fetchone()[0] or 0) > now_ns

    def trace_refused(self, row_id, spans):
        with self._transaction():
            self._drop(row_id, spans)

    def trace_failed(self, row_id, next_try_ns):
        """Try nothing until then, because the others go to the same place."""
        with self._transaction():
            self.db.execute("UPDATE outbox SET attempts = attempts + 1 WHERE id = ?", (row_id,))
            self.db.execute("UPDATE outbox SET next_try_ns = ?", (next_try_ns,))

    def counters(self):
        return [
            Counter(name, json.loads(labels), start_ns, value, sent)
            for name, labels, start_ns, value, sent in self.db.execute(
                "SELECT name, labels, start_ns, value, sent FROM counters ORDER BY name, labels"
            )
        ]

    def counters_sent(self, counters, now_ns):
        with self._transaction():
            self._sent("metrics", now_ns)
            self.db.executemany(
                "UPDATE counters SET sent = ? WHERE name = ? AND labels = ?",
                [(c.value, c.name, json.dumps(c.labels, sort_keys=True)) for c in counters],
            )
