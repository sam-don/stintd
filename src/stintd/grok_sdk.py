"""Turn sessions of Grok Build's SDK, whose package is still called `@cursor/sdk`, into events.

T3 Code and other programs run local agents with it. In a folder that is still called `.cursor`,
it keeps two kinds of SQLite database for each workspace. `index.db` lists the agents and every run
with its model, status and tokens. `agents/<hash of the agent>/store.db` has the messages and tool
calls, named by their hash, partly as protobuf. Field numbers come from the definitions in version
1.7.0 of the SDK. The format is undocumented.

A run is one request and everything done for it, so it is a turn. The SDK records the tokens of a
run and not of its single model calls, so one event covers them all.
"""

import hashlib
import json
import os
import sqlite3
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path

from stintd.events import DEFAULT_CONTENT, ModelCall, Tokens, ToolCall, Turn, clean_project
from stintd.pricing import cost_nano_usd
from stintd.processes import PROC
from stintd.source import Source, home_dir
from stintd.transcript import Transcript, as_count, as_dict, as_json_text, as_text, clip, parse_time, read_only
from stintd.wire import fields, message, whole

AGENT, CLIENT = "grok", "sdk"
STORE, NAME, DATABASE = "sdk-agent-store", "index.db", "store.db"
MILLISECOND = 1_000_000
OUTCOMES = {"FINISHED": "completed", "ERROR": "error", "CANCELLED": "interrupted", "EXPIRED": "interrupted"}
# The SDK closes a run whose process is gone when the agent is next used, which can be days later.
ORPHAN = "orphaned_process"
# T3 Code names an agent after an id of its own, which is not a title.
NOT_A_TITLE = "T3 Code mcp:"


@dataclass
class _Details:
    """What the messages of a run say about it."""

    origin: str = "unknown"
    last_ns: int = 0
    # Whether a model answered, so that tokens were used.
    answered: bool = False
    replies: int = 0
    prompts: list = field(default_factory=list)
    outputs: list = field(default_factory=list)
    # (key, start, end) of each tool call. Its key is (id, how many before it in this run have that id).
    tools: list = field(default_factory=list)
    # {key: (name, error, input, output)}
    about: dict = field(default_factory=dict)
    # How many tool calls have each id.
    seen: Counter = field(default_factory=Counter)


def load(data):
    try:
        return as_dict(json.loads(data))
    except (ValueError, TypeError, RecursionError):
        return {}


def database(index, agent_id):
    """The path of the messages of an agent."""
    return index.parent / "agents" / f"agent-{hashlib.sha256(agent_id.encode(errors='replace')).hexdigest()}" / DATABASE


def _unused(name, used):
    """A name that is not in `used` yet: the name itself, or with a number behind it."""
    number, found = used.get(name, 1), name
    while found in used:
        number += 1
        found = f"{name}#{number}"
    used[name] = number
    used.setdefault(found, 1)
    return found


def _tokens(usage):
    """The tokens of a run, or None when the SDK did not record them."""
    if type(usage.get("inputTokens")) is not int or type(usage.get("outputTokens")) is not int:
        return None
    cached, written = as_count(usage.get("cacheReadTokens")), as_count(usage.get("cacheWriteTokens"))
    output, reasoning = as_count(usage["outputTokens"]), usage.get("reasoningTokens")
    tokens = Tokens(
        # The total that the SDK adds up is input and output, so cached tokens are input too.
        input=max(0, as_count(usage["inputTokens"]) - cached - written),
        cache_read=cached,
        # The SDK does not say how long they last.
        cache_write_5m=written,
        output=output,
        reasoning=min(as_count(reasoning), output) if type(reasoning) is int else None,
    )
    return tokens if tokens.total else None


def _is_fast(params):
    try:
        params = json.loads(params)
    except (ValueError, TypeError, RecursionError):
        return False
    return isinstance(params, list) and any(
        as_dict(p).get("id") == "fast" and as_dict(p).get("value") in ("true", True) for p in params)


