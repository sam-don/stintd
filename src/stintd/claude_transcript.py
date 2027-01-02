"""Turn Claude Code transcripts into events.

Claude Code writes one JSON object per line, and one model reply can span several
lines that share a message id. The format is undocumented. Lines and fields this
module does not understand are skipped, not guessed at.
"""

import json
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from stintd.events import DEFAULT_CONTENT, ModelCall, Tokens, ToolCall, Turn, clean_project
from stintd.pricing import cost_nano_usd
from stintd.processes import PROC
from stintd.source import Source, config_home, home_dir
from stintd.transcript import Subagent, Tail, Transcript, clip, compact_json, originals_first, parse_time
from stintd.transcript import as_count as _count, as_dict as _dict, as_text as _text

AGENT = "claude"
INTERRUPTED = "[Request interrupted by user"
# Text the program itself adds as a user message, before versions that say so.
NOT_A_PROMPT = ("<task-notification>", "<local-command-", "<bash-stdout>", "<bash-stderr>", INTERRUPTED)
ORIGINS = {"human": "human", "peer": "agent"}
# Checked because it becomes a metric label.
CLIENT = re.compile(r"[a-z][a-z0-9-]{0,39}")
# Entrypoints that run Claude through the Agent SDK map to client "sdk", and
# optionally carry an orchestrator hint used when no saved origin exists.
# Only programs that run Claude through the SDK belong here; a program that
# runs the plain `claude` CLI (like herdr) writes "cli" and needs no entry.
SDK_ENTRYPOINTS = {
    "sdk-cli": None,
    "sdk-py": None,
    "sdk-ts": None,
    "t3-code": "t3code",
}
COWORK = "local-agent-mode-sessions"
FINAL_STOPS = {"end_turn", "stop_sequence", "max_tokens", "refusal"}


@dataclass
class _Turn:
    id: str
    origin: str
    start_ns: int
    end_ns: int
    prompt: str
    client: str | None = None
    finished: bool = False
    interrupted: bool = False
    last_call: "_Call | None" = None
    project: str | None = None
    orchestrator: str | None = None


@dataclass
class _Call:
    id: str
    turn_id: str | None
    start_ns: int
    end_ns: int
    client: str | None = None
    model: str | None = None
    stop_reason: str | None = None
    error: bool = False
    aborted: bool = False
    fast: bool = False
    us_only: bool = False
    usage: dict = field(default_factory=dict)
    texts: list = field(default_factory=list)
    tools: dict = field(default_factory=dict)
    project: str | None = None
    orchestrator: str | None = None


def _blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _joined_text(content):
    parts = []
    for block in _blocks(content):
        if block.get("type") == "text" and _text(block.get("text")):
            parts.append(block["text"])
        elif block.get("type") == "image":
            parts.append("[image]")
    return "\n".join(parts)


def _read_usage(call, usage):
    """Keep the largest count seen, because each line repeats a growing total."""
    split = _dict(usage.get("cache_creation"))
    details = _dict(usage.get("output_tokens_details"))
    server = _dict(usage.get("server_tool_use"))
    for name, value in (
        ("input", usage.get("input_tokens")),
        ("cache_read", usage.get("cache_read_input_tokens")),
        ("cache_write", usage.get("cache_creation_input_tokens")),
        ("cache_write_5m", split.get("ephemeral_5m_input_tokens")),
        ("cache_write_1h", split.get("ephemeral_1h_input_tokens")),
        ("output", usage.get("output_tokens")),
        ("reasoning", details.get("thinking_tokens")),
        ("web_searches", server.get("web_search_requests")),
    ):
        call.usage[name] = max(call.usage.get(name, 0), _count(value))
    call.fast = call.fast or usage.get("speed") == "fast"
    call.us_only = call.us_only or usage.get("inference_geo") == "us"


