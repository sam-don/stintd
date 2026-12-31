"""Turn Grok Build CLI 2 sessions into events.

Each session is a folder. usage.json has the tokens of every finished turn, and
session.sqlite has the turns and their tool calls as protobuf messages named by
their hash. Field numbers come from agentsview. See THIRD_PARTY.md.

Grok does not record single model calls, so one event covers all of a turn's calls
to a model.
"""

import json
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from stintd.events import DEFAULT_CONTENT, ModelCall, Tokens, ToolCall, Turn, clean_project
from stintd.pricing import cost_nano_usd
from stintd.processes import PROC
from stintd.source import Source, home_dir
from stintd.transcript import Transcript, as_count, as_dict, as_json_text, as_text, clip, parse_time, read_only
from stintd.wire import fields, message, whole

AGENT = "grok"
USAGE, DATABASE = "usage.json", "session.sqlite"
MILLISECOND = 1_000_000
# Grok puts one of these before the id of a turn that did not finish, and no tokens in it.
CUT_OFF = {"unfinished": "interrupted", "failed": "error"}


@dataclass
class _Turn:
    id: str
    start_ns: int
    end_ns: int
    prompt: str | None = None
    output: str | None = None
    # (id, start, end) of each tool call.
    tools: list = field(default_factory=list)
    # Whether a model answered, so that tokens were used.
    answered: bool = False


def _tokens(usage):
    cached, written = as_count(usage.get("cachedReadTokens")), as_count(usage.get("cacheCreationTokens"))
    output = as_count(usage.get("outputTokens"))
    return Tokens(
        # Grok counts cached tokens as input too.
        input=max(0, as_count(usage.get("inputTokens")) - cached - written),
        cache_read=cached,
        cache_write_5m=written,
        output=output,
        reasoning=min(as_count(usage.get("reasoningTokens")), output),
    )


