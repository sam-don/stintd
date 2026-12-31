"""Turn OpenCode 2 sessions into events.

All sessions are in one SQLite database. Each model call is a row, its tools are
beside it, and an `idle` row marks the end of a turn. The formats are in OpenCode's
packages/schema/src/session-message.ts.
"""

import json
import os
import sqlite3
from dataclasses import dataclass, field, replace
from pathlib import Path

from stintd.events import DEFAULT_CONTENT, ModelCall, Tokens, ToolCall, Turn, clean_project
from stintd.pricing import cost_nano_usd, resolve
from stintd.processes import PROC
from stintd.source import Source, home_dir
from stintd.transcript import Subagent, Transcript, as_count, as_dict, as_json_text, as_text, clip, read_only

AGENT = "opencode"
NAME = "opencode.db"
MILLISECOND = 1_000_000
MAX_DEPTH = 10
OUTCOMES = {"succeeded": "completed", "failed": "error", "interrupted": "interrupted"}
# Rows that only record a changed setting.
SETTINGS = {"agent-switched", "model-switched", "location-switched"}


@dataclass
class _Turn:
    id: str
    start_ns: int
    end_ns: int
    human: bool = False
    outcome: str | None = None
    prompts: list = field(default_factory=list)
    calls: list = field(default_factory=list)
    tools: list = field(default_factory=list)
    last_finish: str | None = None
    # The row that ended it, or None while more can follow.
    ended_at: int | None = None

    def ids(self):
        return {("turn", self.id), *((e.type, e.id) for e in (*self.calls, *self.tools))}


@dataclass
class _Session:
    """What is remembered about a session between looks."""

    seen: tuple | None = None
    # Everything up to this row is saved.
    after: int = -1
    # Whether it marks the end of turns. Sessions from OpenCode 1 do not.
    marks: bool = False
    # Unsaved events that only need time to pass.
    waiting: bool = False
    turns: list = field(default_factory=list)


def _tokens(value):
    value, cache = as_dict(value), as_dict(as_dict(value).get("cache"))
    reasoning = as_count(value.get("reasoning"))
    return Tokens(
        input=as_count(value.get("input")),
        cache_read=as_count(cache.get("read")),
        # OpenCode does not say how long they last.
        cache_write_5m=as_count(cache.get("write")),
        # OpenCode counts reasoning apart from output.
        output=as_count(value.get("output")) + reasoning,
        reasoning=reasoning,
    )


def _user_price_matched(model, provider):
    """Whether a user entry or alias matched, including a dangling alias."""
    _, source, rule, _ = resolve(model, provider)
    return source == "user" or "alias" in rule or rule.startswith("exact user")


def _cost(model, tokens, recorded, at_ns, provider=None):
    known = cost_nano_usd(model, tokens, provider=provider, at_ns=at_ns)
    if known is not None:
        return known
    # A matched user entry or alias is final, even when a needed rate is missing
    # or the alias dangles. A bundled match with a missing rate still falls back
    # to OpenCode's positive figure, as it did before user prices.
    if _user_price_matched(model, provider):
        return None
    if type(recorded) in (int, float) and 0 < recorded < 1e6:
        # OpenCode's own figure. Zero can also mean that it has no price.
        return round(recorded * 1e9)
    return None


def _load(data):
    try:
        return as_dict(json.loads(data))
    except (ValueError, TypeError, RecursionError):
        return {}


def _text_parts(value):
    if isinstance(value, str):
        return [clip(value)] if value else []
    if not isinstance(value, list):
        return []
    return [clip(p["text"]) for p in (as_dict(item) for item in value) if p.get("type") == "text" and as_text(p.get("text"))]