class Follower:
    """Reads the runs that are not saved yet, keeping only the content allowed by `content`."""

    keep = False

    def __init__(self, path, content=DEFAULT_CONTENT):
        self.path = Path(path)
        self.keep_messages = content in ("no_tool_content", "full")
        self.keep_tools = content == "full"
        # What must be saved of each run that ended, and the runs of which it is.
        self.needed = {}
        self.saved = set()

    def update(self):
        out = Transcript(NAME)
        self.needed = {}
        try:
            with read_only(self.path, keep_index=True) as db:
                if not db.execute("SELECT 1 FROM sqlite_master").fetchone():
                    # The SDK made the file just now.
                    return out
                title = "a.name" if self.keep_messages else "NULL"
                rows = db.execute(f"""
                    SELECT r.agent_id, a.workspace_ref, {title}, r.run_id, r.request_id, r.status, r.model,
                           r.model_params_json, r.usage_json, r.latest_checkpoint_ref_json, r.error_code, r.created_at,
                           r.started_at, coalesce(r.finished_at, r.cancelled_at, r.expired_at, r.updated_at)
                    FROM runs r JOIN agents a ON a.agent_id = r.agent_id
                    WHERE r.status != 'QUEUED' ORDER BY r.agent_id, r.turn_number
                """).fetchall()
            agents = {}
            for agent_id, folder, title, *run in rows:
                if run[0] not in self.saved:
                    agents.setdefault((agent_id, folder, title), []).append(run)
            for (agent_id, folder, title), runs in agents.items():
                # Usage is in the index, so a run counts even when its messages are gone.
                messages = database(self.path, agent_id)
                ended = any(status in OUTCOMES for _, _, status, *_ in runs)
                try:
                    with read_only(messages, keep_index=True) if ended and messages.exists() else nullcontext() as db:
                        for run in runs:
                            self._run(out, db, agent_id, clean_project(folder), title, *run)
                except (sqlite3.Error, ValueError) as error:
                    raise ValueError(f"cannot read {messages}: {error}") from None
        except sqlite3.Error as error:
            raise ValueError(f"cannot read {self.path}: {error}") from None
        return out

    def _run(self, out, db, agent_id, project, title, run_id, request_id, status, model, params, usage, checkpoint,
             error_code, created, started, ended):
        outcome = OUTCOMES.get(status)
        # A run that goes on is read once it has ended.
        found = self._details(db, checkpoint, request_id) if db and outcome else _Details()
        start_ns = parse_time(created) or parse_time(started)
        end_ns = max(start_ns, found.last_ns, 0 if outcome is None or error_code == ORPHAN else parse_time(ended))
        title = None if (as_text(title) or "").startswith(NOT_A_TITLE) else as_text(title)
        common = {"agent": AGENT, "session_id": agent_id}
        events = [Turn(
            **common, id=run_id, origin=found.origin, start_ns=start_ns, end_ns=end_ns, outcome=outcome, client=CLIENT,
            project=project, title=title, prompt="\n\n".join(found.prompts) or None,
        )]
        tokens, calls, model = _tokens(load(usage)), max(1, found.replies), as_text(model)
        # Only when it ended, because the SDK writes the tokens then, and an event is saved once.
        if outcome and (tokens or found.answered):
            events.append(ModelCall(
                **common, turn_id=run_id, id=run_id, model=model, start_ns=min(parse_time(started) or start_ns, end_ns),
                end_ns=end_ns, complete=True, error=outcome == "error", stop_reason=None, tokens=tokens, calls=calls,
                cost_nano_usd=cost_nano_usd(model, tokens, fast=_is_fast(params), calls=calls, at_ns=end_ns) if tokens else None,
                client=CLIENT, project=project, output="\n\n".join(found.outputs) or None,
            ))
        used = {}
        for number, (key, start, end) in enumerate(found.tools):
            name, error, tool_input, tool_output = found.about.get(key, (None, False, None, None))
            # Some models number their calls from the start in every reply.
            tool_id, start = _unused(key[0] or f"#{number}", used), start or start_ns
            events.append(ToolCall(
                **common, turn_id=run_id, id=f"{run_id}/{tool_id}", model_call_id=None, name=name or "unknown",
                start_ns=start, end_ns=max(start, end or end_ns), error=error, input=tool_input, output=tool_output,
            ))
        if outcome:
            self.needed[run_id] = {(event.type, event.id) for event in events}
        for event in events:
            {"turn": out.turns, "model_call": out.model_calls, "tool_call": out.tool_calls}[event.type].append(event)

    def _details(self, db, checkpoint, request_id):
        """What the last checkpoint of a run says about it. It also holds the runs before."""
        found, wanted = _Details(), (request_id or "").encode()
        root = as_text(load(checkpoint).get("blobId"))
        if not root or not wanted:
            return found

        def blob(name):
            row = db.execute("SELECT data FROM blobs WHERE id = ?", (name if isinstance(name, str) else name.hex(),)).fetchone()
            value = row[0] if row else b""
            return value.encode() if isinstance(value, str) else value or b""

        root = fields(blob(root))
        for name in root.get(8, []):
            turn = fields(message(fields(blob(name)), 1))
            # The user can add to a request while it runs, which gives it another turn.
            if message(turn, 3) == wanted:
                self._turn(found, blob, turn)
        self._messages(found, blob, root, request_id)
        return found

    def _turn(self, found, blob, turn):
        asked = fields(blob(message(turn, 1)))
        if asked and found.origin == "unknown":
            found.origin = "agent" if message(asked, 27) else "system" if whole(asked, 5) else "human"
        if self.keep_messages and (text := clip(message(asked, 1).decode(errors="replace"))):
            found.prompts.append(text)
        for step in turn.get(2, []):
            step = fields(blob(step))
            if not step:
                continue
            found.answered = True
            text, tool, thought = (fields(message(step, number)) for number in (1, 2, 3))
            if self.keep_messages and (said := clip(message(text, 1).decode(errors="replace"))):
                found.outputs.append(said)
            began, ended = whole(tool, 59) * MILLISECOND, whole(tool, 60) * MILLISECOND
            if 2 in step:
                # Without a time, the end of what came before is the closest one known.
                began = began or found.last_ns
                tool_id = message(tool, 57).decode(errors="replace")
                found.tools.append(((tool_id, found.seen[tool_id]), began, ended or None))
                found.seen[tool_id] += 1
            found.last_ns = max(found.last_ns, began, ended, *(
                whole(part, number) * MILLISECOND for part, number in ((text, 2), (text, 3), (thought, 3), (thought, 4))))

    def _messages(self, found, blob, root, request_id):
        """Count the replies of the model, and find the name and result of each tool."""
        current, names, calls, waiting = None, [], Counter(), {}
        # Messages that a summary has replaced come first. Two lists can share messages, but equal
        # messages in one list were each said.
        for part in [fields(blob(archive)).get(1, []) for archive in root.get(13, [])] + [root.get(1, [])]:
            known = set(names)
            names += [name for name in part if name not in known]
        for name in names:
            row = load(blob(name))
            cursor = as_dict(as_dict(row.get("providerOptions")).get("cursor"))
            if row.get("role") == "user":
                current = as_text(cursor.get("requestId")) or current
            if current != request_id:
                # An earlier run can have tools with the same ids.
                continue
            found.replies += row.get("role") == "assistant"
            failed = as_dict(cursor.get("highLevelToolCallResult")).get("isError") is True
            parts, asked = row.get("content"), {}
            for part in map(as_dict, parts if isinstance(parts, list) else []):
                tool_id, kind = as_text(part.get("toolCallId")), part.get("type")
                if tool_id not in found.seen or kind not in ("tool-call", "tool-result"):
                    continue
                if kind == "tool-call" or tool_id not in waiting:
                    key = tool_id, calls[tool_id]
                    calls[tool_id] += 1
                    # A new reply does not wait for the results of the one before.
                    waiting[tool_id] = asked.setdefault(tool_id, [])
                    asked[tool_id].append(key)
                if kind == "tool-result":
                    # Results come in the order of their calls.
                    key = waiting[tool_id][0]
                    if len(waiting[tool_id]) > 1:
                        del waiting[tool_id][0]
                name, error, tool_input, tool_output = found.about.get(key, (None, False, None, None))
                if self.keep_tools:
                    tool_input = tool_input or as_json_text(part.get("args"))
                    tool_output = tool_output or as_json_text(part.get("result"))
                found.about[key] = name or as_text(part.get("toolName")), error or failed, tool_input, tool_output

    def forget(self, events):
        """Do not read saved runs again."""
        saved = {(event.type, event.id) for event in events}
        self.saved |= {run_id for run_id, needed in self.needed.items() if needed <= saved}