def encode_folder(path):
    """Claude's project folder name: every non-alphanumeric character becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def resolve_project(cwd, folder):
    """The project folder for a recorded cwd, using the transcript folder when it matches."""
    cwd = clean_project(cwd)
    if cwd is None:
        return None
    if not folder or len(folder) > 200:
        return cwd
    current = Path(cwd)
    for candidate in (current, *current.parents):
        text = str(candidate)
        if encode_folder(text) == folder:
            return text
    return cwd


def _tokens(usage):
    long_lived = usage.get("cache_write_1h", 0)
    # Older versions give only the total. Those writes lasted five minutes.
    short_lived = max(usage.get("cache_write_5m", 0), usage.get("cache_write", 0) - long_lived)
    return Tokens(
        input=usage.get("input", 0),
        cache_read=usage.get("cache_read", 0),
        cache_write_5m=short_lived,
        cache_write_1h=long_lived,
        output=usage.get("output", 0),
        reasoning=min(usage.get("reasoning", 0), usage.get("output", 0)),
    )


class _Parser:
    """Takes rows one at a time. snapshot() can be called at any point."""

    def __init__(self, session_id, subagent, client=None, content="full", folder=None, cowork=False):
        self.out = Transcript(session_id, subagent)
        self.keep_messages = content in ("no_tool_content", "full")
        self.keep_tools = content == "full"
        # Fixed when the folder tells, or whatever the newest row says.
        self.fixed_client = client
        self.client = client
        self.orchestrator = None
        self.folder = folder
        self.cowork = cowork
        self.custom_title = None
        self.ai_title = None
        self.summary = None
        self.number = 0
        self.turns = []
        self.calls = {}
        self.results = {}
        self.turn_id = None
        self.says_turns = False
        self.now = 0
        self.request_ns = 0
        self.cwd = None

    def _project(self):
        if self.cowork:
            return None
        return resolve_project(self.cwd, self.folder)

    def made_up_id(self, number):
        """An id for a row without one, unique across transcripts."""
        helper = self.out.subagent.id if self.out.subagent else ""
        return f"{self.out.session_id}/{helper}/{number}"

    def line(self, line):
        self.number += 1
        if not line.strip():
            return
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            row = None
        if isinstance(row, dict):
            self.row(row, self.number)
        else:
            self.out.bad_lines += 1

    def row(self, row, number):
        kind = row.get("type")
        if kind == "derived-from":
            sessions = row.get("sessions")
            if isinstance(sessions, list) and any(_dict(s).get("via") == "fork" for s in sessions):
                self.out.fork = True
            return
        if row.get("forkedFrom") or row.get("sessionKind") == "bg":
            self.out.fork = True
        if self.out.subagent:
            # A subagent can start with rows copied from whoever launched it.
            if row.get("agentId") not in (None, self.out.subagent.id):
                return
        elif row.get("isSidechain") is True:
            return
        if kind == "custom-title":
            if self.keep_messages:
                self.custom_title = _text(row.get("customTitle")) or _text(row.get("title")) or self.custom_title
            return
        if kind == "ai-title":
            if self.keep_messages:
                self.ai_title = _text(row.get("aiTitle")) or _text(row.get("title")) or self.ai_title
            return
        if kind == "summary":
            if self.keep_messages:
                self.summary = _text(row.get("summary")) or self.summary
            return
        if row.get("isCompactSummary") is True:
            # It looks like a new prompt, but the same turn goes on, and its time is older.
            return
        self.now = parse_time(row.get("timestamp")) or self.now
        if _text(row.get("cwd")):
            self.cwd = row.get("cwd")
        client = _text(row.get("entrypoint"))
        if client and not self.fixed_client:
            if client in SDK_ENTRYPOINTS:
                self.client = "sdk"
                self.orchestrator = SDK_ENTRYPOINTS[client]
            else:
                self.client = client if CLIENT.fullmatch(client) else None
                self.orchestrator = None
        if kind == "user":
            self.user(row, number)
        elif kind == "assistant":
            self.assistant(row, number)
        elif kind == "system" and row.get("subtype") == "turn_duration" and self.turns:
            self.turns[-1].finished = True
            self.turns[-1].end_ns = max(self.turns[-1].end_ns, self.now)

    def user(self, row, number):
        content = _dict(row.get("message")).get("content")
        for block in _blocks(content):
            tool_id = _text(block.get("tool_use_id"))
            if block.get("type") == "tool_result" and tool_id:
                self.results[tool_id] = (
                    self.now,
                    block.get("is_error") is True,
                    clip(_joined_text(block.get("content"))) or "" if self.keep_tools else None,
                )
        self.request_ns = self.now
        prompt = "\n".join(
            b["text"] for b in _blocks(content) if b.get("type") == "text" and _text(b.get("text"))
        )
        if self.turns and (_text(row.get("interruptedMessageId")) or prompt.startswith(INTERRUPTED)):
            self.turns[-1].interrupted = True
        if self.out.subagent:
            # A subagent belongs to the turn that launched it, which is the first
            # one it names. Later rows name whatever turn the user has reached.
            self.turn_id = self.turn_id or _text(row.get("promptId"))
        elif self.starts_turn(row, prompt):
            self.turn_id = _text(row.get("promptId")) or _text(row.get("uuid")) or self.made_up_id(number)
            origin = row.get("turnOrigin")
            origin = "unknown" if origin is None else ORIGINS.get(str(origin), "system")
            if self.turns:
                self.turns[-1].finished = True
            self.turns.append(
                _Turn(self.turn_id, origin, self.now, self.now, (clip(prompt) or "") if self.keep_messages else "",
                      self.client, project=self._project(), orchestrator=self.orchestrator)
            )

    def starts_turn(self, row, prompt):
        if _text(row.get("turnOrigin")):
            self.says_turns = True
            return True
        if self.says_turns or not prompt.strip():
            return False
        return not (
            row.get("isMeta") is True
            or prompt.lstrip().startswith(NOT_A_PROMPT)
        )

    def assistant(self, row, number):
        message = _dict(row.get("message"))
        if not message:
            return
        model = _text(message.get("model"))
        failed = row.get("isApiErrorMessage") is True
        if model == "<synthetic>":
            # Written by the program, not a model. Only a failed request matters.
            if not failed:
                return
            model = None
        call_id = _text(message.get("id")) or _text(row.get("uuid")) or self.made_up_id(number)
        call = self.calls.get(call_id)
        if call is None:
            # The line is written when output arrives. The request was sent after
            # the prompt or tool result before it.
            project = self._project() if self.out.subagent else next(
                (turn.project for turn in self.turns if turn.id == self.turn_id), self._project()
            )
            call = _Call(call_id, self.turn_id, self.request_ns or self.now, self.now, self.client, project=project,
                         orchestrator=self.orchestrator)
            self.calls[call_id] = call
            if self.turns:
                self.turns[-1].last_call = call
        call.end_ns = max(call.end_ns, self.now)
        call.model = call.model or model
        call.stop_reason = _text(message.get("stop_reason")) or call.stop_reason
        call.error = call.error or failed
        call.aborted = call.aborted or row.get("isAbortedMidStream") is True
        _read_usage(call, _dict(message.get("usage")))
        for block in _blocks(message.get("content")):
            if block.get("type") == "text" and _text(block.get("text")):
                text = clip(block["text"]) if self.keep_messages else None
                if text and text not in call.texts:
                    call.texts.append(text)
            elif block.get("type") == "tool_use" and _text(block.get("id")):
                arguments = None
                if self.keep_tools:
                    arguments = compact_json(block.get("input"))
                call.tools.setdefault(block["id"], (_text(block.get("name")) or "unknown", arguments, self.now))

    def snapshot(self):
        out = replace(self.out, turns=[], model_calls=[], tool_calls=[], hints={})
        helper = out.subagent
        calls = list(self.calls.values())
        turn_ends = {}
        for call in calls:
            ends = [call.end_ns, *(self.results[t][0] for t in call.tools if t in self.results)]
            turn_ends[call.turn_id] = max(turn_ends.get(call.turn_id, 0), *ends)
            waiting = any(tool_id not in self.results for tool_id in call.tools)
            # The line with the tool call itself can come after this.
            waiting = waiting or (call.stop_reason == "tool_use" and not call.tools)
            ended = call.stop_reason is not None or call.error or call.aborted
            tokens = _tokens(call.usage)
            out.model_calls.append(
                ModelCall(
                    agent=AGENT,
                    session_id=out.session_id,
                    turn_id=call.turn_id,
                    id=call.id,
                    model=call.model,
                    start_ns=min(call.start_ns, call.end_ns),
                    end_ns=call.end_ns,
                    complete=call is not calls[-1] or (ended and not waiting),
                    error=call.error,
                    stop_reason=call.stop_reason,
                    tokens=tokens,
                    cost_nano_usd=cost_nano_usd(
                        call.model,
                        tokens,
                        fast=call.fast,
                        us_only=call.us_only,
                        web_searches=call.usage.get("web_searches", 0),
                        at_ns=call.end_ns,
                    ),
                    subagent_id=helper.id if helper else None,
                    subagent_name=helper.name if helper else None,
                    parent_tool_id=helper.parent_tool_id if helper else None,
                    client=call.client,
                    project=call.project,
                    output="\n\n".join(call.texts) or None,
                )
            )
            if call.orchestrator:
                out.hints[("model_call", call.id)] = call.orchestrator
            for tool_id, (name, arguments, started) in call.tools.items():
                end_ns, error, output = self.results.get(tool_id, (None, False, None))
                out.tool_calls.append(
                    ToolCall(
                        agent=AGENT,
                        session_id=out.session_id,
                        turn_id=call.turn_id,
                        id=tool_id,
                        model_call_id=call.id,
                        name=name,
                        start_ns=started,
                        end_ns=None if end_ns is None else max(started, end_ns),
                        error=error,
                        input=arguments,
                        output=output,
                    )
                )
        for turn in self.turns:
            out.turns.append(self.turn(turn, turn_ends.get(turn.id, 0)))
            if turn.orchestrator:
                out.hints[("turn", turn.id)] = turn.orchestrator
        return out

    def forget(self, turn_ids, call_ids):
        """Drop saved turns and calls that later lines cannot change."""
        turns = {turn.id: turn for turn in self.turns}
        for call in list(self.calls.values())[:-1]:
            if call.id not in call_ids or any(t not in self.results for t in call.tools):
                continue
            ends = [call.end_ns, *(self.results.pop(t)[0] for t in call.tools)]
            if call.turn_id in turns:
                turn = turns[call.turn_id]
                turn.end_ns = max(turn.end_ns, *ends)
            del self.calls[call.id]
        self.turns = [t for t in self.turns[:-1] if t.id not in turn_ids] + self.turns[-1:]

    def turn(self, turn, last_ns):
        last, outcome = turn.last_call, None
        if turn.interrupted or (last and last.aborted):
            outcome = "interrupted"
        elif last and last.error:
            outcome = "error"
        elif turn.finished or (last and last.stop_reason in FINAL_STOPS):
            outcome = "completed"
        return Turn(
            agent=AGENT,
            session_id=self.out.session_id,
            id=turn.id,
            origin=turn.origin,
            start_ns=turn.start_ns,
            end_ns=max(turn.end_ns, last_ns),
            outcome=outcome,
            client=turn.client,
            project=turn.project,
            title=(self.custom_title or self.ai_title or self.summary) if self.keep_messages else None,
            prompt=turn.prompt or None,
        )


def parse(lines, session_id, subagent=None, client=None, content="full", folder=None, cowork=False):
    """Parse transcript lines, given as text or bytes."""
    parser = _Parser(session_id, subagent, client, content=content, folder=folder, cowork=cowork)
    for line in lines:
        parser.line(line)
    return parser.snapshot()


def _subagent(path):
    """Describe a subagent from its file name and the small file beside it."""
    try:
        meta = _dict(json.loads(path.with_suffix(".meta.json").read_bytes()))
    except (OSError, ValueError, RecursionError):
        meta = {}
    return Subagent(
        id=path.stem.removeprefix("agent-"),
        name=_text(meta.get("agentType")),
        parent_tool_id=_text(meta.get("toolUseId")),
    )


def _folder_name(path):
    parts = Path(path).parts
    if "projects" in parts:
        index = max(i for i, part in enumerate(parts) if part == "projects")
        if index + 1 < len(parts):
            return parts[index + 1]
    return None


def _identity(path, client=None):
    """The session id, subagent, and client. A subagent takes its parent's session id."""
    if client is None:
        client = "cowork" if COWORK in path.parts else None
    if "subagents" in path.parts and path.name.startswith("agent-"):
        last = len(path.parts) - 1 - path.parts[::-1].index("subagents")
        return path.parts[last - 1], _subagent(path), client
    return path.stem, None, client