class Follower:
    """Reads a session again after each change, but each stored message only once."""

    keep = False

    def __init__(self, path, content=DEFAULT_CONTENT):
        self.path = Path(path)
        self.content = content
        self.keep_messages = content in ("no_tool_content", "full")
        self.keep_tools = content == "full"
        self.title = None
        self.project = None
        self.turns = {}
        self.tools = {}
        self.messages = set()
        self.saved = set()

    def update(self):
        # Usage first, so every turn in it is already in the database.
        usage = self._usage()
        self.title = self._title() if self.keep_messages else None
        self.project = self._project()
        order = []
        try:
            if (self.path / DATABASE).exists():
                with read_only(self.path / DATABASE) as db:
                    order = self._database(db)
        except sqlite3.Error as error:
            raise ValueError(f"cannot read {self.path / DATABASE}: {error}") from None
        return self._snapshot(usage, order)

    def _title(self):
        try:
            meta = as_dict(json.loads((self.path / "meta.json").read_bytes()))
        except (OSError, ValueError, RecursionError):
            return None
        return as_text(meta.get("title")) or as_text(meta.get("name"))

    def _project(self):
        try:
            meta = as_dict(json.loads((self.path / "meta.json").read_bytes()))
        except (OSError, ValueError, RecursionError):
            return None
        paths = meta.get("workspacePaths")
        return clean_project(as_text(paths[0]) if isinstance(paths, list) and paths else None)

    def _usage(self):
        try:
            # Grok replaces this file whole, so it is never half written.
            data = as_dict(json.loads((self.path / USAGE).read_bytes()))
        except FileNotFoundError:
            return {}
        except (ValueError, RecursionError):
            raise ValueError(f"cannot read {self.path / USAGE}: not valid JSON") from None
        turns = data.get("turns")
        return {t["turnId"]: t for t in turns if as_text(as_dict(t).get("turnId"))} if isinstance(turns, list) else {}

    def _database(self, db):
        """Read new turns and tool names. Return the turn ids in order."""

        def blob(name):
            key = f"agentKv:blob:{name.hex()}"
            row = db.execute("SELECT value FROM cursorDiskKV WHERE key = ?", (key,)).fetchone()
            value = row[0] if row else b""
            return value.encode() if isinstance(value, str) else value or b""

        row = db.execute("SELECT value FROM ItemTable WHERE key = 'agentHost:sessionManifest'").fetchone()
        try:
            root = as_text(as_dict(json.loads(row[0])).get("latestRootBlobIdHex")) if row else None
            root = fields(blob(bytes.fromhex(root))) if root else {}
        except (ValueError, TypeError):
            raise ValueError(f"cannot read {self.path / DATABASE}: unknown format") from None
        order, found = [], {}
        for name in root.get(8, []):
            known = self.turns.get(name)
            turn = known or self._turn(blob, name)
            if turn:
                order.append(turn.id)
                found[name] = turn
        self.turns = found
        names = list(root.get(1, []))
        for archive in root.get(13, []):
            # Messages that a summary has replaced.
            names += fields(blob(archive)).get(1, [])
        for name in names:
            if name not in self.messages:
                self.messages.add(name)
                self._message(blob(name))
        return order

    def _turn(self, blob, name):
        turn = fields(message(fields(blob(name)), 1))
        turn_id = message(turn, 3).decode(errors="replace")
        if not turn_id:
            return None
        asked = fields(blob(message(turn, 1)))
        start = whole(asked, 25) * MILLISECOND
        prompt = clip(message(asked, 1).decode(errors="replace")) if self.keep_messages else None
        result = _Turn(turn_id, start, start, prompt=prompt)
        if turn_id in self.saved:
            result.prompt = None
            return result
        outputs = []
        for step in turn.get(2, []):
            step = fields(blob(step))
            tool = fields(message(step, 2))
            result.answered = True
            began, ended = whole(tool, 59) * MILLISECOND, whole(tool, 60) * MILLISECOND
            if 2 in step and began:
                tool_id = message(tool, 57).decode(errors="replace")
                result.tools.append((tool_id, began, max(began, ended) if ended else None))
            text_step = fields(message(step, 1))
            if self.keep_messages:
                chunk = clip(message(text_step, 1).decode(errors="replace"))
                if chunk:
                    outputs.append(chunk)
            wrote, thought = whole(text_step, 2), whole(fields(message(step, 3)), 3)
            result.end_ns = max(result.end_ns, began, ended, wrote * MILLISECOND, thought * MILLISECOND)
        if outputs:
            result.output = "\n\n".join(outputs)
        return result

    def _message(self, data):
        """Keep each tool's name, error state, and optionally its arguments and result."""
        try:
            row = as_dict(json.loads(data))
        except (ValueError, RecursionError):
            return
        cursor = as_dict(as_dict(row.get("providerOptions")).get("cursor"))
        failed = as_dict(cursor.get("highLevelToolCallResult")).get("isError") is True
        parts = row.get("content")
        for part in parts if isinstance(parts, list) else []:
            part = as_dict(part)
            tool_id = as_text(part.get("toolCallId"))
            kind = part.get("type")
            if tool_id and kind in ("tool-call", "tool-result"):
                name, error, tool_input, tool_output = self.tools.get(tool_id, (None, False, None, None))
                if self.keep_tools:
                    if kind == "tool-call":
                        raw = part.get("args") if "args" in part else part.get("input")
                        tool_input = tool_input or as_json_text(raw)
                    else:
                        raw = part.get("result") if "result" in part else part.get("output")
                        tool_output = tool_output or as_json_text(raw)
                self.tools[tool_id] = name or as_text(part.get("toolName")), error or failed, tool_input, tool_output

    def _snapshot(self, usage, order):
        out = Transcript(self.path.name)
        common = {"agent": AGENT, "session_id": out.session_id}
        turns = {t.id: t for t in self.turns.values()}
        outcomes, usage_by_turn = {}, {}
        for name, spent in usage.items():
            kind, _, rest = name.partition(":")
            prefixed = bool(rest) and kind in (*CUT_OFF, "usage")
            turn_id = rest if prefixed else name
            ended = parse_time(spent.get("endedAt"))
            models = {m: as_dict(u) for m, u in as_dict(spent.get("modelUsage")).items()}
            if turn_id not in turns:
                if not any(_tokens(u).total for u in models.values()):
                    # Making a summary writes a turn like this, with no tokens.
                    continue
                # The turn was undone, but its tokens were used.
                turns[turn_id] = _Turn(turn_id, ended, ended)
            turn = turns[turn_id]
            turn.end_ns = max(turn.end_ns, ended)
            if not prefixed:
                outcomes[turn_id] = "completed"
            elif kind in CUT_OFF and outcomes.get(turn_id) != "completed":
                outcomes[turn_id] = CUT_OFF[kind]
            if models:
                # Tokens that Grok adds later are under "usage:" and the id.
                usage_by_turn.setdefault(turn_id, {}).update(models)
        for turn in turns.values():
            outcome = outcomes.get(turn.id)
            if outcome is None and (not order or turn.id != order[-1]):
                # Another turn began and Grok never recorded an end for this one.
                outcome = "interrupted"
            origin = "human" if turn.id in order else "unknown"
            out.turns.append(Turn(**common, id=turn.id, origin=origin, start_ns=turn.start_ns,
                                  end_ns=turn.end_ns, outcome=outcome, client="cli",
                                  project=self.project, title=self.title, prompt=turn.prompt))
            items = list(usage_by_turn.get(turn.id, {}).items())
            for index, (model, used) in enumerate(items):
                tokens, calls = _tokens(used), max(1, as_count(used.get("modelCalls")))
                out.model_calls.append(ModelCall(
                    **common, turn_id=turn.id, id=f"{turn.id}/{model}", model=model,
                    start_ns=min(turn.start_ns or turn.end_ns, turn.end_ns), end_ns=turn.end_ns, complete=True,
                    error=outcome == "error", stop_reason=None, tokens=tokens, calls=calls,
                    cost_nano_usd=cost_nano_usd(model, tokens, calls=calls, at_ns=turn.end_ns), client="cli",
                    project=self.project, output=turn.output if index == len(items) - 1 else None,
                ))
            if not items and outcome in CUT_OFF.values() and turn.answered:
                # Tokens were used, but Grok did not write down how many.
                out.model_calls.append(ModelCall(
                    **common, turn_id=turn.id, id=f"{turn.id}/unknown", model=None, start_ns=turn.start_ns,
                    end_ns=turn.end_ns, complete=True, error=outcome == "error", stop_reason=None, tokens=None,
                    client="cli", project=self.project, output=turn.output,
                ))
            for tool_id, start, end in turn.tools:
                name, error, tool_input, tool_output = self.tools.get(tool_id, (None, False, None, None))
                out.tool_calls.append(ToolCall(
                    **common, turn_id=turn.id, id=tool_id, model_call_id=None, name=name or "unknown",
                    start_ns=start, end_ns=turn.end_ns if end is None and outcome is not None else end,
                    error=error, input=tool_input, output=tool_output,
                ))
        return out

    def forget(self, events):
        """Drop the tools and content of saved turns."""
        done = {e.id for e in events if e.type == "turn"}
        saved = {e.id for e in events if e.type == "tool_call"}
        for turn in self.turns.values():
            if turn.id in done and all(tool_id in saved for tool_id, _, _ in turn.tools):
                self.saved.add(turn.id)
                for tool_id, _, _ in turn.tools:
                    self.tools.pop(tool_id, None)
                turn.prompt = turn.output = None
                turn.tools = []