class GrokSdk(Source):
    agent = AGENT
    id = "grok-sdk"
    name = "grok sdk"
    inner = ("projects",)
    many_sessions = True

    @classmethod
    def default_directory(cls, environ=os.environ):
        # In the home folder on every platform. The SDK has no variable that moves it.
        return home_dir(environ) / ".cursor"

    def __init__(self, directory=None):
        super().__init__(directory)
        self.root = self.directory / "projects"

    def watches(self, parts):
        # <workspace>/sdk-agent-store/<hash>. The messages below it change far more often.
        return len(parts) == 1 or (len(parts) < 4 and parts[1] == STORE)

    def source_of(self, path):
        if path.name not in (NAME, f"{NAME}-wal") or not path.is_relative_to(self.root):
            return None
        parts = path.relative_to(self.root).parts
        return path.with_name(NAME) if len(parts) == 4 and parts[1] == STORE else None

    def find(self):
        return sorted(self.root.glob(f"*/{STORE}/*/{NAME}"))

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

        return live.grok_sdk(self.directory, proc)

    def live_folders(self):
        try:
            workspaces = sorted(self.root.iterdir())
        except OSError:
            workspaces = []
        return [self.root, *workspaces, *(folder for w in workspaces for folder in (w / STORE, *sorted((w / STORE).glob("*"))))]
