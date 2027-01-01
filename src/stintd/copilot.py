"""Turn sessions of GitHub Copilot CLI into events.

Each session is a folder with an `events.jsonl`: one JSON object per line, with a `type` and its `data`.
Programs that build on the CLI, such as editors and the Copilot SDK, write the same files. The format is
undocumented. It was read from what Copilot CLI 1.0.129 writes. What this module does not understand is skipped.

Subagents write into the file of their session, in rows with an `agentId`. Instructions, the text that Copilot
adds to a prompt, summaries, and the credits of the account are in these files too. They are never kept.
"""

import os
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path

from stintd.codex import end_of_lines, lines_from_end, load, remove_copies
from stintd.events import DEFAULT_CONTENT, ModelCall, Tokens, ToolCall, Turn, clean_project
from stintd.pricing import cost_nano_usd
from stintd.processes import PROC
from stintd.source import Source, home_dir
from stintd.transcript import Subagent, Tail, Transcript, as_count, as_dict, as_json_text, as_text, clip, parse_time

AGENT = "copilot-cli"
MILLISECOND = 1_000_000
SESSIONS, EVENTS, ABOUT = "session-state", "events.jsonl", "workspace.yaml"
# What was moved out of a file that grew too large, when the user has turned that on.
ARCHIVE = re.compile(r"events\.(\d+)\.jsonl")
# A process holds a lock on this file as long as it has the session open.
HOLD = re.compile(r"inuse\.\d+\.hold")
# The program that made the session, in its own words. Only the first one was seen to write this.
CLIENTS = {"github/cli": "cli", "github/autopilot": "app", "vscode-agent-host": "ide"}
# The provider of every model that GitHub serves. One that the user brings has no name.
GITHUB = "copilot"
# Copilot gives this to the results it makes up when it opens a session in which a tool never ended.
RESUMED = "resume"
# The tool that waits for an answer of the user.
ASKS = "ask_user"
STEERING = "steering"


def workspace(folder):
    """What `workspace.yaml` says about a session, or {}. Only values on the line of their name are read."""
    try:
        lines = (folder / ABOUT).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    found = {}
    for line in lines:
        name, mark, value = line.partition(": ")
        value = value.strip()
        if mark and re.fullmatch(r"\w+", name) and value:
            found[name] = _scalar(value)
    return found


def _scalar(value):
    if value[0] == '"':
        return load(value)
    if value[0] == "'":
        return value[1:-1].replace("''", "'")
    # The start of a text on the next lines, or of something that is not a text.
    return None if value[0] in "|>&*!{[" else value


def _tokens(usage):
    """Buckets that do not overlap, or None when nothing was used, a count is missing, or they contradict each other."""
    asked, output, reasoning = usage.get("inputTokens"), usage.get("outputTokens"), usage.get("reasoningTokens")
    # Servers that the user brings may leave these out when they have no cache.
    cached, written = usage.get("cacheReadTokens", 0), usage.get("cacheWriteTokens", 0)
    if not all(type(n) is int and n >= 0 for n in (asked, output, cached, written, *([] if reasoning is None else [reasoning]))):
        return None
    if cached + written > asked or (reasoning or 0) > output or not asked + output:
        return None
    return Tokens(input=asked - cached - written, cache_read=cached, cache_write_5m=written, output=output, reasoning=reasoning)


def _cost(model, tokens, provider, calls, at_ns):
    """The public price, or None. GitHub publishes one price for cache writes, which is that for five minutes."""
    if tokens is None:
        return None
    cost = cost_nano_usd(model, tokens, provider=provider, calls=calls, at_ns=at_ns)
    if provider != GITHUB and tokens.cache_write_5m:
        # Nobody said how long the cache keeps it, which matters if the model has a price for each.
        longer = replace(tokens, cache_write_5m=0, cache_write_1h=tokens.cache_write_5m)
        if cost_nano_usd(model, longer, provider=provider, calls=calls, at_ns=at_ns) not in (None, cost):
            return None
    return cost