class Follower:
    """Reads the sessions that changed, keeping only the content allowed by `content`."""

    # It holds little, and starting again means reading every session.
    keep = True

    def __init__(self, path, content=DEFAULT_CONTENT):
        self.path = Path(path)
        self.content = content
        self.keep_messages = content in ("no_tool_content", "full")
        self.keep_tools = content == "full"
        self.sessions = {}
        self.links = {}
        self.directories = {}
        self.switches = {}

    def update(self):
        out = Transcript(NAME)
        try:
            with read_only(self.path) as db:
                tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                if not {"session_v2", "session_message", "event_sequence"} <= tables:
                    raise ValueError(f"cannot read {self.path}: stintd needs OpenCode 2")
                self.has_parts = "session_part" in tables
                columns = {row[1] for row in db.execute("PRAGMA table_info(session_v2)")}
                title_col = "s.title" if "title" in columns and self.keep_messages else "NULL"
                directory_col = "s.directory" if "directory" in columns else "NULL"
                rows = db.execute(
                    f"SELECT s.id, s.parent_id, s.fork_session_id, s.agent, {title_col}, s.time_updated, e.seq, {directory_col} "
                    "FROM session_v2 s LEFT JOIN event_sequence e ON e.aggregate_id = s.id ORDER BY s.id"
                ).fetchall()
                self.about = {
                    row[0]: (row[1], row[2], row[3], as_text(row[4]) if self.keep_messages else None)
                    for row in rows
                }
                self.directories = {row[0]: as_text(row[7]) for row in rows}
                self.sessions = {i: self.sessions.get(i, _Session()) for i in self.about}
                kept_switches = {}
                for session_id, *_, updated, sequence in rows:
                    session = self.sessions[session_id]
                    if session.seen == (updated, sequence) and not session.waiting:
                        session.turns = []
                        kept_switches[session_id] = self.switches.get(session_id, [])
                        continue
                    kept_switches[session_id] = self._switches(db, session_id)
                    self.switches = kept_switches
                    session.turns = self._read(db, session_id, session)
                    session.seen = updated, sequence
                    self._add(out, db, session_id, session.turns)
                self.switches = kept_switches
        except sqlite3.Error as error:
            raise ValueError(f"cannot read {self.path}: {error}") from None
        return out

    def _switches(self, db, session_id):
        """Every location change, including those already saved."""
        found = []
        for created, data in db.execute(
            "SELECT time_created, data FROM session_message "
            "WHERE session_id = ? AND type = 'location-switched' ORDER BY seq",
            (session_id,),
        ):
            row = _load(data)
            location = as_text(as_dict(row.get("location")).get("directory"))
            previous = as_text(as_dict(as_dict(row.get("previous")).get("location")).get("directory"))
            found.append((created * MILLISECOND, location, previous))
        return found

    def _project_at(self, session_id, start_ns):
        switches = self.switches.get(session_id) or []
        if not switches:
            return clean_project(self.directories.get(session_id))
        chosen = False
        for when, location, _previous in switches:
            if when <= start_ns:
                chosen = location
            else:
                break
        if chosen is not False:
            # The latest applicable switch is the project, even when it cannot be read.
            return clean_project(chosen)
        return clean_project(switches[0][2])

    def _read(self, db, session_id, session):
        """The turns in rows that are not saved yet."""
        tools, texts = {}, {}
        if self.has_parts:
            kinds = "('tool', 'text')" if self.keep_messages else "('tool')"
            for message, kind, data in db.execute(
                f"SELECT p.message_id, p.type, p.data FROM session_part p JOIN session_message m ON m.id = p.message_id "
                f"WHERE p.session_id = ? AND p.type IN {kinds} AND m.seq > ? ORDER BY p.message_id, p.ordinal",
                (session_id, session.after),
            ):
                (tools if kind == "tool" else texts).setdefault(message, []).append(data)
        turns, turn, last = [], None, session.after
        for row_id, kind, seq, created, updated, data in db.execute(
            "SELECT id, type, seq, time_created, time_updated, data FROM session_message "
            "WHERE session_id = ? AND seq > ? ORDER BY seq", (session_id, session.after),
        ):
            # A fork starts with a copy of the original, under ids that end like this.
            if self.about[session_id][1] and row_id.endswith(f"_{seq}"):
                last = seq
                continue
            row, created, updated = _load(data), created * MILLISECOND, updated * MILLISECOND
            if kind == "idle":
                session.marks = True
                if turn:
                    turn.outcome = OUTCOMES.get(row.get("outcome"), "completed")
                    turn.end_ns, turn.ended_at = max(turn.end_ns, created), seq
                turn, last = None, seq
                continue
            if kind == "user" and turn and turn.last_finish == "stop" and not session.marks:
                turn.outcome, turn.ended_at, turn = "completed", last, None
            last = seq
            if kind in SETTINGS:
                continue
            if turn is None:
                turn = _Turn(row_id, created, created)
                turns.append(turn)
            if kind == "user":
                turn.human = True
                if self.keep_messages:
                    prompt = clip(as_text(row.get("text"))) or "\n".join(_text_parts(row.get("content")))
                    if prompt:
                        turn.prompts.append(prompt)
            if kind == "assistant":
                self._assistant(session_id, turn, row_id, created, row, tools.get(row_id, []), texts.get(row_id, []))
            elif kind == "compaction" and row.get("status") in ("completed", "failed"):
                summary = clip(as_text(row.get("summary"))) if self.keep_messages else None
                self._call(session_id, turn, row_id, created, max(created, updated), row, row["status"] == "failed", True, summary)
        if turn and turn.last_finish == "stop" and not session.marks:
            turn.outcome = "completed"
        return turns

    def _call(self, session_id, turn, row_id, start, end, row, failed, complete, output=None):
        model, tokens = as_dict(row.get("model")), _tokens(row.get("tokens"))
        name = as_text(model.get("id"))
        turn.end_ns = max(turn.end_ns, end)
        turn.calls.append(ModelCall(
            agent=AGENT, session_id=session_id, turn_id=turn.id, id=row_id, model=name, start_ns=start, end_ns=end,
            complete=complete, error=failed, stop_reason=as_text(row.get("finish")), tokens=tokens,
            cost_nano_usd=_cost(name, tokens, row.get("cost"), start, as_text(model.get("providerID"))),
            provider=as_text(model.get("providerID")),
            project=self._project_at(session_id, turn.start_ns),
            output=output,
        ))

    def _assistant(self, session_id, turn, row_id, created, row, parts, text_parts):
        times = as_dict(row.get("time"))
        done = as_count(times.get("completed")) * MILLISECOND
        end = max(created, as_count(times.get("streamed")) * MILLISECOND or done)
        turn.last_finish = as_text(row.get("finish")) if done else None
        output = None
        if self.keep_messages:
            chunks = _text_parts(row.get("content"))
            for part in text_parts:
                if text := clip(as_text(_load(part).get("text"))):
                    chunks.append(text)
            output = "\n\n".join(chunks) or None
        self._call(session_id, turn, row_id, created, end, row, bool(as_dict(row.get("error"))), bool(done), output)
        content = row.get("content")
        # Before OpenCode kept tools in a table of their own, they were in the row.
        found = [as_dict(p) for p in content] if isinstance(content, list) else []
        for number, tool in enumerate([p for p in found if p.get("type") == "tool"] + [_load(p) for p in parts]):
            times, state = as_dict(tool.get("time")), as_dict(tool.get("state"))
            start = (as_count(times.get("ran")) or as_count(times.get("created"))) * MILLISECOND or created
            finished = as_count(times.get("completed")) * MILLISECOND
            turn.end_ns = max(turn.end_ns, start, finished)
            tool_input = tool_output = None
            if self.keep_tools:
                tool_input = as_json_text(state.get("input"))
                # What the model saw, as text parts. Images are left out.
                tool_output = "\n".join(_text_parts(state.get("content"))) or as_json_text(state.get("output"))
                if tool_output is None and state.get("status") == "error":
                    error = state.get("error")
                    tool_output = clip(as_text(as_dict(error).get("message"))) or as_json_text(error)
            turn.tools.append(ToolCall(
                agent=AGENT, session_id=session_id, turn_id=turn.id,
                # Some models number their calls from the start in every reply.
                id=f"{row_id}/{as_text(tool.get('id')) or number}", model_call_id=row_id,
                name=as_text(tool.get("name")) or "unknown", start_ns=start,
                end_ns=max(start, finished) if finished else None, error=state.get("status") == "error",
                input=tool_input, output=tool_output,
            ))

    def _link(self, db, session_id, depth=0):
        """Return (session, turn, tool call) that launched a subagent, or None."""
        if session_id in self.links:
            return self.links[session_id]
        parent = self.about[session_id][0]
        if parent not in self.about or depth > MAX_DEPTH:
            return None
        inline = "SELECT m.id, m.seq, t.value AS data FROM session_message m, json_each(m.data, '$.content') t " \
                 "WHERE m.session_id = ?1 AND m.type = 'assistant'"
        split = "SELECT m.id, m.seq, p.data FROM session_part p JOIN session_message m ON m.id = p.message_id " \
                "WHERE p.session_id = ?1 AND p.type = 'tool'"
        row = db.execute(
            f"SELECT id, json_extract(data, '$.id') FROM ({inline}{f' UNION ALL {split}' if self.has_parts else ''}) "
            "WHERE json_extract(data, '$.state.metadata.sessionID') = ?2 ORDER BY seq LIMIT 1", (parent, session_id),
        ).fetchone()
        if row is None:
            return None
        if self.about[parent][0]:
            above = self._link(db, parent, depth + 1)
            if above is None:
                return None
            root, turn_id = above[:2]
        else:
            root = parent
            turn_id = next((t.id for t in self._read(db, parent, _Session()) if row[0] in {c.id for c in t.calls}), None)
        self.links[session_id] = root, turn_id, f"{row[0]}/{row[1]}"
        return self.links[session_id]

    def _add(self, out, db, session_id, turns):
        parent, _, agent, title = self.about[session_id]
        if parent is None:
            for turn in turns:
                if turn.human or turn.calls:
                    out.turns.append(Turn(
                        agent=AGENT, session_id=session_id, id=turn.id, origin="human" if turn.human else "system",
                        start_ns=turn.start_ns, end_ns=turn.end_ns, outcome=turn.outcome,
                        project=self._project_at(session_id, turn.start_ns),
                        title=title, prompt="\n\n".join(turn.prompts) or None,
                    ))
                out.model_calls += turn.calls
                out.tool_calls += turn.tools
            return
        # A subagent has a session of its own, but belongs to the turn that launched it.
        # Until that is known its calls are not complete, so they are not sent yet.
        link = self._link(db, session_id)
        root, turn_id, tool_id = link or (parent, None, None)
        helper = Subagent(session_id, as_text(agent), tool_id)
        for turn in turns:
            turn.calls = [
                replace(c, session_id=root, turn_id=turn_id, complete=c.complete and link is not None,
                        subagent_id=helper.id, subagent_name=helper.name, parent_tool_id=tool_id,
                        project=self._project_at(session_id, turn.start_ns))
                for c in turn.calls
            ]
            turn.tools = [replace(t, session_id=root, turn_id=turn_id) for t in turn.tools]
            out.model_calls += turn.calls
            out.tool_calls += turn.tools

    def forget(self, events):
        """Do not read saved turns again."""
        saved = {(e.type, e.id) for e in events}
        for session_id, session in self.sessions.items():
            child = self.about[session_id][0] is not None
            session.waiting = False
            all_saved = True
            for turn in session.turns:
                missing = turn.ids() - saved
                if child or not (turn.human or turn.calls):
                    missing.discard(("turn", turn.id))
                all_saved = all_saved and not missing
                if all_saved and turn.ended_at is not None:
                    session.after = turn.ended_at
                unfinished = {("turn", turn.id)} if turn.outcome is None else set()
                unfinished |= {(t.type, t.id) for t in turn.tools if t.end_ns is None}
                session.waiting = session.waiting or bool(missing - unfinished)
            session.turns = []


class OpenCode(Source):
    agent = AGENT
    id = "opencode"
    name = "opencode"
    inner = (NAME,)
    many_sessions = True

    @classmethod
    def default_directory(cls, environ=os.environ):
        data = Path(environ.get("XDG_DATA_HOME") or home_dir(environ) / ".local" / "share")
        return data / "opencode"

    def watches(self, parts):
        return not parts

    def source_of(self, path):
        return self.root / NAME if path.parent == self.root and path.name in (NAME, f"{NAME}-wal") else None

    def find(self):
        path = self.root / NAME
        return [path] if path.exists() else []

    def stat(self, path):
        size, newest = 0, 0
        path.stat()
        for name in (NAME, f"{NAME}-wal"):
            try:
                stat = path.with_name(name).stat()
            except FileNotFoundError:
                continue
            size, newest = size + stat.st_size, max(newest, stat.st_mtime_ns)
        return size, newest

    def follow(self, path, content=DEFAULT_CONTENT):
        return Follower(path, content=content)

    def live(self, proc=PROC):
        from stintd import live

        return live.opencode(self.directory, proc)

    def live_folders(self):
        return [self.root]
