"""Turn conversations of the Antigravity CLI, app, and ACP server into events.

The transcript has one JSON object per step: what the user asked, each model call
with its tokens, and each tool result. It is only ever added to. Its times are when
a step started, rounded down to a second, so exact times come from the database
Antigravity keeps beside it. Both formats are undocumented.
"""

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from stintd import t3code
from stintd.events import DEFAULT_CONTENT, ModelCall, Tokens, ToolCall, Turn, clean_project
from stintd.pricing import cost_nano_usd
from stintd.processes import PROC
from stintd.source import Source, home_dir
from stintd.transcript import Subagent, Tail, Transcript, as_count, as_dict, as_json_text, as_text, parse_time, read_only
from stintd.wire import fields, message, whole

AGENT = "antigravity"
LOG = (".system_generated", "logs", "transcript.jsonl")
MAX_DEPTH = 10


@dataclass
class _Step:
    index: int
    kind: str
    status: str
    start_ns: int
    turn_id: str | None
    model: str | None = None
    tokens: Tokens | None = None
    # How many tools a model call asked for.
    asked: int = 0
    # For a tool: its name and the step that asked for it.
    name: str = "unknown"
    caller: int | None = None
    # Content, kept only when asked for.
    output: str | None = None
    tool_input: str | None = None
    tool_output: str | None = None
    # Exact start and end, once the database has them.
    exact: tuple | None = None


@dataclass
class _Turn:
    id: str
    origin: str
    start_ns: int
    end_ns: int
    index: int
    outcome: str | None = None
    prompt: str | None = None


def _rows(path):
    with path.open("rb") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict):
                yield row


def _starts_turn(row):
    return row.get("type") == "USER_INPUT"


def identify(brain, conversation, depth=0):
    """Return (session id, turn id, subagent) for a conversation.

    A subagent has a conversation of its own. It belongs to the session and turn
    that launched it, which only a small file in the parent's folder tells.
    """
    if depth < MAX_DEPTH:
        for path in brain.glob(f"*/.system_generated/subagents/{conversation}.json"):
            try:
                about = as_dict(json.loads(path.read_bytes()))
                parent, spawned = path.parts[-4], about.get("spawnStepIndex")
                if parent == conversation or type(spawned) is not int:
                    continue
                session, turn, helper = identify(brain, parent, depth + 1)
                if helper is None:
                    for row in _rows(brain.joinpath(parent, *LOG)):
                        index = row.get("step_index")
                        if _starts_turn(row) and type(index) is int and index <= spawned:
                            turn = f"{parent}/{index}"
            except (OSError, ValueError, RecursionError):
                continue
            name = as_text(as_dict(about.get("subagentDescriptor")).get("typeName"))
            return session, turn, Subagent(conversation, name, f"{parent}/{spawned}")
    return conversation, None, None


def _time(data):
    parts = fields(data)
    return whole(parts, 1) * 1_000_000_000 + whole(parts, 2)