@dataclass
class _Turn:
    id: str
    # None when the user, or a program for the user, wrote the prompt.
    origin: str | None
    start_ns: int
    end_ns: int
    project: str | None
    # Whether another session did this, and this file only has a copy.
    copied: bool
    outcome: str | None = None
    prompts: list = field(default_factory=list)


@dataclass
class _Tool:
    id: str
    # As the model gave it, which may not be unique.
    call_id: str
    # The subagent that runs it. None for the agent at the top.
    agent: str | None
    turn_id: str | None
    model_call_id: str | None
    name: str
    start_ns: int
    input: str | None
    end_ns: int | None = None
    error: bool = False
    output: str | None = None


@dataclass
class _Stream:
    """The rows of the agent at the top, or of one subagent."""

    helper: Subagent | None = None
    turn_id: str | None = None
    # The newest call, and the id under which its reply names it.
    call_id: str | None = None
    usage_id: str | None = None
    # {id of a tool call: the model call that asked for it}
    asked: dict = field(default_factory=dict)
    # Whether the newest reply asked for tools, or None before there is one.
    wants_tools: bool | None = None


class _Parser:
    """Takes rows one at a time. snapshot() can be called at any point."""

    def __init__(self, session, content):
        self.keep_messages = content in ("no_tool_content", "full")
        self.keep_tools = content == "full"
        self.out = Transcript(session)
        self.known = False
        self.created_ns = self.now = 0
        self.row_id = None
        self.cwd = None
        # Turns that are not saved yet, the newest one, and the ids of all that are saved.
        self.turns, self.turn, self.done = {}, None, set()
        self.streams = {None: _Stream()}
        self.calls, self.tools = {}, []
        # How many tool calls have each id.
        self.used = Counter()
        self.handlers = {
            "session.start": self.start, "session.resume": self.resume, "session.shutdown": self.shutdown,
            "session.context_changed": self.context, "session.usage_record": self.usage, "session.error": self.failed,
            "session.compaction_complete": self.compacted, "user.message": self.asked, "abort": self.abort,
            "assistant.turn_start": self.begin, "assistant.message": self.reply, "assistant.turn_end": self.end,
            "tool.execution_start": self.tool, "tool.execution_complete": self.result, "subagent.started": self.launch,
        }

    def line(self, line):
        if not line.strip():
            return
        row = load(line)
        if not isinstance(row, dict):
            self.out.bad_lines += 1
            return
        kind = as_text(row.get("type"))
        if row.get("checkpoint") is True and kind != "session.start":
            # A copy of what was moved to another file.
            return
        handle = self.handlers.get(kind)
        self.now = parse_time(row.get("timestamp")) or self.now
        self.row_id = as_text(row.get("id"))
        if self.now < self.created_ns:
            self.out.fork = True
        if handle:
            agent = as_text(row.get("agentId"))
            handle(as_dict(row.get("data")), self.streams.setdefault(agent, _Stream(Subagent(agent)) if agent else None))

    # The session.

    def start(self, about, stream):
        if self.known:
            return
        self.known, self.created_ns = True, self.now
        self.out.session_id = as_text(about.get("sessionId")) or self.out.session_id
        self.context(as_dict(about.get("context")), stream)

    def context(self, about, stream):
        self.cwd = as_text(about.get("cwd")) or self.cwd

    def resume(self, about, stream):
        self.context(as_dict(about.get("context")), stream)
        if about.get("alreadyInUse") is not True:
            # Nobody has worked on it since the newest row.
            self.close()

    def shutdown(self, about, stream):
        self.close()

    # Turns.

    def reach(self, turn_id, origin):
        """Make this the turn that goes on."""
        if self.turn and self.turn.id != turn_id:
            self.close()
        turn = self.turns.get(turn_id) or (self.turn if self.turn and self.turn.id == turn_id else None)
        if turn is None:
            turn = _Turn(turn_id, origin, self.now, self.now, clean_project(self.cwd), self.now < self.created_ns)
            if turn_id not in self.done:
                self.turns[turn_id] = turn
        # A message that arrives after the reply makes the same turn go on.
        turn.outcome, self.turn = None, turn
        self.streams[None].turn_id = turn_id
        return turn

    def running(self):
        return self.turn if self.turn and self.turn.outcome is None else None

    def close(self):
        """Something else began, so the turn cannot go on."""
        for stream in self.streams.values():
            self.settle(stream)
        if turn := self.running():
            # Only the session that a copy came from knows how it ended.
            turn.outcome = None if turn.copied else "interrupted"
            self.turn = None

    def touch(self, stream):
        if stream.helper is None and (turn := self.running()):
            turn.end_ns = max(turn.end_ns, self.now)

    def asked(self, about, stream):
        turn_id = as_text(about.get("interactionId")) or self.row_id
        if stream.helper:
            stream.turn_id = turn_id
            return
        if turn_id is None:
            return
        source = as_text(about.get("source")) or ""
        origin = "system" if about.get("isAutopilotContinuation") is True \
            else "agent" if about.get("agentAuthored") is True or source.startswith("agent-") else "unknown" if source else None
        turn = self.reach(turn_id, origin)
        self.touch(stream)
        if self.keep_messages and (text := clip(as_text(about.get("content")))):
            turn.prompts.append(text)

    def begin(self, about, stream):
        turn_id = as_text(about.get("interactionId"))
        stream.wants_tools = None
        if stream.helper:
            stream.turn_id = turn_id or stream.turn_id
        elif turn_id or self.turn:
            self.reach(turn_id or self.turn.id, "unknown")
            self.touch(stream)

    def end(self, about, stream):
        self.settle(stream)
        self.touch(stream)
        if stream.helper is None and stream.wants_tools is False and (turn := self.running()):
            turn.outcome = "completed"

    def abort(self, about, stream):
        self.settle(stream)
        self.touch(stream)
        if stream.helper is None and (turn := self.running()):
            turn.outcome = "interrupted"

    def failed(self, about, stream):
        self.settle(stream)
        self.touch(stream)
        if stream.helper is None and (turn := self.running()):
            turn.outcome = "error"

    # Calls to a model. Copilot writes down what each one used, and then its reply.

    def turn_of(self, stream):
        if stream.helper:
            return stream.turn_id
        turn = self.running()
        return turn.id if turn else None

    def usage(self, about, stream):
        self.settle(stream)
        usage = as_dict(about.get("usage"))
        accounting = as_dict(usage.get("accounting"))
        session, number = as_text(accounting.get("sourceSessionId")), accounting.get("sequence")
        if stream.helper is None and session and session != self.out.session_id:
            self.out.fork = True
        # A copy keeps these two. A subagent has a session id of its own here.
        call_id = f"{session}:{number}" if session and type(number) is int else f"row:{self.row_id}"
        self.call(call_id, usage, stream, as_text(as_dict(usage.get("provider")).get("id")), as_text(usage.get("finishReason")), False)
        stream.call_id, stream.usage_id = call_id, as_text(accounting.get("usageId"))
        self.touch(stream)

    def compacted(self, about, stream):
        """What a summary of the conversation used. Nothing else in the file counts it."""
        used = as_dict(about.get("compactionTokensUsed"))
        if used:
            self.call(f"compaction:{self.row_id}", used, stream, None, None, True, calls=as_count(used.get("requestCount")) or 1)

    def call(self, call_id, usage, stream, provider, stop, complete, calls=1):
        model, tokens, helper = as_text(usage.get("model")), _tokens(usage), stream.helper
        self.calls[call_id] = ModelCall(
            agent=AGENT, session_id="", turn_id=self.turn_of(stream), id=call_id, model=model,
            start_ns=max(0, self.now - as_count(usage.get("duration")) * MILLISECOND), end_ns=self.now, complete=complete, error=False,
            stop_reason=stop, tokens=tokens, calls=calls, cost_nano_usd=_cost(model, tokens, provider, calls, self.now), provider=provider,
            subagent_id=helper.id if helper else None, subagent_name=helper.name if helper else None,
            parent_tool_id=helper.parent_tool_id if helper else None, project=clean_project(self.cwd))

    def settle(self, stream):
        """The reply of the newest call cannot come any more, or did."""
        if call := self.calls.get(stream.call_id):
            self.calls[call.id] = replace(call, complete=True)

    def reply(self, about, stream):
        requests = about.get("toolRequests")
        requests = [as_text(as_dict(one).get("toolCallId")) for one in requests] if isinstance(requests, list) else []
        stream.wants_tools = bool(requests)
        self.touch(stream)
        if stream.call_id is None or as_text(about.get("apiCallId")) not in (None, stream.usage_id):
            return
        stream.asked.update(dict.fromkeys(requests, stream.call_id))
        self.settle(stream)
        text, call = clip(as_text(about.get("content"))), self.calls.get(stream.call_id)
        if self.keep_messages and text and call:
            self.calls[call.id] = replace(call, output=clip("\n\n".join(filter(None, (call.output, text)))))

    # Tools.

    def launch(self, about, stream):
        if stream.helper is None:
            return
        # The agent that started it ran this tool, and is not named here.
        tool = next(self.unfinished(about), None)
        stream.turn_id = as_text(about.get("interactionId")) or stream.turn_id
        stream.helper = Subagent(stream.helper.id, as_text(about.get("agentName")), tool.id if tool else None)

    def tool(self, about, stream):
        call_id, turn_id = as_text(about.get("toolCallId")) or f"row:{self.row_id}", self.turn_of(stream)
        name = f"{turn_id or self.out.session_id}/{call_id}"
        # Some models number their calls from the start in every reply.
        self.used[name] += 1
        self.tools.append(_Tool(
            name if self.used[name] == 1 else f"{name}#{self.used[name]}", call_id,
            stream.helper.id if stream.helper else None, turn_id, stream.asked.pop(call_id, None),
            as_text(about.get("toolName")) or "unknown", self.now, as_json_text(about.get("arguments")) if self.keep_tools else None))
        self.touch(stream)

    def unfinished(self, about):
        """The tool calls with the id in this row that have no result yet, newest first."""
        call_id = as_text(about.get("toolCallId"))
        return (tool for tool in reversed(self.tools) if tool.end_ns is None and tool.call_id == call_id)

    def result(self, about, stream):
        if about.get("interactionId") == RESUMED:
            # The tool was cut off, and nobody knows when.
            return
        # Agents that work at the same time can use the same id.
        agent = stream.helper.id if stream.helper else None
        if tool := next((tool for tool in self.unfinished(about) if tool.agent == agent), None):
            tool.end_ns, tool.error = max(tool.start_ns, self.now), about.get("success") is False
            if self.keep_tools:
                result = as_dict(about.get("result")).get("content")
                tool.output = as_json_text(as_dict(about.get("error")).get("message") if result is None else result)
            self.touch(stream)

    def snapshot(self, about):
        """The events so far. `about` is what workspace() says."""
        session, client = self.out.session_id, CLIENTS.get(about.get("client_name"))
        title = clip(about.get("name")) if self.keep_messages else None
        out = replace(self.out)
        out.turns = [Turn(
            agent=AGENT, session_id=session, id=turn.id, origin=turn.origin or ("human" if client == "cli" else "unknown"),
            start_ns=turn.start_ns, end_ns=turn.end_ns, outcome=turn.outcome, client=client, project=turn.project,
            title=title, prompt=clip("\n\n".join(turn.prompts)) or None) for turn in self.turns.values()]
        out.model_calls = [replace(call, session_id=session, client=client) for call in self.calls.values()]
        out.tool_calls = [ToolCall(
            agent=AGENT, session_id=session, turn_id=tool.turn_id, id=tool.id, model_call_id=tool.model_call_id, name=tool.name,
            start_ns=tool.start_ns, end_ns=tool.end_ns, error=tool.error, input=tool.input, output=tool.output) for tool in self.tools]
        return out

    def forget(self, saved):
        """Drop what is saved and cannot change. A late result of a saved turn still finds its tool."""
        self.calls = {i: call for i, call in self.calls.items() if ("model_call", i) not in saved}
        self.tools = [tool for tool in self.tools if ("tool_call", tool.id) not in saved]
        self.done |= {i for i in self.turns if ("turn", i) in saved}
        self.turns = {i: turn for i, turn in self.turns.items() if i not in self.done}


