"""Turn sessions of the Grok Build desktop app, once called Cursor, into events.

All sessions are in one key-value table. `composerData:<session>` describes a session,
the list of its messages is there or in `composerConvHeaders:<session>:<part>`, and each
message is `bubbleId:<session>:<message>`. The format is undocumented.

The app has a place for token counts but leaves them at zero, so they are unknown here.
Like the Grok CLI, it does not mark single model calls, so one event covers a turn.
"""

import json
import os
import sqlite3
from dataclasses import dataclass, field, replace
from pathlib import Path

from stintd.events import DEFAULT_CONTENT, ModelCall, ToolCall, Turn, clean_project
from stintd.processes import PROC
from stintd.source import Source, config_home
from stintd.transcript import Transcript, as_count, as_dict, as_json_text, as_text, clip, parse_time, read_only

AGENT, CLIENT = "grok", "app"
NAME = "state.vscdb"
MILLISECOND = 1_000_000
MAX_DEPTH = 10
QUESTION = "ask_question"
# "Last updated" is set just before a turn's first message, and again on a cancel.
CANCEL_MARGIN_NS = 1_000 * MILLISECOND


@dataclass
class _Turn:
    id: str
    model: str | None
    start_ns: int
    end_ns: int
    outcome: str | None = None
    replies: int = 0
    prompt: str | None = None
    outputs: list = field(default_factory=list)
    tools: list = field(default_factory=list)
    # The tool that waits for the user, as (name, start).
    waits: tuple | None = None


@dataclass
class _Session:
    parent: str | None = None
    kind: str | None = None
    title: str | None = None
    project: str | None = None
    # What was read last time, or None when it can still change without notice.
    seen: int | None = None
    turns: list = field(default_factory=list)
    # {subagent: (turn, tool call)}
    launched: dict = field(default_factory=dict)
    # Turns that need not be read again.
    saved: set = field(default_factory=set)


def _load(data):
    try:
        return json.loads(data)
    except (ValueError, TypeError, RecursionError):
        return None


def _range(db, prefix):
    return db.execute(
        "SELECT key, value FROM cursorDiskKV WHERE key >= ? AND key < ? ORDER BY key", (f"{prefix}:", f"{prefix};")
    )


def descriptions(db):
    """Every session as (id, description, message list, marker), the oldest first."""
    parts, found = {}, []
    for key, value in _range(db, "composerConvHeaders"):
        parts.setdefault(key.split(":")[1], []).append(value)
    for key, value in _range(db, "composerData"):
        about = _load(value)
        if not isinstance(about, dict):
            continue
        session_id = key.partition(":")[2]
        headers, chunks = about.get("fullConversationHeadersOnly"), parts.get(session_id, [])
        if not headers and "headerLog" in about:
            headers = [h for chunk in chunks for h in _load(chunk) or []]
        headers = [h for h in headers if as_text(as_dict(h).get("bubbleId"))] if isinstance(headers, list) else []
        if headers:
            found.append((session_id, about, headers, hash((value, *chunks))))
    return sorted(found, key=lambda s: (as_count(s[1].get("createdAt")), s[0]))


def _start(header, message):
    return as_count(header.get("startedAtMs")) * MILLISECOND or parse_time(
        header.get("createdAt") or message.get("createdAt"))


def _tool(session, turn, header, message, tool, keep_tools=False):
    more = as_dict(tool.get("additionalData"))
    status, start = as_text(more.get("status")), _start(header, message)
    name = as_text(tool.get("name")) or "unknown"
    end = as_count(header.get("completedAtMs")) * MILLISECOND
    child = as_text(more.get("subagentComposerId"))
    if child:
        session.launched[child] = turn.id, header["bubbleId"]
    if status == "pending":
        turn.waits = name, start
    turn.end_ns = max(turn.end_ns, start, end)
    tool_input = tool_output = None
    if keep_tools:
        raw_in = tool.get("params") if tool.get("params") is not None else tool.get("rawArgs")
        tool_input = as_json_text(raw_in)
        tool_output = as_json_text(tool.get("result"))
    turn.tools.append((header["bubbleId"], name, start, max(start, end) if end else None,
                       "error" in (tool.get("status"), status), tool_input, tool_output))


