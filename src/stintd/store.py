"""What stintd remembers between runs, in one SQLite file.

Everything learned from reading files is saved in one transaction: which events
were seen, the running totals, and the traces waiting to be sent. A crash leaves
either all of it or none of it.
"""

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from stintd import otlp
from stintd.events import DEFAULT_CONTENT

SCHEMA_VERSION = 2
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
""" + DAYS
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


def ready_at(event):
    """When an event is final enough to send, or None if more must be written first."""
    if event.type == "turn":
        return None if event.outcome is None else event.end_ns + TURN_SETTLES_NS
    if event.type == "model_call":
        if not event.complete:
            return event.end_ns + CALL_GIVES_UP_NS
        return event.end_ns + TURN_SETTLES_NS if event.tokens is None else event.end_ns
    return event.end_ns


def counts(event):
    """The counter increases an event causes, as (name, labels, amount)."""
    client = {"client": event.client} if event.type != "tool_call" and event.client else {}
    if event.type == "turn":
        return [("stintd.turns", {"agent": event.agent, **client, "origin": event.origin, "outcome": event.outcome}, 1)]
    if event.type != "model_call" or event.tokens is None:
        return []
    labels = {"agent": event.agent, **client, "model": event.model or "unknown"}
    tokens = event.tokens
    increases = [
        ("stintd.tokens", {**labels, "type": bucket}, getattr(tokens, bucket))
        for bucket in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output")
    ]
    increases.append(("stintd.cost.usd", labels, event.cost_nano_usd or 0))
    return [i for i in increases if i[2]]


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


class Store:
    def __init__(self, path, host, now_ns):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Create the file first, so SQLite never makes it readable by others.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self.host = host
        self.db = sqlite3.connect(path, timeout=10, isolation_level=None)
        self.db.execute("PRAGMA journal_mode = WAL")
        with self._transaction():
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in SCHEMA.split(";"):
                    self.db.execute(statement)
                self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                self.db.execute("INSERT INTO meta VALUES ('installed_ns', ?)", (now_ns,))
                self.db.execute("INSERT INTO meta VALUES ('dropped_spans', 0)")
            elif version == 1:
                # Usage from before this is missing from its days.
                self.db.execute(DAYS)
                self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        if version not in (0, 1, SCHEMA_VERSION):
            self.close()
            raise ValueError(f"{path} was written by a different version of stintd")
        self.installed_ns = self._meta("installed_ns")

    def close(self):
        self.db.close()

    def _transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        # A sqlite3 connection commits on success and rolls back on an exception.
        return self.db

    def _meta(self, key):
        return self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()[0]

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

    def record(self, files, now_ns, content=DEFAULT_CONTENT):
        """Save newly finished events. `files` holds (path, stat, events) tuples.

        `stat` is (size, time). It must be from before the file was read, so that a later write is
        noticed next time.
        """
        fresh = []
        with self._transaction():
            for path, stat, events in files:
                due = None
                for event in events:
                    when = ready_at(event)
                    if when is None:
                        continue
                    if when > now_ns:
                        due = min(when, due or when)
                        continue
                    added = self.db.execute(
                        "INSERT OR IGNORE INTO seen VALUES (?, ?, ?)", (event.agent, event.type, event.id)
                    )
                    if added.rowcount:
                        fresh.append(event)
                self.db.execute(
                    "INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?)",
                    (str(path), *stat, due),
                )
            self._count(fresh, now_ns)
            self._count_days(fresh)
            self._queue(fresh, content)
        return len(fresh)

    def _count(self, events, now_ns):
        for event in events:
            # Older usage is sent as traces only, or it would appear as today's.
            if event.end_ns < self.installed_ns:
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

    def _queue(self, events, content=DEFAULT_CONTENT):
        by_agent = {}
        for event in events:
            by_agent.setdefault(event.agent, []).append(event)
        for group in by_agent.values():
            self._insert(otlp.traces(group, self.host, content, SPANS_PER_REQUEST, BYTES_PER_REQUEST))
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

    def limit_content(self, mode):
        """Remove content that is no longer allowed from the traces still waiting."""
        with self._transaction():
            for (row_id,) in self.db.execute("SELECT id FROM outbox").fetchall():
                self._limit_row(row_id, mode)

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

    def trace_sent(self, row_id, now_ns):
        with self._transaction():
            self.db.execute("DELETE FROM outbox WHERE id = ?", (row_id,))
            self._sent("traces", now_ns)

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