def archives(path):
    """The files that the older rows of a session were moved to, oldest first."""
    found = [(int(match[1]), other) for other in path.parent.glob("events.*.jsonl") if (match := ARCHIVE.fullmatch(other.name))]
    return [other for _, other in sorted(found)]


class Follower:
    """Reads a session as it grows, keeping only the content allowed by `content`."""

    keep = False

    def __init__(self, path, content=DEFAULT_CONTENT):
        self.path, self.content = Path(path), content
        self.tail = Tail(path)
        self.parser = _Parser(self.path.parent.name, content)

    def _restart(self):
        self.parser = _Parser(self.path.parent.name, self.content)
        for path in archives(self.path):
            with path.open("rb") as handle:
                for line in handle:
                    self.parser.line(line)

    def update(self):
        self.tail.read(self._restart, lambda line: self.parser.line(line))
        while self.path.stat().st_ino != self.tail.inode:
            # It was moved while it was read, so it may have been read twice. Begin again with the new one.
            self.tail.read(self._restart, lambda line: self.parser.line(line))
        return self.parser.snapshot(workspace(self.path.parent))

    def forget(self, events):
        self.parser.forget({(event.type, event.id) for event in events})


class Look:
    """What a session is doing, from the newest rows of its file."""

    def __init__(self):
        self.inode, self.end = None, 0
        self.clear("idle", None)

    def clear(self, state, since):
        self.state, self.since, self.turn_id = state, since, None
        self.wants_tools = None
        # {id: (reason, when, whether a subagent waits)} and {id of a subagent that works: since when}, oldest first.
        self.waits, self.helpers = {}, {}

    def update(self, path):
        """Read what is new, or as much as is needed the first time."""
        with open(path, "rb") as handle:
            stat = os.fstat(handle.fileno())
            if stat.st_ino != self.inode or stat.st_size < self.end:
                self.__init__()
                self.inode = stat.st_ino
            end = end_of_lines(handle, self.end, stat.st_size)
            if self.end:
                handle.seek(self.end)
                rows = [self._row(line) for line in handle.read(end - self.end).splitlines()]
            else:
                rows = []
                for line in lines_from_end(handle, 0, end, end):
                    rows.append(self._row(line))
                    if self._begins(rows[-1]):
                        break
                rows.reverse()
            self.end = end
        for row in filter(None, rows):
            self.take(row)

    def _row(self, line):
        # A quote inside a text is escaped, so these are never the words of someone.
        return as_dict(load(line)) if any(mark in line for mark in MARKS) else {}

    def _begins(self, row):
        """Whether nothing before this row matters."""
        kind, about = row.get("type"), as_dict(row.get("data"))
        return kind == "session.start" or kind == "session.resume" and about.get("alreadyInUse") is not True or (
            kind == "user.message" and not row.get("agentId") and about.get("delivery") != STEERING)

    def take(self, row):
        kind, about, helper = row.get("type"), as_dict(row.get("data")), as_text(row.get("agentId"))
        now = parse_time(row.get("timestamp")) or None
        if kind == "session.resume" and about.get("alreadyInUse") is True or about.get("interactionId") == RESUMED:
            # A second program opens the session, and makes up results for what the first one still does.
            return
        if kind in ("session.start", "session.resume", "session.shutdown"):
            self.clear("idle", None)
        elif kind == "permission.requested":
            self.waits[as_text(about.get("requestId"))] = "permission", now, bool(helper)
        elif kind == "permission.completed":
            self.waits.pop(as_text(about.get("requestId")), None)
        elif kind == "tool.execution_start" and about.get("toolName") == ASKS:
            self.waits[ASKS, helper, as_text(about.get("toolCallId"))] = "question", now, bool(helper)
        elif kind == "tool.execution_complete":
            self.waits.pop((ASKS, helper, as_text(about.get("toolCallId"))), None)
        elif kind == "subagent.started":
            self.helpers[helper] = now
        elif kind in ("subagent.completed", "subagent.failed"):
            self.helpers.pop(helper, None)
        elif helper is None:
            self.own(kind, about, now)

    def own(self, kind, about, now):
        """A row of the agent at the top."""
        if kind in ("user.message", "assistant.turn_start"):
            turn_id = as_text(about.get("interactionId"))
            if self.state != "working" or turn_id not in (None, self.turn_id):
                self.state, self.since, self.turn_id = "working", now, turn_id
            if about.get("delivery") != STEERING:
                # A message during a turn can come while its tools still run.
                self.wants_tools = None
        elif kind == "assistant.message":
            self.wants_tools = bool(about.get("toolRequests"))
        elif kind == "assistant.turn_end" and not self.wants_tools or kind in ("abort", "session.error"):
            self.waits = {name: wait for name, wait in self.waits.items() if wait[2]}
            self.state, self.since = "error" if kind == "session.error" else "idle", now

    def now(self):
        """(state, reason, since when in nanoseconds)."""
        if self.waits:
            reason, since, _ = next(iter(self.waits.values()))
            return "blocked", reason, since
        if self.helpers and self.state != "working":
            return "working", None, next(iter(self.helpers.values()))
        return self.state, None, self.since


