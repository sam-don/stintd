"""Turn sessions of Gemini CLI into events.

A session is a file with one JSON object per line: what the session is, messages, and changes to what came before.
Messages are written again, with the same id, as their tools go on. The format is undocumented. It was read from
Gemini CLI 0.74.1 and its source. What this module does not understand is skipped. Older versions wrote a session as one
JSON object, with the same messages in it.

The model's thoughts and the context that Gemini CLI adds by itself are in these files too. They are never kept.
"""

import hashlib
import json
import os
import re
from contextlib import suppress
from dataclasses import dataclass, replace
from glob import escape
from pathlib import Path

from stintd import gemini_outfile
from stintd.codex import remove_copies
from stintd.events import DEFAULT_CONTENT, ModelCall, Tokens, ToolCall, Turn, clean_project
from stintd.pricing import cost_nano_usd
from stintd.source import Source, home_dir
from stintd.transcript import Subagent, Tail, Transcript, as_dict, as_json_text, as_text, clip, parse_time

AGENT = "gemini-cli"
STORE, CHATS, PROJECT = "tmp", "chats", ".project_root"
SESSION = re.compile(r"session-(?:\d{4}-\d\d-\d\dT\d\d-\d\d|\d+)-.+\.jsonl?")
# Gemini CLI writes these itself, as if the user had. After the last one the model goes on with the same turn.
CONTEXT, NUDGE = ("<session_context>", "<hook_context>", "Here is the user's editor context as a JSON object.",
                  "Here is a summary of changes in the user's editor context,"), "[System: You "
# The tool that launches a subagent.
LAUNCH = "invoke_agent"
ENDED, CANCELLED = ("success", "error", "cancelled"), "cancelled"
# How many sessions to keep open only because they have subagents.
MAX_PARENTS = 8


@dataclass
class _Turn:
    id: str
    # Its place among the messages of the user.
    place: int
    start_ns: int
    end_ns: int
    prompt: str | None
    # Whether another session did this, and this file only has a copy.
    copied: bool
    # The turn before it, as long as it is not known whether this is one.
    before: "_Turn | None"
    # Whether the model did anything.
    active: bool = False
    # The newest answer, and whether it is the last one, or all its tools were cancelled.
    answer: str | None = None
    answered: bool = False
    stopped: bool = False
    # Whether the user went back to before it, or began another one.
    over: bool = False

    @property
    def outcome(self):
        if self.answered:
            return "completed"
        # It may go on in the session that it was copied from, and only that one knows.
        return "interrupted" if (self.stopped or self.over) and not self.copied else None


@dataclass
class _Row:
    """An answer, which can come again with more about its tools."""

    turn: _Turn | None
    start_ns: int
    end_ns: int
    # Whether the user ran the tool, such as with a command of Gemini CLI, and no model.
    by_user: bool


@dataclass
class _Tool:
    id: str
    row_id: str
    turn: _Turn | None
    name: str
    start_ns: int
    end_ns: int | None = None
    error: bool = False
    input: str | None = None
    output: str | None = None
    # The subagent that it launched, once it has ended, and what kind it is.
    helper_id: str | None = None
    helper_name: str | None = None


@dataclass
class Link:
    """What launched a subagent."""

    turn_id: str | None = None
    tool_id: str | None = None
    name: str | None = None
    # False while several could have, and the one that did is still to be written down.
    sure: bool = True


def load(text):
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def parts_of(content):
    """A message is a text, or a list of parts."""
    if isinstance(content, str):
        return [{"text": content}] if content else []
    return [as_dict(part) for part in content] if isinstance(content, list) else []


def text_of(content):
    return "\n".join(text for part in parts_of(content) if part.get("thought") is not True and (text := as_text(part.get("text"))))


def _tokens(used):
    """Buckets that do not overlap, or None when nothing was used or the numbers contradict each other."""
    used = as_dict(used)
    asked, answer, cached, read, thoughts = (used.get(name) for name in ("input", "output", "cached", "tool", "thoughts"))
    found = [asked, answer, *(n for n in (cached, read, thoughts) if n is not None)]
    if not all(type(n) is int and n >= 0 for n in found) or not any(found):
        return None
    # What Google's own tools read, and the thoughts, are not in the first two.
    asked, answer, cached = asked + (read or 0), answer + (thoughts or 0), cached or 0
    return None if cached > asked else Tokens(input=asked - cached, cache_read=cached, output=answer, reasoning=thoughts)