def _place(path, client=None):
    session_id, subagent, client = _identity(path, client)
    cowork = client == "cowork" or COWORK in Path(path).parts
    return session_id, subagent, client, _folder_name(path), cowork


def read(path, content="full", client=None):
    """Parse one whole transcript file."""
    path = Path(path)
    with path.open("rb") as handle:
        session_id, subagent, client, folder, cowork = _place(path, client)
        return parse(handle, session_id, subagent, client, content=content, folder=folder, cowork=cowork)


class Follower:
    """Reads a transcript as it grows, keeping only the content allowed by `content`."""

    keep = False

    def __init__(self, path, content=DEFAULT_CONTENT, client=None):
        self.path = Path(path)
        self.content = content
        self.client = client
        self.tail = Tail(path)
        self._restart()

    def _restart(self):
        session_id, subagent, client, folder, cowork = _place(self.path, self.client)
        self.parser = _Parser(session_id, subagent, client, content=self.content, folder=folder, cowork=cowork)

    def update(self):
        """Read complete new lines and return the transcript so far."""
        self.tail.read(self._restart, lambda line: self.parser.line(line))
        helper = self.parser.out.subagent
        if helper and helper.parent_tool_id is None:
            # The file that describes a subagent can appear after its transcript.
            self.parser.out.subagent = _subagent(self.path)
        return self.parser.snapshot()

    def forget(self, events):
        """These events are saved, so stop keeping them in memory."""
        self.parser.forget(
            {e.id for e in events if e.type == "turn"}, {e.id for e in events if e.type == "model_call"}
        )