def read_turns(db, session_id, session, about, headers, copied=(), keep_messages=False, keep_tools=False):
    """The turns of a session, except those already saved."""
    turns, turn, ended_ns, asked = [], None, 0, False
    usual = as_text(as_dict(about.get("modelConfig")).get("modelName"))
    skipping = False

    def finish(last):
        if turn is None:
            return
        if ended_ns:
            turn.outcome, turn.end_ns = "completed", max(turn.end_ns, ended_ns)
        elif not last:
            # Something else was asked before it was done.
            turn.outcome = "interrupted"
        elif about.get("status") == "completed" and not asked and not turn.waits:
            # Waiting for the user also sets this, although the turn goes on.
            turn.outcome = "completed"
        elif about.get("status") == "aborted":
            # A running turn says this too, in case the app crashes.
            updated = as_count(about.get("lastUpdatedAt")) * MILLISECOND
            if updated > turn.start_ns + CANCEL_MARGIN_NS:
                turn.outcome, turn.end_ns = "interrupted", max(turn.end_ns, updated)

    for header in headers:
        message_id, asks = header["bubbleId"], header.get("type") == 1
        if asks:
            finish(False)
            turn, ended_ns, asked, skipping = None, 0, False, message_id in session.saved or message_id in copied
        if skipping or not (asks or turn):
            continue
        row = db.execute("SELECT value FROM cursorDiskKV WHERE key = ?", (f"bubbleId:{session_id}:{message_id}",)).fetchone()
        message = as_dict(_load(row[0])) if row else {}
        start = _start(header, message)
        if asks:
            model = as_text(as_dict(message.get("modelInfo")).get("modelName")) or usual
            prompt = clip(as_text(message.get("text"))) if keep_messages else None
            turn = _Turn(message_id, model, start, start, prompt=prompt)
            turns.append(turn)
            continue
        turn.replies += 1
        turn.end_ns = max(turn.end_ns, start)
        tool = as_dict(message.get("toolFormerData"))
        if tool.get("name"):
            asked = asked or tool["name"] == QUESTION
            _tool(session, turn, header, message, tool, keep_tools=keep_tools)
        elif keep_messages and (reply_text := clip(as_text(message.get("text")))):
            turn.outputs.append(reply_text)
        took = as_count(message.get("turnDurationMs"))
        if took:
            ended_ns = turn.start_ns + took * MILLISECOND
    finish(True)
    return turns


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
        self.projects = {}

    def update(self):
        out = Transcript(NAME)
        try:
            with read_only(self.path) as db:
                found, owners = {}, {}
                for session_id, about, headers, marker in descriptions(db):
                    # A fork starts with a copy of the original. Only the questions keep their ids.
                    copied = {h["bubbleId"] for h in headers
                              if h.get("type") == 1 and owners.setdefault(h["bubbleId"], session_id) != session_id}
                    session = found[session_id] = self.sessions.get(session_id) or _Session()
                    if session.seen == marker and session_id in self.projects:
                        session.project = self.projects[session_id]
                        continue
                    session.project = self._project(db, session_id)
                    helper = as_dict(about.get("subagentInfo"))
                    session.parent = as_text(helper.get("parentComposerId"))
                    session.kind = as_text(helper.get("subagentTypeName"))
                    session.title = as_text(about.get("name")) if self.keep_messages else None
                    session.turns = read_turns(
                        db, session_id, session, about, headers, copied,
                        keep_messages=self.keep_messages, keep_tools=self.keep_tools,
                    )
                    unfinished = any(t.outcome is None for t in session.turns)
                    session.seen = None if unfinished else marker
                self.projects = {session_id: session.project for session_id, session in found.items()}
        except sqlite3.Error as error:
            raise ValueError(f"cannot read {self.path}: {error}") from None
        self.sessions = found
        for session_id, session in found.items():
            self._add(out, session_id, session)
        return out

    def _link(self, session_id, depth=0):
        """Return (session, turn, tool call) that launched a subagent, or None."""
        parent = self.sessions[session_id].parent
        if parent not in self.sessions or depth > MAX_DEPTH:
            return None
        launch = self.sessions[parent].launched.get(session_id)
        if launch is None:
            return None
        if self.sessions[parent].parent:
            above = self._link(parent, depth + 1)
            return above and (above[0], above[1], launch[1])
        return parent, *launch

    def _project(self, db, session_id):
        try:
            row = db.execute("SELECT value FROM composerHeaders WHERE composerId = ?", (session_id,)).fetchone()
        except sqlite3.Error:
            return None
        about = as_dict(_load(row[0])) if row and row[0] else {}
        path = as_text(as_dict(as_dict(about.get("workspaceIdentifier")).get("uri")).get("fsPath"))
        return clean_project(path)

    def _add(self, out, session_id, session):
        root, link, helper = session_id, None, {}
        if session.parent:
            # Its calls are not complete, and so not sent, until its launch is found.
            link = self._link(session_id)
            root = link[0] if link else session.parent
            helper = {"subagent_id": session_id, "subagent_name": session.kind, "parent_tool_id": link and link[2]}
        common = {"agent": AGENT, "session_id": root}
        project = self.projects.get(root)
        for turn in session.turns:
            turn_id = (link and link[1]) if session.parent else turn.id
            done = turn.outcome is not None
            if not session.parent:
                out.turns.append(Turn(**common, id=turn.id, origin="human", start_ns=turn.start_ns,
                                      end_ns=turn.end_ns, outcome=turn.outcome, client=CLIENT,
                                      project=project, title=session.title, prompt=turn.prompt))
            if turn.replies:
                out.model_calls.append(ModelCall(
                    **common, turn_id=turn_id, id=turn.id, model=turn.model, start_ns=turn.start_ns, end_ns=turn.end_ns,
                    complete=done and (link is not None or not session.parent), error=False, stop_reason=None,
                    tokens=None, client=CLIENT, project=project, output="\n\n".join(turn.outputs) or None, **helper,
                ))
            for tool_id, name, start, end, error, tool_input, tool_output in turn.tools:
                out.tool_calls.append(ToolCall(
                    **common, turn_id=turn_id, id=tool_id, model_call_id=None, name=name, start_ns=start,
                    end_ns=turn.end_ns if end is None and done else end, error=error,
                    input=tool_input, output=tool_output,
                ))

    def forget(self, events):
        """Do not read saved turns again."""
        saved = {(e.type, e.id) for e in events}
        for session in self.sessions.values():
            left = []
            for turn in session.turns:
                needed = {("tool_call", tool[0]) for tool in turn.tools}
                needed |= set() if session.parent else {("turn", turn.id)}
                needed |= {("model_call", turn.id)} if turn.replies else set()
                if turn.outcome is not None and needed <= saved:
                    session.saved.add(turn.id)
                else:
                    left.append(turn)
            session.turns = left


class GrokApp(Source):
    agent = AGENT
    id = "grok-app"
    name = "grok app"
    inner = ("User",)
    many_sessions = True

    @classmethod
    def default_directory(cls, environ=os.environ):
        return config_home(environ) / "Cursor"

    def __init__(self, home=None):
        super().__init__(home)
        self.root = self.directory / "User" / "globalStorage"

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
        for name in (path.name, f"{path.name}-wal"):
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

        return live.grok_build(self.directory, proc)

    def live_folders(self):
        return [self.root]