class Grok(Source):
    agent = AGENT
    id = "grok"
    name = "grok"

    environment = ("GROK_HOME",)
    inner = ("agent-host",)
    own_process = True

    @classmethod
    def default_directory(cls, environ=os.environ):
        return Path(environ.get("GROK_HOME") or home_dir(environ) / ".grok")

    def __init__(self, home=None):
        super().__init__(home)
        self.root = self.directory / "agent-host" / "sessions"

    def watches(self, parts):
        return len(parts) < 2

    def source_of(self, path):
        # Written when a turn ends. The database changes far more often.
        return path.parent if path.name == USAGE and path.parent.parent == self.root else None

    def find(self):
        return sorted({p.parent for name in (USAGE, DATABASE) for p in self.root.glob(f"*/{name}")})

    def stat(self, path):
        size = newest = 0
        os.stat(path)
        for name in (USAGE, DATABASE, f"{DATABASE}-wal"):
            try:
                stat = os.stat(path / name)
            except FileNotFoundError:
                continue
            size, newest = size + stat.st_size, max(newest, stat.st_mtime_ns)
        return size, newest

    def follow(self, path, content=DEFAULT_CONTENT):
        return Follower(path, content=content)

    def live(self, proc=PROC):
        from stintd import live

        return live.grok(self.directory, proc)

    def live_folders(self):
        writers = self.directory / "session-writers"
        try:
            # Grok keeps each session in a folder of its own.
            return [self.root, writers, *(self.root / lock.stem for lock in writers.glob("*.lock"))]
        except OSError:
            return [self.root, writers]
