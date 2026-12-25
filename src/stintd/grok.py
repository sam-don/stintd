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

from stintd.events import ModelCall, Tokens, ToolCall, Turn
from stintd.pricing import cost_nano_usd
from stintd.transcript import Transcript, as_count, as_dict, as_text, parse_time, read_only
from stintd.wire import fields, message, whole

AGENT = "grok"
USAGE, DATABASE = "usage.json", "session.sqlite"
MILLISECOND = 1_000_000


@dataclass
class _Turn:
    id: str
    start_ns: int
    end_ns: int
    # (id, start, end) of each tool call.
    tools: list = field(default_factory=list)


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

    def __init__(self, path):
        self.path = Path(path)
        self.turns = {}
        self.tools = {}
        self.messages = set()
        self.saved = set()

    def update(self):
        # Usage first, so every turn in it is already in the database.
        usage = self._usage()
        order = []
        try:
            if (self.path / DATABASE).exists():
                with read_only(self.path / DATABASE) as db:
                    order = self._database(db)
        except sqlite3.Error as error:
            raise ValueError(f"cannot read {self.path / DATABASE}: {error}") from None
        return self._snapshot(usage, order)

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
        start = whole(fields(blob(message(turn, 1))), 25) * MILLISECOND
        result = _Turn(turn_id, start, start)
        if turn_id in self.saved:
            return result
        for step in turn.get(2, []):
            step = fields(blob(step))
            tool = fields(message(step, 2))
            began, ended = whole(tool, 59) * MILLISECOND, whole(tool, 60) * MILLISECOND
            if 2 in step and began:
                tool_id = message(tool, 57).decode(errors="replace")
                result.tools.append((tool_id, began, max(began, ended) if ended else None))
            wrote, thought = whole(fields(message(step, 1)), 2), whole(fields(message(step, 3)), 3)
            result.end_ns = max(result.end_ns, began, ended, wrote * MILLISECOND, thought * MILLISECOND)
        return result

    def _message(self, data):
        """Keep only each tool's name and whether it failed."""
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
            if tool_id and part.get("type") in ("tool-call", "tool-result"):
                name, error = self.tools.get(tool_id, (None, False))
                self.tools[tool_id] = name or as_text(part.get("toolName")), error or failed

    def _snapshot(self, usage, order):
        out = Transcript(self.path.name)
        common = {"agent": AGENT, "session_id": out.session_id}
        turns = {t.id: t for t in self.turns.values()}
        for turn_id, spent in usage.items():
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
            for model, used in models.items():
                tokens, calls = _tokens(used), max(1, as_count(used.get("modelCalls")))
                out.model_calls.append(ModelCall(
                    **common, turn_id=turn_id, id=f"{turn_id}/{model}", model=model,
                    start_ns=min(turn.start_ns or ended, turn.end_ns), end_ns=turn.end_ns, complete=True, error=False,
                    stop_reason=None, tokens=tokens, calls=calls,
                    cost_nano_usd=cost_nano_usd(model, tokens, calls=calls, at_ns=turn.end_ns), client="cli",
                ))
        for turn in turns.values():
            outcome = "completed" if turn.id in usage else None
            if outcome is None and turn.id != order[-1]:
                # Another turn began and Grok never recorded an end for this one.
                outcome = "interrupted"
            origin = "human" if turn.id in order else "unknown"
            out.turns.append(Turn(**common, id=turn.id, origin=origin, start_ns=turn.start_ns,
                                  end_ns=turn.end_ns, outcome=outcome, client="cli"))
            for tool_id, start, end in turn.tools:
                name, error = self.tools.get(tool_id, (None, False))
                out.tool_calls.append(ToolCall(
                    **common, turn_id=turn.id, id=tool_id, model_call_id=None, name=name or "unknown",
                    start_ns=start, end_ns=end, error=error,
                ))
        return out

    def forget(self, events):
        """Drop the tools of saved turns."""
        done = {e.id for e in events if e.type == "turn"}
        saved = {e.id for e in events if e.type == "tool_call"}
        for turn in self.turns.values():
            if turn.id in done and all(tool_id in saved for tool_id, _, _ in turn.tools):
                self.saved.add(turn.id)
                for tool_id, _, _ in turn.tools:
                    self.tools.pop(tool_id, None)
                turn.tools = []


class Grok:
    agent = AGENT
    name = "grok"

    def __init__(self, home=None):
        self.root = Path(home or os.environ.get("GROK_HOME") or Path.home() / ".grok") / "agent-host" / "sessions"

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

    follow = staticmethod(Follower)

    def read(self, path):
        return Follower(path).update()

    def originals(self, transcripts):
        return [(t, t) for t in transcripts]
