"""Turn sessions of OpenAI Codex into events.

The CLI, the editor extension, the SDK and programs such as T3 Code all write the same files, called
rollouts: one JSON object per line, with a `type` and a `payload`. The format is undocumented. It was
read from Codex 0.180.0 and its source. What this module does not understand is skipped.

Codex calls a conversation a thread. A subagent is a thread of its own, in a file of its own, that
names the thread and turn at the top. Instructions, encrypted reasoning, and the ids of accounts are in
these files too. They are never kept.
"""

import json
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from stintd.events import DEFAULT_CONTENT, ModelCall, Tokens, ToolCall, Turn, clean_project
from stintd.pricing import cost_nano_usd
from stintd.processes import PROC
from stintd.source import Source, home_dir
from stintd.transcript import Subagent, Tail, Transcript, as_count, as_dict, as_json_text, as_text, clip, originals_first, parse_time

AGENT = "codex"
SECOND = 1_000_000_000
SESSIONS, ARCHIVED, LOCKS, TITLES = "sessions", "archived_sessions", "thread-writer-locks", "session_index.jsonl"
# The desktop app can copy the sessions of other agents into threads of its own, and lists them here. stintd reads those
# agents itself. The user can go on with such a thread, in the same file.
IMPORTS = "external_agent_session_imports.json"
# Codex writes these for its own turns, and never for a copied one.
OWN = ("turn_context", "token_usage_record")
ROLLOUT = re.compile(r"rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?:_.+)?\.jsonl")
THREAD = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
T3_CODE = "T3 Code"
# The program that made the thread, in its own words. It stays when another one goes on with the thread.
CLIENTS = {"codex-tui": "cli", "codex_cli_rs": "cli", "codex_exec": "cli", "Codex Desktop": "app", "codex_vscode": "ide",
           "codex_sdk_ts": "sdk", T3_CODE: "sdk"}
# Who began a turn. Codex lets other programs write anything here, so the rest is unknown.
ORIGINS = {"user": "human", "exec": "human", "goal": "system", "daemon_recovery": "system",
           "memory_consolidation": "system", "guardian_review": "system"}
# The reviewer that can approve commands instead of the user.
REVIEWER = "guardian"
# The service tiers with a known price: none chosen, the ordinary one, and Fast.
STANDARD, FAST = (None, "default"), "priority"
USAGE = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens")
CALLS = {"function_call": None, "custom_tool_call": None, "tool_search_call": "tool_search", "local_shell_call": "local_shell",
         "web_search_call": "web_search", "image_generation_call": "image_generation"}
OUTPUTS = ("function_call_output", "custom_tool_call_output", "tool_search_output")
# OpenAI runs these, and Codex only writes them down when they have ended.
HOSTED = ("web_search_call", "image_generation_call")
BEGAN, ENDED, ABORTED = "task_started", "task_complete", "turn_aborted"


@dataclass
class _Turn:
    id: str
    origin: str
    start_ns: int
    end_ns: int
    project: str | None
    # Whether another thread did this, and this file only has a copy.
    copied: bool = False
    outcome: str | None = None
    closed: bool = False
    # Some versions write each prompt down in two ways. The first one counts.
    prompts_from: str | None = None
    prompts: list = field(default_factory=list)
    # How many tool calls have each id.
    used: dict = field(default_factory=dict)


@dataclass
class _Tool:
    id: str
    # As the model gave it, which may not be unique.
    call_id: str
    turn: _Turn | None
    name: str
    start_ns: int
    input: str | None
    end_ns: int | None = None
    error: bool = False
    output: str | None = None
    model_call_id: str | None = None
    # False until it is known which model call asked for it.
    settled: bool = False


def load(line):
    try:
        return json.loads(line)
    except (ValueError, RecursionError):
        return None


def client_of(meta):
    return CLIENTS.get(as_text(meta.get("originator")))


def thread_of(path):
    """The thread that a file belongs to, from its name, or None when it is not a rollout."""
    match = ROLLOUT.fullmatch(Path(path).name)
    return match.group(1) if match else None