def _result(result):
    """What a tool gave back, without the envelope that the model gets it in."""
    if not isinstance(result, list):
        return as_json_text(result)
    texts = []
    for part in map(as_dict, result):
        answer = as_dict(part.get("functionResponse")).get("response")
        if isinstance(answer, dict) and len(answer) == 1:
            [answer] = answer.values()
        texts.append(as_json_text(answer) or as_text(part.get("text")))
    return clip("\n".join(filter(None, texts)))


class _Parser:
    """Takes rows one at a time. snapshot() can be called at any point."""

    def __init__(self, path, content):
        self.keep_messages = content in ("no_tool_content", "full")
        self.keep_tools = content == "full"
        # A subagent has a file of its own, in a folder with the name of the session that launched it.
        self.parent = path.parent.name if path.parent.parent.name == CHATS else None
        self.out = Transcript(self.parent or path.stem, Subagent(path.stem) if self.parent else None)
        self.known = False
        self.project_hash = self.title = None
        self.created_ns = self.now = self.request_ns = 0
        # Turns that are not saved yet, the one that goes on, and the place of each message of the user among them.
        self.turns, self.turn, self.places = {}, None, {}
        # Turns from rows that could still turn out to be a copy of the conversation.
        self.fresh = []
        self.rows, self.calls, self.tools = {}, {}, {}
        # All that a subagent needs to find what launched it. They stay when they are saved.
        self.prompts, self.launches = [], {}
        self.saved = set()

    def line(self, line):
        if not line.strip():
            return
        row = load(line)
        if isinstance(row, dict):
            self.take(row)
        else:
            self.out.bad_lines += 1

    def take(self, row):
        if "$rewindTo" in row:
            self.fresh = []
            self.rewind(row["$rewindTo"])
        elif "$patch" in row:
            self.forget_copies()
        elif "$set" in row:
            # This follows each row that was new.
            self.fresh = []
            changes = as_dict(row["$set"])
            self.title = as_text(changes.get("summary")) or self.title
            self.messages(changes.get("messages"))
        elif as_text(row.get("type")):
            self.message(row)
        elif "sessionId" in row:
            self.about(row)

    def about(self, row):
        self.title = as_text(row.get("summary")) or self.title
        if self.known or not as_text(row.get("sessionId")):
            return
        self.known = True
        helper = self.parent or row.get("kind") == "subagent"
        self.out.subagent = Subagent(row["sessionId"]) if helper else None
        self.out.session_id = self.parent or row["sessionId"]
        self.project_hash = as_text(row.get("projectHash"))
        self.created_ns = self.now = parse_time(row.get("startTime"))

    def messages(self, rows):
        for row in rows if isinstance(rows, list) else []:
            self.message(as_dict(row))

    def message(self, row):
        row_id = as_text(row.get("id"))
        at = parse_time(row.get("timestamp")) or self.now
        if not row_id or not at:
            return
        self.now = at
        # An imported session begins with rows from before it was made.
        self.out.fork = self.out.fork or at < self.created_ns
        if row.get("type") == "user":
            self.asked(row_id, at, row)
        elif row.get("type") == "gemini":
            self.answered(row_id, at, row)

    # Turns.

    def asked(self, row_id, at, row):
        """A message to the model: a request, the result of a tool, or something that Gemini CLI adds."""
        if row_id in self.places:
            return
        self.places[row_id] = len(self.places)
        self.request_ns = at
        parts, text = parts_of(row.get("content")), text_of(row.get("content"))
        if self.out.subagent or not parts or text.startswith(CONTEXT) or any("functionResponse" in part for part in parts):
            return
        if text.startswith(NUDGE):
            if self.turn:
                self.turn.answered = False
            return
        # What the user typed, when that is not what the model got.
        said = clip(text_of(row.get("displayContent")) or text) if self.keep_messages else None
        self.turn = self.turns[row_id] = _Turn(row_id, self.places[row_id], at, at, said, at < self.created_ns, self.turn)
        self.fresh.append(self.turn)
        self.prompts.append(self.turn)

    def forget_copies(self):
        """When Gemini CLI shortens the conversation, it writes what is left again, with new ids, and then what it removed."""
        for turn in reversed(self.fresh):
            self.turns.pop(turn.id, None)
            self.prompts.pop()
            self.turn = turn.before
        self.fresh = []

    def settle(self, turn):
        """This was a request, so the turns before it are over. Until now it could also be context for the next request."""
        # A copy has no answer with a model or tokens, so neither this nor what came before it is one.
        self.fresh = []
        turn.active, before, turn.before = True, turn.before, None
        while before:
            before.over, before = True, before.before

    def rewind(self, row_id):
        """The user went back, or Gemini CLI took back a request that was cancelled or failed."""
        if not isinstance(row_id, str) or row_id not in self.places:
            return
        for turn in self.turns.values():
            turn.over = turn.over or turn.place >= self.places[row_id]
        if self.turn and self.turn.over:
            self.settle(self.turn)

    # Answers, and the tools they ask for.

    def answered(self, row_id, at, row):
        found = row.get("toolCalls")
        tools = [as_dict(tool) for tool in found] if isinstance(found, list) else []
        model, tokens, text = as_text(row.get("model")), _tokens(row.get("tokens")), text_of(row.get("content"))
        about = self.rows.get(row_id)
        if about is None:
            # What a model asks for is written down a moment after its answer.
            by_user = bool(model and tools and not (tokens or text or row.get("thoughts")))
            about = self.rows[row_id] = _Row(None if by_user else self.turn, min(self.request_ns or at, at), at, by_user)
        turn = about.turn
        # Without a model and tokens it is not an answer, but a part of the conversation that Gemini CLI made up.
        if tokens or model and not about.by_user:
            new = row_id not in self.calls and ("model_call", row_id) not in self.saved
            if new or row_id in self.calls:
                self.calls[row_id] = ModelCall(
                    agent=AGENT, session_id=self.out.session_id, turn_id=turn and turn.id, id=row_id, model=model,
                    start_ns=about.start_ns, end_ns=about.end_ns, complete=True, error=False, stop_reason=None, tokens=tokens,
                    cost_nano_usd=cost_nano_usd(model, tokens, at_ns=about.end_ns) if tokens else None,
                    output=clip(text) if self.keep_messages else None)
            if turn:
                if not turn.active:
                    self.settle(turn)
                if new or turn.answer == row_id:
                    turn.answer, turn.answered = row_id, not tools
                    turn.stopped = bool(tools) and all(tool.get("status") == CANCELLED for tool in tools)
                turn.end_ns = max(turn.end_ns, about.end_ns)
        for number, tool in enumerate(tools):
            self.tool(row_id, about, f"{row_id}/{as_text(tool.get('id')) or f'#{number}'}", tool)

    def tool(self, row_id, about, tool_id, row):
        name, asked = as_text(row.get("name")) or "unknown", row.get("args")
        tool = self.tools.get(tool_id) or self.launches.get(tool_id)
        if tool is None:
            if ("tool_call", tool_id) in self.saved:
                return
            tool = self.tools[tool_id] = _Tool(tool_id, row_id, about.turn, name, about.end_ns)
        if self.keep_tools:
            tool.input = as_json_text(asked)
        if row.get("status") in ENDED:
            tool.end_ns = max(tool.start_ns, parse_time(row.get("timestamp")))
            tool.error = row["status"] != "success"
            if self.keep_tools:
                tool.output = _result(row.get("result"))
            if tool.turn:
                tool.turn.end_ns = max(tool.turn.end_ns, tool.end_ns)
            self.request_ns = max(self.request_ns, tool.end_ns)
        tool.helper_id = as_text(row.get("agentId"))
        if tool.helper_id or name == LAUNCH:
            tool.helper_name = as_text(as_dict(asked).get("agent_name")) or (None if name == LAUNCH else name)
            self.launches[tool_id] = tool

    def link(self, helper_id, start_ns):
        """The turn and the tool of this session that launched a subagent."""
        found = [tool for tool in self.launches.values() if tool.helper_id == helper_id]
        if not found:
            # Its id is only written down when it has ended.
            found = [tool for tool in self.launches.values()
                     if tool.helper_id is None and tool.start_ns <= start_ns <= (tool.end_ns or start_ns)]
        if len(found) == 1:
            [tool] = found
            return Link(tool.turn and tool.turn.id, tool.id, tool.helper_name)
        turn = next((turn for turn in reversed(self.prompts) if turn.start_ns <= start_ns), None)
        # In older versions any tool of the turn that still runs can turn out to be the one.
        found = found or [tool for tool in self.tools.values() if tool.turn is turn and tool.start_ns <= start_ns]
        return Link(turn and turn.id, sure=all(tool.end_ns for tool in found))

    def snapshot(self, project=None, link=None):
        out = replace(self.out, turns=[], model_calls=[], tool_calls=[])
        session_id, title = out.session_id, clip(self.title) if self.keep_messages else None
        for turn in self.turns.values():
            # Anything that the user said after it, and that it did nothing for, can also have been context.
            if turn.active or turn is self.turn:
                out.turns.append(Turn(
                    agent=AGENT, session_id=session_id, id=turn.id, origin="human", start_ns=turn.start_ns, end_ns=turn.end_ns,
                    outcome=turn.outcome, project=project, title=title, prompt=turn.prompt))
        more = {"project": project}
        if out.subagent:
            link = link or Link()
            out.subagent = replace(out.subagent, name=link.name, parent_tool_id=link.tool_id)
            more |= {"turn_id": link.turn_id, "subagent_id": out.subagent.id, "subagent_name": link.name,
                     "parent_tool_id": link.tool_id, "complete": link.sure}
        out.model_calls = [replace(call, **more) for call in self.calls.values()]
        for tool in self.tools.values():
            out.tool_calls.append(ToolCall(
                agent=AGENT, session_id=session_id, id=tool.id, turn_id=link.turn_id if out.subagent else tool.turn and tool.turn.id,
                model_call_id=None if self.rows[tool.row_id].by_user else tool.row_id, name=tool.name, start_ns=tool.start_ns,
                end_ns=tool.end_ns, error=tool.error, input=tool.input, output=tool.output))
        return out

    def forget(self, saved):
        """Drop what is saved. A late result of a saved turn or call still finds its tool."""
        self.saved |= {(kind, i) for kind, i in saved if kind != "turn"}
        for kind, found in (("turn", self.turns), ("model_call", self.calls), ("tool_call", self.tools)):
            for i in [i for i in found if (kind, i) in saved]:
                if kind == "turn":
                    found[i].prompt = None
                del found[i]