# What Look looks at, as it is in a line.
MARKS = [f'"{kind}"'.encode() for kind in (
    "session.start", "session.resume", "session.shutdown", "session.error", "user.message", "abort", "assistant.turn_start",
    "assistant.message", "assistant.turn_end", "permission.requested", "permission.completed", "tool.execution_start",
    "tool.execution_complete", "subagent.started", "subagent.completed", "subagent.failed")]


class CopilotCli(Source):
    agent = AGENT
    id = AGENT
    name = AGENT
    environment = ("COPILOT_HOME",)
    inner = (SESSIONS,)
    # Only when live() gives one.
    own_process = True

    @classmethod
    def default_directory(cls, environ=os.environ):
        return Path(environ.get("COPILOT_HOME") or home_dir(environ) / ".copilot")

    def __init__(self, directory=None):
        super().__init__(directory)
        self.root = self.directory / SESSIONS
        # What live() saw last, so that it only reads what is new.
        self._looks = {}

    def watches(self, parts):
        # A session has folders of its own, in which the agent keeps its work.
        return len(parts) == 1

    def source_of(self, path):
        parts = path.relative_to(self.root).parts if path.is_relative_to(self.root) else ()
        ours = len(parts) == 2 and (parts[1] == EVENTS or ARCHIVE.fullmatch(parts[1]))
        return path.with_name(EVENTS) if ours else None

    def find(self):
        return sorted(self.root.glob(f"*/{EVENTS}"))

    def follow(self, path, content=DEFAULT_CONTENT):
        return Follower(path, content)

    # A fork begins with a copy of the other session, which keeps its ids.
    originals = staticmethod(remove_copies)

    def holds(self):
        """The lock files of the sessions that were open and not closed properly, or still are."""
        return sorted(path for path in self.root.glob("*/inuse.*.hold") if HOLD.fullmatch(path.name))

    def looks(self, folders):
        """{folder: a Look, or the error} for open sessions. One without a file yet was not used."""
        found, kept = {}, {}
        for folder in folders:
            look = self._looks.get(folder) or Look()
            try:
                look.update(folder / EVENTS)
            except FileNotFoundError:
                look = Look()
            except (OSError, ValueError) as error:
                found[folder] = error
                continue
            found[folder] = kept[folder] = look
        self._looks = kept
        return found

    def live(self, proc=PROC):
        from stintd import live

        return live.copilot(self.directory, proc, self)

    def live_folders(self):
        return [self.root, *sorted({path.parent for path in self.holds()})]