def helper_of(meta):
    """The Subagent that a thread is, or None when it is a session of its own."""
    source = as_dict(meta.get("source"))
    helper, thread_source = source.get("subagent"), meta.get("thread_source")
    if helper is None and source.get("internal") == REVIEWER:
        helper = REVIEWER
    if helper is None and thread_source not in ("subagent", "guardian_review"):
        return None
    name = as_text(helper) or as_text(as_dict(helper).get("other")) or as_text(meta.get("agent_role")) \
        or as_text(as_dict(as_dict(helper).get("thread_spawn")).get("agent_role"))
    return Subagent(as_text(meta.get("id")) or "unknown", REVIEWER if thread_source == "guardian_review" else name)


def session_of(meta, thread):
    """The session that a thread belongs to. For a subagent that is the thread at the top."""
    own = as_text(meta.get("id")) or thread
    if helper_of(meta) is None:
        return own
    spawned = as_dict(as_dict(as_dict(meta.get("source")).get("subagent")).get("thread_spawn"))
    # Older versions only name the thread above.
    return as_text(meta.get("session_id")) or as_text(meta.get("parent_thread_id")) or as_text(spawned.get("parent_thread_id")) or own


def _counts(usage):
    """The five counts, or None when one is missing or not a count."""
    found = [usage.get(name, 0 if name == "cache_write_input_tokens" else None) for name in USAGE]
    return found if all(type(n) is int and n >= 0 for n in found) else None


def _tokens(counts):
    """Buckets that do not overlap, or None when nothing was used or the numbers contradict each other."""
    if counts is None:
        return None
    asked, cached, written, output, reasoning = counts
    if cached + written > asked or reasoning > output or not asked + output:
        return None
    # Codex never asks OpenAI to keep a prompt longer than usual.
    return Tokens(input=asked - cached - written, cache_read=cached, cache_write_5m=written, output=output, reasoning=reasoning)


def _imported_ns(imported_at):
    """The end of the second or millisecond in which Codex imported something. Its source has seconds, a real list had
    milliseconds."""
    unit = SECOND if imported_at < 100_000_000_000 else SECOND // 1000
    return (imported_at + 1) * unit - 1


def _texts(content, kinds):
    return [text for part in (content if isinstance(content, list) else [])
            if as_dict(part).get("type") in kinds and (text := as_text(part.get("text")))]