class Follower:
    """Reads a conversation as it grows, keeping only the content allowed by `content`."""

    keep = False

    def __init__(self, path, client="cli", content=DEFAULT_CONTENT, orchestrator=None):
        self.path = Path(path)
        self.client = client
        # What the folder says ran it, or None. Kept as a hint, never written on the events here.
        self.orchestrator = orchestrator
        self.content = content
        self.keep_messages = content in ("no_tool_content", "full")
        self.keep_tools = content == "full"
        self.conversation = self.path.parts[-4]
        self.brain = self.path.parents[3]
        self.database = self.brain.parent / "conversations" / f"{self.conversation}.db"
        self.tail = Tail(path)
        self.project = None
        self._restart()

    def _restart(self):
        session, turn, helper = identify(self.brain, self.conversation)
        self.out = Transcript(session, helper)
        self.turn_id = turn
        self.steps = {}
        self.turns = []
        self.caller = None
        self.waiting = []

    def _id(self, index):
        return f"{self.conversation}/{index}"

    def update(self):
        self.tail.read(self._restart, self._line)
        if self.out.subagent is None and not self.turns:
            # The file that names the parent can appear after the transcript.
            session, turn, helper = identify(self.brain, self.conversation)
            if helper:
                self.out.session_id, self.out.subagent, self.turn_id = session, helper, turn
                for step in self.steps.values():
                    step.turn_id = turn
        self._read_times()
        self._read_project()
        return self.snapshot()

    def _line(self, line):
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            row = None
        if not isinstance(row, dict) or type(row.get("step_index")) is not int:
            self.out.bad_lines += 1
            return
        index, kind = row["step_index"], as_text(row.get("type")) or "unknown"
        start = parse_time(row.get("created_at"))
        if _starts_turn(row) and self.out.subagent is None:
            self.turn_id = self._id(index)
            origin = "human" if row.get("source") == "USER_EXPLICIT" else "unknown"
            prompt = as_json_text(row.get("content")) if self.keep_messages else None
            self.turns.append(_Turn(self.turn_id, origin, start, start, index, prompt=prompt))
        step = _Step(index, kind, as_text(row.get("status")) or "unknown", start, self.turn_id)
        if kind == "GENERIC":
            # Results follow in the order the model asked for them.
            name, tool_input = self.waiting.pop(0) if self.waiting else ("unknown", None)
            step.name = name
            step.caller = self.caller
            if self.keep_tools:
                step.tool_input = tool_input
                parts = [p for p in (as_json_text(row.get("content")), as_json_text(row.get("error"))) if p]
                step.tool_output = "\n".join(dict.fromkeys(parts)) or None
        elif "output_tokens" in row or kind == "PLANNER_RESPONSE":
            step.model = as_text(row.get("model"))
            step.tokens = Tokens(
                input=as_count(row.get("input_tokens")),
                cache_read=as_count(row.get("cache_read_tokens")),
                output=as_count(row.get("output_tokens")),
                # Part of the output, but how much is not written down.
                reasoning=None,
            )
            if self.keep_messages and kind == "PLANNER_RESPONSE":
                step.output = as_json_text(row.get("content"))
        if kind == "PLANNER_RESPONSE":
            calls = row.get("tool_calls")
            queued = []
            for call in calls if isinstance(calls, list) else []:
                call = as_dict(call)
                raw = call.get("args") if "args" in call else call.get("arguments")
                queued.append((as_text(call.get("name")) or "unknown", as_json_text(raw) if self.keep_tools else None))
            self.caller, self.waiting, step.asked = index, queued, len(queued)
        self.steps[index] = step

    def _read_times(self):
        missing = [s for s in self.steps.values() if s.exact is None]
        if not missing or not self.database.exists():
            return
        try:
            with read_only(self.database) as db:
                found = db.execute(
                    "SELECT idx, metadata FROM steps WHERE idx BETWEEN ? AND ?",
                    (min(s.index for s in missing), max(s.index for s in missing)),
                ).fetchall()
        except sqlite3.Error:
            # The transcript's own times are good enough.
            return
        for index, data in found:
            step = self.steps.get(index)
            if step is None or step.exact or not isinstance(data, bytes):
                continue
            try:
                parts = fields(data)
                start, end = _time(message(parts, 1)), _time(message(parts, 8))
            except ValueError:
                continue
            # The same step starts within the second that the transcript gives.
            if 0 <= start - step.start_ns <= 1_000_000_000 and end >= start:
                step.exact = start, end

    def _read_project(self):
        """The conversation folder, from trajectory_metadata_blob field 7."""
        self.project = None
        if not self.database.exists():
            return
        try:
            with read_only(self.database) as db:
                about = db.execute("SELECT data FROM trajectory_metadata_blob").fetchone()
            address = message(fields(about[0] or b""), 7).decode(errors="replace") if about else ""
            cwd = unquote(urlsplit(address).path) or None if address.startswith("file:") else None
            self.project = clean_project(cwd)
        except (sqlite3.Error, ValueError, TypeError):
            self.project = None

    def _times(self, position, steps):
        """The start and end of a step. The end is None while it is not known."""
        step = steps[position]
        start = step.exact[0] if step.exact else step.start_ns
        running = step.kind == "GENERIC" and step.status == "RUNNING"
        if step.exact and not running:
            return start, step.exact[1]
        # Otherwise it ended by the time the next step started. A command left running
        # in the background ended, for the model, when the model carried on.
        for later in steps[position + 1 :]:
            if step.kind != "GENERIC" or later.kind != "GENERIC":
                return start, max(start, later.exact[0] if later.exact else later.start_ns)
        return start, None

    def snapshot(self):
        out = Transcript(self.out.session_id, self.out.subagent, bad_lines=self.out.bad_lines)
        helper = out.subagent
        common = {"agent": AGENT, "session_id": out.session_id}
        steps = [self.steps[i] for i in sorted(self.steps)]
        ends, last = {}, {}
        for position, step in enumerate(steps):
            start, end = self._times(position, steps)
            ends[step.turn_id] = max(ends.get(step.turn_id, 0), end or start)
            if step.kind in ("PLANNER_RESPONSE", "GENERIC"):
                last[step.turn_id] = step
            if step.tokens is not None:
                cost = cost_nano_usd(step.model, step.tokens, at_ns=start)
                out.model_calls.append(ModelCall(
                    **common, turn_id=step.turn_id, id=self._id(step.index), model=step.model,
                    start_ns=start, end_ns=start if end is None else end, complete=end is not None,
                    error=step.status == "ERROR", stop_reason=None, tokens=step.tokens, cost_nano_usd=cost, client=self.client,
                    project=self.project,
                    subagent_id=helper.id if helper else None, subagent_name=helper.name if helper else None,
                    parent_tool_id=helper.parent_tool_id if helper else None, output=step.output,
                ))
            elif step.kind == "GENERIC":
                out.tool_calls.append(ToolCall(
                    **common, turn_id=step.turn_id, id=self._id(step.index),
                    model_call_id=None if step.caller is None else self._id(step.caller),
                    name=step.name, start_ns=start, end_ns=end, error=step.status == "ERROR",
                    input=step.tool_input, output=step.tool_output,
                ))
        for number, turn in enumerate(self.turns):
            step, first = last.get(turn.id), self.steps.get(turn.index)
            if step is not None:
                turn.outcome = None
                if step.status == "CANCELED":
                    turn.outcome = "interrupted"
                elif step.kind == "PLANNER_RESPONSE" and not step.asked:
                    turn.outcome = "completed"
            if turn.outcome is None and number + 1 < len(self.turns):
                # Something else was asked before it gave a final answer.
                turn.outcome = "interrupted"
            if first and first.exact:
                turn.start_ns = first.exact[0]
            turn.end_ns = max(turn.end_ns, turn.start_ns, ends.get(turn.id, 0))
            out.turns.append(Turn(**common, id=turn.id, origin=turn.origin, start_ns=turn.start_ns,
                                  end_ns=turn.end_ns, outcome=turn.outcome, client=self.client,
                                  project=self.project, prompt=turn.prompt))
        if self.orchestrator:
            out.hints = {(event.type, event.id): self.orchestrator for event in (*out.turns, *out.model_calls)}
        return out

    def forget(self, events):
        """Drop saved steps that later lines cannot change."""
        saved = {(e.type, e.id) for e in events}
        newest = max(self.steps, default=0)
        for index in sorted(self.steps):
            step = self.steps[index]
            kind = "tool_call" if step.kind == "GENERIC" else "model_call" if step.tokens is not None else None
            if index == newest or (kind and (kind, self._id(index)) not in saved):
                # This one is still needed, and so is everything after it, because
                # later steps can give it its end.
                break
            del self.steps[index]
        self.turns = [t for t in self.turns[:-1] if ("turn", t.id) not in saved] + self.turns[-1:]