def find(config):
    """Every session and subagent transcript under one Claude config folder."""
    projects = Path(config) / "projects"
    return sorted([*projects.glob("*/*.jsonl"), *projects.glob("*/*/subagents/**/agent-*.jsonl")])


def remove_copies(transcripts):
    """Keep each turn and model call once across files.

    A forked or backgrounded session, and some subagents, begin with a copy of
    another transcript, usage included. The original keeps the shared part. Returns
    (transcript as read, transcript without copies) pairs.
    """
    ordered = sorted(transcripts, key=originals_first)
    turns, calls, kept = set(), set(), []
    for transcript in ordered:
        own_turns = [t for t in transcript.turns if t.id not in turns]
        own_calls = [c for c in transcript.model_calls if c.id not in calls]
        own_ids = {c.id for c in own_calls}
        turns.update(t.id for t in own_turns)
        calls.update(own_ids)
        own_tools = [t for t in transcript.tool_calls if t.model_call_id in own_ids]
        kept.append((transcript, replace(transcript, turns=own_turns, model_calls=own_calls, tool_calls=own_tools)))
    return kept


class Claude(Source):
    agent = AGENT
    id = "claude"
    name = "claude"
    client = None
    environment = ("CLAUDE_CONFIG_DIR",)
    inner = ("projects", "sessions")
    own_process = True

    @classmethod
    def default_directory(cls, environ=os.environ):
        return Path(environ.get("CLAUDE_CONFIG_DIR") or home_dir(environ) / ".claude")

    def __init__(self, config=None):
        super().__init__(config)
        # What the last live() had to leave out.
        self.live_problems = []
        self.config = self.directory
        self.root = self.config / "projects"

    def source_of(self, path):
        return path if path.suffix == ".jsonl" and path.is_relative_to(self.root) else None

    def find(self):
        return find(self.config)

    def follow(self, path, content=DEFAULT_CONTENT):
        return Follower(path, content=content, client=self.client)

    def read(self, path, content="full"):
        return read(path, content=content, client=self.client)

    originals = staticmethod(remove_copies)

    def live(self, proc=PROC):
        from stintd import live

        unclear = []
        sessions = live.claude(self.directory, proc, unclear)
        self.live_problems = [f"nothing says whether the program that wrote {path} still runs" for path in unclear]
        return sessions

    def live_folders(self):
        return [self.directory / "sessions"]


class Cowork(Claude):
    """Cowork sessions of Claude Desktop, each with a Claude folder of its own.

    The Code tab of Claude Desktop uses the same folder as Claude Code.
    """

    id = "claude-cowork"
    name = "claude cowork"
    client = "cowork"
    environment = ()
    inner = ()
    own_process = False

    @classmethod
    def default_directory(cls, environ=os.environ):
        return config_home(environ) / "Claude" / COWORK

    def __init__(self, root=None):
        super().__init__(root)
        self.root = self.directory

    def watches(self, parts):
        # account / organisation / session / .claude / projects / ...
        # The same tree holds plugins and skills, which are not sessions.
        return len(parts) <= 3 or (parts[3] == ".claude" and (len(parts) == 4 or parts[4] == "projects"))

    def source_of(self, path):
        parts = path.relative_to(self.root).parts if path.is_relative_to(self.root) else ()
        return path if path.suffix == ".jsonl" and parts[3:5] == (".claude", "projects") else None

    def find(self):
        return [path for config in sorted(self.root.glob("*/*/*/.claude")) for path in find(config)]

    def live(self, proc=PROC):
        # Nothing in these folders says which sessions are open.
        return []

    def live_folders(self):
        return []