def project_of(path, project_hash):
    """The folder that a session ran in. Gemini CLI writes it in a file beside the sessions."""
    chats = next((folder for folder in path.parents[:2] if folder.name == CHATS), None)
    if chats is None:
        return None
    try:
        folder = (chats.parent / PROJECT).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    if project_hash and hashlib.sha256(folder.encode()).hexdigest() != project_hash:
        # It is the folder of another project.
        return None
    return clean_project(folder)


class Follower:
    """Reads a session as it grows, keeping only the content allowed by `content`."""

    keep = False

    def __init__(self, path, content=DEFAULT_CONTENT, link=lambda path, helper_id, start_ns: None):
        self.path, self.content, self.link = Path(path), content, link
        self.tail = Tail(path) if self.path.suffix == ".jsonl" else None
        self.project = None
        self._restart()

    def _restart(self):
        self.parser = _Parser(self.path, self.content)

    def read_whole(self):
        """An older version, which wrote the whole file again each time."""
        self._restart()
        found = load(self.path.read_bytes())
        if isinstance(found, dict):
            self.parser.about(found)
            self.parser.messages(found.get("messages"))
        else:
            self.parser.out.bad_lines += 1

    def read(self):
        if self.tail:
            self.tail.read(self._restart, lambda line: self.parser.line(line))
        else:
            self.read_whole()
        return self.parser

    def update(self):
        parser = self.read()
        self.project = self.project or project_of(self.path, parser.project_hash)
        if not parser.parent:
            return parser.snapshot(self.project)
        return parser.snapshot(self.project, self.link(self.path, parser.out.subagent.id, parser.created_ns or parser.request_ns))

    def forget(self, events):
        self.parser.forget({(event.type, event.id) for event in events})