class Antigravity(Source):
    agent = AGENT
    id = "antigravity"
    name = "antigravity"
    client = "cli"
    folder = "antigravity-cli"
    inner = ("brain", "conversations", "presence")
    own_process = True

    @classmethod
    def default_directory(cls, environ=os.environ):
        return home_dir(environ) / ".gemini" / cls.folder

    def __init__(self, home=None):
        super().__init__(home)
        self.root = self.directory / "brain"

    def watches(self, parts):
        """Whether to watch a folder, given as its path below the root.

        Every tool result gets a folder of its own, so watching all is too many.
        """
        return len(parts) < 2 or parts[1:] in (LOG[:1], LOG[:2])

    def source_of(self, path):
        """The conversation a changed file belongs to, or None."""
        return path if path.parts[-3:] == LOG and path.parents[3] == self.root else None

    def find(self):
        return sorted(self.root.glob("/".join(("*", *LOG))))

    def follow(self, path, content=DEFAULT_CONTENT):
        return Follower(path, self.client, content=content)

    def live(self, proc=PROC):
        from stintd import live

        return live.antigravity(self.directory, proc, kind=type(self))

    def live_folders(self):
        return [self.directory / "conversations", self.directory / "presence"]


class AntigravityApp(Antigravity):
    """The desktop app. It writes the same files as the CLI, in a folder of its own."""

    id = "antigravity-app"
    name = "antigravity app"
    client = "app"
    folder = "antigravity"
    own_process = False


class AntigravityAcp(Antigravity):
    """Antigravity's ACP server, as T3 Code runs it.

    T3 Code gives each of its Antigravity instances a data folder of its own, with the same files
    as the CLI's. They are all below one folder, so one that is made later is found too.
    """

    id = "antigravity-acp"
    name = "antigravity acp"
    client = "acp"
    folder = "antigravity-acp"
    orchestrator = t3code.NAME
    # One server runs every session of an instance.
    own_process = False

    @classmethod
    def default_directory(cls, environ=os.environ):
        return t3code.antigravity_dir(environ)

    @classmethod
    def outer_folder(cls, path):
        # <directory>/<instance>/antigravity-acp, or a folder inside that
        data = path.parent if path.name in cls.inner else path
        return data.parent.parent if data.name == cls.folder else None

    def __init__(self, directory=None):
        super().__init__(directory)
        self.root = self.directory

    def watches(self, parts):
        # <instance>/antigravity-acp/brain, and below that the same as for the CLI.
        inner = (self.folder, "brain")
        return parts[1:3] == inner[: max(0, len(parts) - 1)] and super().watches(parts[3:])

    def source_of(self, path):
        if path.parts[-3:] != LOG or len(path.parents) < 7 or path.parents[6] != self.root:
            return None
        return path if path.parts[-6:-4] == (self.folder, "brain") else None

    def find(self):
        return sorted(self.root.glob("/".join(("*", self.folder, "brain", "*", *LOG))))

    def follow(self, path, content=DEFAULT_CONTENT):
        return Follower(path, self.client, content=content, orchestrator=self.orchestrator)

    def live(self, proc=PROC):
        # Only T3 Code knows, so live.py takes them from there.
        return []

    def live_folders(self):
        return []

    def holds(self, session_id):
        """Whether one of the instances has this conversation."""
        try:
            return any((instance / self.folder / "brain" / session_id).is_dir() for instance in self.root.iterdir())
        except (OSError, ValueError):
            return False