class _Parser:
    """Takes rows one at a time. snapshot() can be called at any point."""

    def __init__(self, thread, content, imported_ns=lambda thread: None):
        self.imported_ns = imported_ns
        # The rows since a turn began, as long as it can be one that was copied from another agent. None after that.
        self.held = None
        self.copied_turns = 0
        self.keep_messages = content in ("no_tool_content", "full")
        self.keep_tools = content == "full"
        self.thread = thread
        self.out = Transcript(thread)
        self.meta = None
        self.created_ns = 0
        self.number = 0
        self.now = 0
        self.client = self.provider = self.model = self.tier = self.cwd = None
        self.hinted = False
        # Turns that are not saved yet, the one that goes on, and the ids of all that were a request.
        self.turns, self.turn, self.requests = {}, None, set()
        # {id of a turn: the turn at the top that it is part of}
        self.roots = {}
        self.calls, self.tools = {}, []
        # What the model wrote since its last call was written down.
        self.texts = []
        self.request_ns = 0
        # {id of a call: the total of its thread then}
        self.seen = {}
        # The running total of older versions, or None once each call is written down.
        self.total = [0] * len(USAGE)

    def line(self, line):
        self.number += 1
        if not line.strip():
            return
        row = load(line)
        if not isinstance(row, dict):
            self.out.bad_lines += 1
        elif self.held is None:
            self.take(row)
        else:
            self.hold(row)

    def hold(self, row):
        """Wait for a sign that Codex ran this turn itself. If none comes, another agent did."""
        kind = as_dict(row.get("payload")).get("type") if row.get("type") == "event_msg" else None
        if kind == BEGAN:
            self.drop()
        self.held.append((self.number, row))
        if row.get("type") in OWN and parse_time(self.held[0][1].get("timestamp")) > (self.imported_ns(self.thread) or 0):
            held, self.held = self.held, None
            for self.number, one in held:
                self.take(one)
        elif kind in (ENDED, ABORTED):
            self.drop()

    def drop(self):
        for _, row in self.held:
            about = as_dict(row.get("payload"))
            kind = about.get("type") if row.get("type") == "event_msg" else None
            if kind == BEGAN:
                self.copied_turns += 1
            elif kind == "token_count" and self.total is not None:
                # The total goes on from here, so it is where Codex's own turns start.
                self.total = _counts(as_dict(as_dict(about.get("info")).get("total_token_usage"))) or self.total
            elif kind == "thread_settings_applied":
                self.event(about)
        self.held = []

    def take(self, row):
        payload = as_dict(row.get("payload"))
        self.now = parse_time(row.get("timestamp")) or self.now
        kind = row.get("type")
        if kind == "session_meta":
            self.about(payload)
        elif kind == "turn_context":
            self.settings(payload)
        elif kind == "token_usage_record":
            self.usage(payload)
        elif kind == "response_item":
            self.item(payload)
        elif kind == "event_msg":
            self.event(payload)

    def about(self, meta):
        if self.meta is not None:
            # A fork can begin with a copy of the other thread, which has one too. Codex also writes it again when it
            # goes on with a thread.
            return
        self.meta = meta
        self.created_ns = parse_time(meta.get("timestamp"))
        self.thread = as_text(meta.get("id")) or self.thread
        self.client = client_of(meta)
        self.hinted = meta.get("originator") == T3_CODE
        self.provider = as_text(meta.get("model_provider"))
        self.cwd = meta.get("cwd")
        self.out.session_id, self.out.subagent = session_of(meta, self.thread), helper_of(meta)
        self.out.fork = bool(as_text(meta.get("forked_from_id")))
        if meta.get("history_mode") == "paginated":
            # Such a file can begin with the total of another one. It also has every call.
            self.total = None
        if meta.get("history_mode") == "legacy" or self.imported_ns(self.thread) is not None:
            # The app lists its copies only after it has written them, and the list can be damaged or gone.
            self.held = []

    def settings(self, about):
        self.cwd = about.get("cwd", self.cwd)
        self.model = as_text(about.get("model")) or self.model
        if self.turn and about.get("turn_id") in (None, self.turn.id):
            self.turn.project = clean_project(self.cwd)

    # Turns.

    def event(self, about):
        kind = about.get("type")
        if kind == BEGAN:
            self.begin(about)
        elif kind in (ENDED, ABORTED):
            self.end(about, kind)
        elif kind == "token_count":
            self.count(as_dict(about.get("info")))
        elif kind == "thread_settings_applied":
            settings = as_dict(about.get("thread_settings"))
            self.tier = settings.get("service_tier")
            self.provider = as_text(settings.get("model_provider_id")) or self.provider
            self.settings(settings)
        elif kind == "user_message":
            self.asked(kind, [as_text(about.get("message"))])
        elif kind == "entered_review_mode":
            self.asked(kind, [])
        elif kind == "raw_response_completed":
            self.reviewed(about)
        elif kind == "mcp_tool_call_end":
            self.failed(about.get("call_id"), "Err" in as_dict(about.get("result")))
        elif kind == "patch_apply_end":
            self.failed(about.get("call_id"), about.get("success") is False)
        elif kind == "item_completed":
            item = as_dict(about.get("item"))
            if item.get("type") == "UserMessage":
                self.asked("item", _texts(item.get("content"), ("text",)))
            elif item.get("type") == "EnteredReviewMode":
                self.asked("entered_review_mode", [])
            else:
                self.failed(item.get("id"), item.get("status") in ("failed", "declined"))

    def begin(self, about):
        attribution = as_dict(about.get("turn_attribution"))
        turn_id = as_text(about.get("turn_id")) or f"{self.thread}/{self.number}"
        began = as_count(about.get("started_at")) * SECOND
        # A copy has the time at which it was made, and only this says when the turn really was.
        copied = bool(began and self.created_ns and began < self.created_ns // SECOND * SECOND)
        if self.turn and self.turn.id != turn_id:
            self.close(self.turn, "interrupted")
        start_ns = began if copied else self.now
        trigger = as_text(attribution.get("turn_trigger"))
        origin = ORIGINS.get(trigger, "unknown")
        if trigger is None and (attribution.get("initiating_agent_path") or attribution.get("parent_turn_id")):
            origin = "agent"
        old = self.turns.get(turn_id)
        if old:
            # The same turn goes on after Codex was started again.
            old.outcome, old.closed, self.turn = None, False, old
        else:
            self.turn = self.turns[turn_id] = _Turn(turn_id, origin, start_ns, start_ns, clean_project(self.cwd), copied)
        self.roots[turn_id] = as_text(about.get("root_turn_id")) or as_text(attribution.get("root_turn_id"))
        self.request_ns = start_ns
        if attribution:
            # Only requests have it. The others summarise the conversation, or run a command of the user.
            self.requests.add(turn_id)

    def end(self, about, kind):
        turn = self.turns.get(as_text(about.get("turn_id"))) or self.turn
        if turn is None:
            return
        if turn.copied:
            turn.end_ns = max(turn.start_ns, as_count(about.get("completed_at")) * SECOND)
        else:
            turn.end_ns = max(turn.end_ns, self.now)
        failed = isinstance(about.get("error"), dict)
        self.close(turn, "error" if failed else "completed" if kind == ENDED else "interrupted")

    def close(self, turn, outcome):
        # A fork writes that it cut the turn off, which may go on in the other thread. Only that one knows.
        turn.outcome = None if turn.copied and outcome == "interrupted" else turn.outcome or outcome
        turn.closed = True
        if turn is self.turn:
            self.turn = None
            self.texts = []
        for tool in self.tools:
            if tool.turn is turn:
                # The model was cut off, so Codex does not know what the call used.
                tool.settled = True

    def asked(self, where, texts):
        turn = self.turn
        if turn is None:
            return
        self.requests.add(turn.id)
        if texts and turn.prompts_from in (None, where):
            turn.prompts_from = where
            if self.keep_messages:
                turn.prompts += filter(None, map(clip, texts))

    def time(self):
        """When something happened. Codex gives what it copies a new time."""
        return self.turn.start_ns if self.turn and self.turn.copied else self.now

    # What the model wrote, and the tools it asked for.

    def item(self, item):
        kind = as_text(item.get("type"))
        if self.turn and not self.turn.copied:
            self.turn.end_ns = max(self.turn.end_ns, self.now)
        if kind == "message" and item.get("role") == "assistant":
            if self.keep_messages:
                self.texts += filter(None, map(clip, _texts(item.get("content"), ("output_text",))))
        elif kind in CALLS:
            self.tool(kind, item)
        elif kind in OUTPUTS and (tool := self.find(item.get("call_id"))):
            tool.end_ns = max(tool.start_ns, self.time())
            if self.keep_tools:
                tool.output = self.result(item)
            if tool.settled:
                self.request_ns = max(self.request_ns, tool.end_ns)

    def result(self, item):
        output = item.get("output", item.get("tools"))
        # Images are left out.
        texts = _texts(output, ("input_text", "output_text", "text"))
        return clip("\n".join(texts)) if texts else as_json_text(output)

    def tool(self, kind, item):
        now = self.time()
        call_id = as_text(item.get("call_id")) or as_text(item.get("id")) or f"#{self.number}"
        used = self.turn.used if self.turn else {}
        # Some models number their calls from the start in every reply.
        used[call_id] = number = used.get(call_id, 0) + 1
        name, namespace = CALLS[kind] or as_text(item.get("name")) or "unknown", as_text(item.get("namespace")) or ""
        if namespace.startswith("mcp__"):
            name = f"{namespace.rstrip('_')}__{name}"
        asked = next((item[key] for key in ("arguments", "input", "action", "revised_prompt") if item.get(key) is not None), None)
        self.tools.append(_Tool(
            f"{self.turn.id if self.turn else self.thread}/{call_id}{f'#{number}' if number > 1 else ''}", call_id, self.turn, name, now,
            as_json_text(asked) if self.keep_tools else None, end_ns=now if kind in HOSTED else None,
            error=item.get("status") == "failed"))

    def find(self, call_id):
        """The newest tool call with this id that has no result yet."""
        return next((t for t in reversed(self.tools) if t.end_ns is None and t.call_id == call_id), None)

    def failed(self, call_id, failed):
        if failed and (tool := self.find(call_id)):
            tool.error = True

    def request(self, turn_id):
        """The turn that a part of this thread belongs to, or None when nobody asked for it."""
        if self.out.subagent:
            return self.roots.get(turn_id)
        return turn_id if turn_id in self.requests else None

    # Tokens.

    def call(self, call_id, turn_id, counts, model, start_ns, end_ns, **more):
        tokens, fast = _tokens(counts), self.tier == FAST
        turn, helper = self.turns.get(turn_id), self.out.subagent
        known = fast or self.tier in STANDARD
        found = {
            "agent": AGENT, "session_id": self.out.session_id, "turn_id": self.request(turn_id), "id": call_id, "model": model,
            "start_ns": min(start_ns, end_ns), "end_ns": end_ns, "complete": True, "error": False, "stop_reason": None,
            "tokens": tokens, "client": self.client, "provider": self.provider,
            "cost_nano_usd": cost_nano_usd(model, tokens, provider=self.provider, fast=fast, at_ns=end_ns) if tokens and known else None,
            "project": turn.project if turn else clean_project(self.cwd),
            "subagent_id": helper.id if helper else None, "subagent_name": helper.name if helper else None,
        }
        self.calls[call_id] = ModelCall(**{**found, **more})

    def own_call(self, call_id, turn_id, counts, model):
        """A call of this thread, which wrote and asked for everything since the one before."""
        now = self.time()
        self.call(call_id, turn_id, counts, model, self.request_ns or now, now, output=clip("\n\n".join(self.texts)) or None)
        self.texts, self.request_ns = [], now
        for tool in self.tools:
            if not tool.settled:
                tool.settled, tool.model_call_id = True, call_id

    def usage(self, about):
        """One call to a model. Codex writes this down since about version 0.154."""
        self.total = None
        turn_id = as_text(about.get("turn_id"))
        total = sum(_counts(as_dict(about.get("thread_token_usage"))) or ())
        response, counts = as_text(about.get("response_id")), _counts(as_dict(about.get("usage")))
        if response is None and counts is None:
            return
        helper = self.out.subagent
        if helper and helper.name == REVIEWER:
            # The thread that asked for the review has it too.
            call_id = f"{REVIEWER}:{response}"
        else:
            # A copy keeps the id of its thread.
            call_id = f"{as_text(about.get('thread_id')) or self.thread}:{response}"
        if response is None or self.seen.get(call_id, total) != total:
            # Not every provider gives each answer an id of its own.
            call_id += f"#{total}"
        if call_id in self.seen:
            return
        self.seen[call_id] = total
        self.roots[turn_id] = as_text(about.get("root_turn_id")) or self.roots.get(turn_id)
        self.own_call(call_id, turn_id, counts, as_text(about.get("model")) or self.model)

    def count(self, info):
        """The running total, from which older versions give away each call. The same total can come twice."""
        total = _counts(as_dict(info.get("total_token_usage")))
        if self.total is None or total is None:
            return
        before, self.total = self.total, total
        if self.turn and self.turn.copied and self.out.subagent:
            # Of the thread that launched it.
            return
        used = [now - then for now, then in zip(total, before)]
        if min(used) < 0:
            # It began again. Only a first call is as large as the total.
            used = total if total == _counts(as_dict(info.get("last_token_usage"))) else [0]
        if not any(used):
            return
        # A fork goes on with the total of the other thread, so a copy gets the same id.
        where = self.turn.id if self.turn else as_text(as_dict(self.meta).get("forked_from_id")) or self.thread
        self.own_call(f"{where}/{sum(total)}", self.turn.id if self.turn else None, used, self.model)

    def reviewed(self, about):
        """What an automatic review of a command used, which is written down in the thread that asked for it."""
        review, response = about.get("guardian"), as_text(about.get("response_id"))
        if not isinstance(review, dict) or response is None:
            return
        call_id = f"{REVIEWER}:{response}"
        if call_id in self.seen:
            return
        self.seen[call_id] = 0
        now = self.time()
        self.call(call_id, as_text(review.get("parent_turn_id")), _counts(as_dict(about.get("token_usage"))),
                  as_text(review.get("model")), now, now, subagent_name=REVIEWER)
        if self.tier == FAST:
            # Whether the reviewer is Fast too is not written down.
            self.calls[call_id] = replace(self.calls[call_id], cost_nano_usd=None)

    def snapshot(self, title=None):
        out = replace(self.out, turns=[], model_calls=list(self.calls.values()), tool_calls=[], hints={})
        helper = out.subagent
        for turn in self.turns.values():
            if helper is None and turn.id in self.requests:
                out.turns.append(Turn(
                    agent=AGENT, session_id=out.session_id, id=turn.id, origin=turn.origin, start_ns=turn.start_ns,
                    end_ns=max(turn.start_ns, turn.end_ns), outcome=turn.outcome, client=self.client, project=turn.project,
                    title=title if self.keep_messages else None, prompt=clip("\n\n".join(turn.prompts)) or None))
        for tool in self.tools:
            out.tool_calls.append(ToolCall(
                agent=AGENT, session_id=out.session_id, turn_id=self.request(tool.turn and tool.turn.id), id=tool.id, model_call_id=tool.model_call_id,
                name=tool.name, start_ns=tool.start_ns,
                # Once it has an end it is saved, and then the model call cannot be added.
                end_ns=tool.end_ns if tool.settled else None, error=tool.error, input=tool.input, output=tool.output))
        if self.hinted:
            out.hints = {(event.type, event.id): "t3code" for event in (*out.turns, *out.model_calls)}
        return out

    def forget(self, saved):
        """Drop what is saved and cannot change. A late result of a saved turn still finds its tool."""
        self.calls = {i: call for i, call in self.calls.items() if ("model_call", i) not in saved}
        self.tools = [tool for tool in self.tools if ("tool_call", tool.id) not in saved]
        self.turns = {i: turn for i, turn in self.turns.items()
                      if not turn.closed or (self.out.subagent is None and i in self.requests and ("turn", i) not in saved)}


def remove_copies(transcripts):
    """[(transcript as read, the same without what an earlier one has)].

    A fork can begin with a copy of the other thread, and a review is written down in two files. Both keep their ids.
    """
    seen, found = set(), []
    for transcript in sorted(transcripts, key=originals_first):
        lists = {name: [event for event in getattr(transcript, name) if (event.type, event.id) not in seen]
                 for name in ("turns", "model_calls", "tool_calls")}
        seen |= {(event.type, event.id) for events in lists.values() for event in events}
        found.append((transcript, replace(transcript, **lists)))
    return found


class Follower:
    """Reads a rollout as it grows, keeping only the content allowed by `content`."""

    keep = False

    def __init__(self, path, content=DEFAULT_CONTENT, title=lambda thread: None, imported_ns=lambda thread: None):
        self.path, self.content, self.title, self.imported_ns = Path(path), content, title, imported_ns
        self.tail = Tail(path)
        self._restart()

    def _restart(self):
        self.parser = _Parser(thread_of(self.path) or self.path.stem, self.content, self.imported_ns)

    def update(self):
        self.tail.read(self._restart, lambda line: self.parser.line(line))
        return self.parser.snapshot(self.title(self.parser.thread) if self.parser.keep_messages else None)

    def forget(self, events):
        self.parser.forget({(event.type, event.id) for event in events})


def first_row(path):
    """What a rollout says about its thread, or {} when it is empty or not one."""
    with open(path, "rb") as handle:
        row = as_dict(load(handle.readline()))
    return as_dict(row.get("payload")) if row.get("type") == "session_meta" else {}


def only_copied(path, about):
    """Whether another agent did all that is in this rollout, which begins with `about`."""
    if about.get("history_mode") != "legacy":
        return False
    with open(path, "rb") as handle:
        return not any(f'"{kind}"'.encode() in line and as_dict(load(line)).get("type") == kind for line in handle for kind in OWN)


BLOCK, FAR_ENOUGH = 64 * 1024, 32 * 1024 * 1024


def _lines_from_end(path):
    """The complete lines of a file, last one first."""
    with open(path, "rb") as handle:
        position, parts, whole = handle.seek(0, os.SEEK_END), [], False
        stop = max(0, position - FAR_ENOUGH)
        while position > stop:
            size = min(BLOCK, position - stop)
            position -= size
            handle.seek(position)
            pieces = handle.read(size).split(b"\n")
            # The last piece goes on in the block after it.
            parts.append(pieces.pop())
            while pieces:
                if whole:
                    yield b"".join(reversed(parts))
                # What follows the last line break is still being written.
                whole, parts = True, [pieces.pop()]
        if whole and position == 0:
            yield b"".join(reversed(parts))


def last_turn(path):
    """(the newest row that begins or ends a turn, the newest folder), each None when there is none."""
    folder = None
    for line in _lines_from_end(path):
        # A quote inside a text is escaped, so these are never the words of someone.
        if folder is None and b'"turn_context"' in line:
            row = as_dict(load(line))
            folder = as_text(as_dict(row.get("payload")).get("cwd")) if row.get("type") == "turn_context" else None
        elif any(f'"{kind}"'.encode() in line for kind in (BEGAN, ENDED, ABORTED)):
            row = as_dict(load(line))
            if row.get("type") == "event_msg" and as_dict(row.get("payload")).get("type") in (BEGAN, ENDED, ABORTED):
                return row, folder
    return None, folder


class Codex(Source):
    agent = AGENT
    id = "codex"
    name = "codex"
    environment = ("CODEX_HOME",)
    inner = (SESSIONS, ARCHIVED, LOCKS)
    # Only when live() gives one.
    own_process = True

    @classmethod
    def default_directory(cls, environ=os.environ):
        return Path(environ.get("CODEX_HOME") or home_dir(environ) / ".codex")

    def __init__(self, directory=None):
        super().__init__(directory)
        self._titles = None, {}
        self._imports = None, {}

    def watches(self, parts):
        return parts[0] in (SESSIONS, ARCHIVED)

    def source_of(self, path):
        parts = path.relative_to(self.root).parts if path.is_relative_to(self.root) else ()
        return path if len(parts) > 1 and parts[0] in (SESSIONS, ARCHIVED) and thread_of(path) else None

    def _files(self, end, folders=(SESSIONS, ARCHIVED)):
        return [path for folder in folders for path in (self.root / folder).glob(f"**/rollout-*{end}")]

    def find(self):
        return sorted(path for path in self._files(".jsonl") if thread_of(path))

    def not_read(self):
        """Why some sessions are missing, for `stintd doctor`, or None."""
        packed = len(self._files(".jsonl.zst"))
        return f"{packed} compressed session{'s' if packed > 1 else ''} cannot be read" if packed else None

    def follow(self, path, content=DEFAULT_CONTENT):
        return Follower(path, content, self.title, self.imported_ns)

    def imported_ns(self, thread):
        """When Codex last copied something into this thread from another agent, or None if it does not say so."""
        path = self.root / IMPORTS
        try:
            stat = path.stat()
            changed = stat.st_ino, stat.st_size, stat.st_mtime_ns
            if self._imports[0] != changed and isinstance(about := load(path.read_bytes()), dict):
                records = about.get("records")
                # Codex does not replace the list in one step, so what it said before is not forgotten.
                found = dict(self._imports[1])
                for record in map(as_dict, records if isinstance(records, list) else []):
                    if imported := as_text(record.get("imported_thread_id")):
                        found[imported] = _imported_ns(as_count(record.get("imported_at")))
                self._imports = changed, found
        except OSError:
            pass
        return self._imports[1].get(thread)

    def copies(self):
        """{path: (turns copied from another agent, whether Codex ran one too)}, for `stintd doctor`."""
        found = {}
        for path in self.find():
            try:
                about = first_row(path)
                if about.get("history_mode") == "legacy" or self.imported_ns(thread_of(path)) is not None:
                    follower = self.follow(path)
                    follower.update()
                    if turns := follower.parser.copied_turns:
                        found[path] = turns, follower.parser.held is None
            except FileNotFoundError:
                continue
        return found

    def title(self, thread):
        """The newest name of a thread."""
        path = self.root / TITLES
        try:
            stat = path.stat()
            changed = stat.st_ino, stat.st_size, stat.st_mtime_ns
            if self._titles[0] != changed:
                with path.open("rb") as handle:
                    rows = [as_dict(load(line)) for line in handle]
                self._titles = changed, {as_text(row.get("id")): clip(as_text(row.get("thread_name"))) for row in rows}
        except OSError:
            return None
        return self._titles[1].get(thread)

    originals = staticmethod(remove_copies)

    def open_rollouts(self, threads):
        """{thread: its newest file} of some threads. Going back to an earlier point can begin another file."""
        found = {}
        for path in self._files(".jsonl", (SESSIONS,)):
            if (thread := thread_of(path)) in threads:
                try:
                    found[thread] = max(found.get(thread, (0, path)), (path.stat().st_mtime_ns, path))
                except OSError:
                    continue
        return {thread: path for thread, (_, path) in found.items()}

    def live(self, proc=PROC):
        from stintd import live

        return live.codex(self.directory, proc)

    def live_folders(self):
        locks = self.root / LOCKS
        open_now = {lock.stem for lock in locks.glob("*.lock")}
        return [locks, *sorted({path.parent for path in self.open_rollouts(open_now).values()})] if open_now else [locks]