def home_of(path):
    """The folder of Gemini CLI that a session is in, or the closest to it. None when it is not a session."""
    path = Path(path)
    if path.parent.parent.name == CHATS and path.suffix == ".jsonl":
        path = path.parent
    elif not SESSION.fullmatch(path.name):
        return None
    return path.parents[:4][-1] if path.parent.name == CHATS else path.parent


class GeminiCli(Source):
    agent = AGENT
    id = "gemini-cli"
    name = "gemini-cli"
    # The folder that it uses in place of the home folder.
    environment = ("GEMINI_CLI_HOME",)

    @classmethod
    def default_directory(cls, environ=os.environ):
        return Path(environ.get("GEMINI_CLI_HOME") or home_dir(environ)) / ".gemini"

    @classmethod
    def outer_folder(cls, path):
        # Many other folders have this name.
        return path.parent if path.name == STORE and path.parent.name == ".gemini" else None

    def __init__(self, directory=None):
        super().__init__(directory)
        # Its other folders belong to the Antigravity apps.
        self.root = self.directory / STORE
        # Beside them, so nothing says when it changes. It is read at every full look.
        self.telemetry, self._telemetry = self.directory / gemini_outfile.NAME, None
        self._parents = {}

    def watches(self, parts):
        return len(parts) < 2 or parts[1] == CHATS

    def source_of(self, path):
        if path == self.telemetry:
            return path
        parts = path.relative_to(self.root).parts if path.is_relative_to(self.root) else ()
        if len(parts) not in (3, 4) or parts[1] != CHATS:
            return None
        return path if (SESSION.fullmatch(path.name) if len(parts) == 3 else path.suffix == ".jsonl") else None

    def find(self):
        found = sorted(path for pattern in ("session-*.json*", "*/*.jsonl") for path in self.root.glob(f"*/{CHATS}/{pattern}")
                       if self.source_of(path))
        with suppress(FileNotFoundError, NotADirectoryError):
            if self.telemetry.stat().st_size:
                found.append(self.telemetry)
        return found

    def follow(self, path, content=DEFAULT_CONTENT):
        if path == self.telemetry:
            self._telemetry = gemini_outfile.Follower(path, content)
            return self._telemetry
        return Follower(path, content, self.link)

    def clean(self, store, now_ns):
        """Keep the telemetry small, and remove it once Gemini CLI no longer writes it."""
        with suppress(OSError):
            gemini_outfile.trim(self.telemetry, self._telemetry, remove=not gemini_outfile.is_named(self.directory))
        if self._telemetry is None:
            # It was saved before stintd started again, so nobody read it since. Only who reads it can take it out.
            store.forget_file(self.telemetry)

    def link(self, path, helper_id, start_ns):
        """What launched the subagent with this file, or None when the session that did is gone."""
        chats, session_id = path.parent.parent, path.parent.name
        # The name of a session ends with the start of its id. The older kind of file comes last.
        for parent in sorted(chats.glob(f"session-*-{escape(session_id[:8])}.json*"), reverse=True):
            if not SESSION.fullmatch(parent.name):
                continue
            # The newest goes to the end, and the one that was not used for the longest time is dropped.
            follower = self._parents.pop(parent, None) or Follower(parent, "metadata_only")
            try:
                parser = follower.read()
            except OSError:
                continue
            # A tool that still runs stays, because only its end can say that it launched a subagent.
            follower.forget([event for event in parser.snapshot().events() if event.type != "tool_call" or event.end_ns])
            self._parents[parent] = follower
            if len(self._parents) > MAX_PARENTS:
                del self._parents[next(iter(self._parents))]
            if parser.out.session_id == session_id:
                return parser.link(helper_id, start_ns)
        return None

    def originals(self, transcripts):
        return remove_copies(transcripts)
