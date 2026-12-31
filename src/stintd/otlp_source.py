"""What agents sent to the receiver, kept in files and read like any other agent's files.

The receiver appends rows here before it answers, so nothing is lost if stintd stops, and
`stintd sync` and the local history work without the service. Every trace has a file of its
own. Log records have one per session, and metrics one per agent and day.
"""

import json
import os
import re
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

from stintd.claude_transcript import CLIENT, SDK_ENTRYPOINTS
from stintd.events import DEFAULT_CONTENT, ModelCall, Tokens, ToolCall, Turn, filter_content
from stintd.inputs import SIGNALS
from stintd.otlp_rows import MADE
from stintd.pricing import cost_nano_usd
from stintd.transcript import Tail, Transcript, as_dict

FOLDER = "otlp"
SUFFIX = ".jsonl"
SECOND = 1_000_000_000
# A trace without its first span, and metrics with only input or only output, are taken as they are after
# this long without news.
QUIET_NS = 600 * SECOND
KEEP_NS = 86_400 * SECOND
# For what has no session. otlp.py knows this name.
UNKNOWN_SESSION = f"{MADE}unknown"
MAX_BYTES = 256 * 1024 * 1024
NAME = re.compile(r"[0-9a-f]{32}\.jsonl")
# Where the input and the output are among the tokens of a row.
HALVES = (0, 4)
TOOL_CONTENT = {"tool_input", "tool_output"}
# Writing, cleaning, and removing content happen in different threads.
LOCK = threading.Lock()


class Full(Exception):
    """There is no room for more until older files are removed."""


def spool_dir(environ=os.environ):
    # The same folder as sync.state_dir(), which cannot be imported from here.
    return Path(environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "stintd" / FOLDER


class Spool:
    """Writes rows for OtlpSource to read."""

    def __init__(self, root, limit=MAX_BYTES):
        self.root, self.limit = Path(root), limit

    def prepare(self):
        """Make the folders now, so that they can be watched before anything arrives."""
        self.root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        for folder in (self.root, *(self.root / signal for signal in SIGNALS)):
            folder.mkdir(exist_ok=True, mode=0o700)
            # It may be from before, with other permissions.
            info = folder.stat()
            if info.st_uid == os.getuid() and info.st_mode & 0o077:
                folder.chmod(0o700)

    def size(self):
        return sum(path.stat().st_size for path in OtlpSource(self.root).find())

    def add(self, batch):
        """Append a batch and wait until it is on the disk."""
        with LOCK:
            files = {self.root / signal / f"{name}{SUFFIX}": rows for (signal, name), rows in batch.files.items()}
            for trace_id, rows in batch.links.items():
                path = self.root / "traces" / f"{trace_id}{SUFFIX}"
                # Children end first, so by now it is known whether the trace matters.
                if path in files or path.exists():
                    files[path] = [*files.get(path, []), *rows]
            encoded = {
                path: b"".join(json.dumps(row, separators=(",", ":")).encode() + b"\n" for row in rows)
                for path, rows in files.items()
            }
            if encoded and self.size() + sum(map(len, encoded.values())) > self.limit:
                raise Full
            made = {path.parent for path in encoded if not path.exists()}
            for path, data in encoded.items():
                _append(path, data)
            for folder in made:
                # The names of new files are on the disk only after this.
                handle = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
                try:
                    os.fsync(handle)
                finally:
                    os.close(handle)

    def scrub(self, mode):
        """Remove content that `mode` no longer allows. Anything it cannot read is removed whole."""
        if mode == "full":
            return
        with LOCK:
            for path in OtlpSource(self.root).find():
                data = path.read_bytes()
                if b'"content":' not in data:
                    continue
                kept = []
                for line in data.splitlines():
                    try:
                        row = as_dict(json.loads(line))
                    except (ValueError, RecursionError):
                        continue
                    content = row.pop("content", None)
                    if mode == "no_tool_content" and isinstance(content, dict):
                        row["content"] = {key: text for key, text in content.items() if key not in TOOL_CONTENT}
                    kept.append(json.dumps(row, separators=(",", ":")).encode() + b"\n")
                _replace(path, b"".join(kept))


def _append(path, data):
    handle = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600)
    try:
        before = os.fstat(handle).st_size
        if before and os.pread(handle, 1, before - 1) != b"\n":
            # The computer stopped in the middle of a line. End it, so that only that line is lost.
            data = b"\n" + data
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(handle, view):]
            os.fsync(handle)
        except OSError:
            # The sender tries again, so do not keep half of it.
            os.ftruncate(handle, before)
            raise
    finally:
        os.close(handle)


def _replace(path, data):
    times = path.stat()
    # mkstemp makes a file that only this user can read.
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.utime(name, ns=(times.st_atime_ns, times.st_mtime_ns))
        os.replace(name, path)
    except BaseException:
        os.unlink(name)
        raise


def _is_quiet(path, now_ns):
    return now_ns - path.stat().st_mtime_ns >= QUIET_NS


def _cost(row, tokens):
    """The price of a call, or None. The agent's own figure is only used when there is no other."""
    if row.get("unpriced"):
        # Metrics do not say what the cache served.
        return None

    def price(tokens):
        return cost_nano_usd(
            row.get("model"), tokens, provider=row.get("provider"), fast=bool(row.get("fast")), at_ns=row["end"])

    cost = price(tokens)
    if row["tokens"][3] is None:
        # Nobody said how long the cache keeps what was written, which matters if the model has a price for each.
        longer = price(replace(tokens, cache_write_5m=0, cache_write_1h=tokens.cache_write_5m))
        if longer not in (None, cost):
            cost = None
    return row.get("cost") if cost is None else cost


def _join(row, other):
    """Add the half that `row` does not have yet. Metrics may send input and output apart, and repeat them."""
    for place in HALVES:
        if row["tokens"][place] is None and other["tokens"][place] is not None:
            row["tokens"][place] = other["tokens"][place]
            row["calls"] = max(row["calls"], other["calls"])


def _model_call(row, session, turn_id):
    tokens, cost, complete = None, None, True
    if row.get("tokens"):
        tokens = Tokens(*(number or 0 for number in row["tokens"][:5]), row["tokens"][5])
        cost = _cost(row, tokens)
        # The other half may still come, and is then added to what was saved.
        complete = all(row["tokens"][place] is not None for place in HALVES)
    return ModelCall(
        agent=row["agent"], session_id=session, turn_id=turn_id, id=row["id"], model=row.get("model"),
        start_ns=row["start"], end_ns=row["end"], complete=complete, error=bool(row["error"]), stop_reason=row.get("stop"),
        tokens=tokens, calls=row.get("calls", 1), cost_nano_usd=cost, subagent_id=row.get("subagent"),
        provider=row.get("provider"), client=_client(row), output=as_dict(row.get("content")).get("output"),
    )


def _tool_call(row, session, turn_id):
    content = as_dict(row.get("content"))
    return ToolCall(
        agent=row["agent"], session_id=session, turn_id=turn_id, id=row["id"], model_call_id=None, name=row["name"],
        start_ns=row["start"], end_ns=row["end"], error=bool(row["error"]),
        input=content.get("tool_input"), output=content.get("tool_output"),
    )


def _client(row):
    entry = row.get("entry")
    if not entry:
        return None
    return "sdk" if entry in SDK_ENTRYPOINTS else entry if CLIENT.fullmatch(entry) else None


class Follower:
    """Reads the rows of one file as they arrive."""

    keep = False

    def __init__(self, path, content=DEFAULT_CONTENT, clock=time.time_ns):
        self.path, self.content, self.clock = Path(path), content, clock
        self.signal = self.path.parent.name
        self.tail = Tail(path)
        self._restart()

    def _restart(self):
        self.rows, self.links, self.bad_lines = {}, {}, 0

    def _line(self, text):
        try:
            row = json.loads(text)
            if row["kind"] == "link":
                self.links[row["span"]] = row["parent"]
            else:
                # An exporter that got no answer sends the same rows again.
                first = self.rows.setdefault(row["id"], row)
                if first is not row and self.signal == "metrics":
                    _join(first, row)
        except (ValueError, TypeError, KeyError, RecursionError):
            self.bad_lines += 1

    def update(self):
        # Before reading, so that a row that arrives meanwhile is not taken for silence.
        quiet = _is_quiet(self.path, self.clock())
        self.tail.read(self._restart, self._line)
        out = Transcript(self.path.stem, input=self.signal, bad_lines=self.bad_lines)
        if self.signal == "traces":
            self._trace(out, quiet)
        else:
            for row in self.rows.values():
                if self.signal == "metrics" and not quiet and None in (row["tokens"][place] for place in HALVES):
                    # However long ago its period was, the other half may be on its way.
                    continue
                self._add(out, row, row.get("session") or UNKNOWN_SESSION, row.get("turn"))
        for events in (out.turns, out.model_calls, out.tool_calls):
            events[:] = [filter_content(event, self.content) for event in events]
        return out

    def _add(self, out, row, session, turn_id):
        if row["kind"] == "tool_call":
            out.tool_calls.append(_tool_call(row, session, turn_id))
            return
        out.model_calls.append(_model_call(row, session, turn_id))
        self._hint(out, "model_call", row["id"], row)

    @staticmethod
    def _hint(out, kind, event_id, row):
        if orchestrator := SDK_ENTRYPOINTS.get(row.get("entry")):
            out.hints[(kind, event_id)] = orchestrator

    def _trace(self, out, quiet):
        """One trace is one turn, whichever order its spans arrive in."""
        rows = sorted(self.rows.values(), key=lambda row: (row["start"], -row["end"], row["id"]))
        parents = {**self.links, **{row["span"]: row["parent"] for row in rows}}
        # The first span ends last. Once it is here, nothing more is expected.
        settled = quiet or any(parent is None for parent in parents.values())
        kinds = {row["span"]: row for row in rows}

        def above(span):
            seen = {span}
            while (span := parents.get(span)) and span not in seen:
                seen.add(span)
                yield span

        repeats = self._repeats(rows, kinds, above)
        by_agent = {}
        for row in rows:
            by_agent.setdefault(row["agent"], []).append(row)
        for agent, mine in by_agent.items():
            turns = [row for row in mine if row["kind"] == "turn"]
            session = next((row["session"] for row in mine if row["session"]), None)
            if not session and not settled:
                # A span above these may still name the conversation.
                continue
            session = session or f"{MADE}{self.path.stem}"
            # Without a span for the agent itself there is no turn to belong to.
            turn_id = f"{MADE}{self.path.stem}" if turns or not settled else None
            for row in mine:
                if row["kind"] != "turn" and row["span"] not in repeats:
                    self._add(out, row, row["session"] or session, turn_id)
            if turns and (settled or any(row.get("root") for row in turns)):
                self._turn(out, turns, above, session, turn_id)

    @staticmethod
    def _repeats(rows, kinds, above):
        """Spans about a request that another span describes too, as when a library and its client both report."""
        repeats, answers = set(), {}
        for row in rows:
            if row["kind"] != "model_call":
                continue
            for span in above(row["span"]):
                outer = kinds.get(span)
                if outer is None:
                    continue
                if outer["kind"] != "model_call":
                    # A request made by a tool or another agent is one of its own.
                    break
                # The inner one counts, unless only the outer one knows the tokens.
                repeats.add(row["span"] if outer["tokens"] and not row["tokens"] else span)
        for row in rows:
            if row["kind"] == "model_call" and row["span"] not in repeats and row.get("response"):
                # Some servers use the same ids again, but not for two requests at once.
                same = answers.setdefault(row["response"], [])
                if any(row["start"] < end and start < row["end"] for start, end in same):
                    repeats.add(row["span"])
                same.append((row["start"], row["end"]))
        return repeats

    def _turn(self, out, turns, above, session, turn_id):
        """The outermost runs of an agent, as one turn."""
        spans = {row["span"] for row in turns}
        top = [row for row in turns if not spans.intersection(above(row["span"]))] or turns
        first, last = top[0], max(top, key=lambda row: row["end"])
        out.turns.append(Turn(
            agent=first["agent"], session_id=first["session"] or session, id=turn_id, origin="unknown",
            start_ns=first["start"], end_ns=last["end"], outcome="error" if last["error"] else "completed",
            client=_client(first), prompt=as_dict(first.get("content")).get("prompt"),
        ))
        self._hint(out, "turn", turn_id, first)

    def forget(self, events):
        """Saved log records and metrics are not needed again, unless another half may be added to them.

        The spans of a trace depend on each other.
        """
        if self.signal != "traces":
            for event in events:
                if event.type != "model_call" or event.complete:
                    self.rows.pop(event.id, None)


class OtlpSource:
    """Every agent that sends to the receiver. Which of them count is decided by inputs.py."""

    agent = id = FOLDER
    name = "otlp receiver"

    def __init__(self, root=None, clock=time.time_ns):
        self.root = self.directory = Path(root or spool_dir())
        self.clock = clock

    def watches(self, parts):
        return len(parts) == 1 and parts[0] in SIGNALS

    def source_of(self, path):
        inside = path.parent.parent == self.root and path.parent.name in SIGNALS
        return path if inside and NAME.fullmatch(path.name) else None

    def find(self):
        found = []
        for signal in SIGNALS:
            try:
                with os.scandir(self.root / signal) as entries:
                    found += [self.root / signal / entry.name for entry in entries if NAME.fullmatch(entry.name)]
            except FileNotFoundError:
                continue
        return sorted(found)

    def stat(self, path):
        info = path.stat()
        # Changes once more when the file went quiet, so that it is read again. Log records never wait.
        return info.st_size, info.st_mtime_ns + (path.parent.name != "logs" and _is_quiet(path, self.clock()))

    def follow(self, path, content=DEFAULT_CONTENT):
        return Follower(path, content, self.clock)

    def read(self, path, content="full"):
        return self.follow(path, content).update()

    def originals(self, transcripts):
        return [(t, t) for t in transcripts]

    def clean(self, store, now_ns):
        """Remove files that have been saved and are a day old."""
        for path in self.find():
            with LOCK:
                try:
                    old = now_ns - path.stat().st_mtime_ns >= KEEP_NS
                    if not old or store.needs_reading(path, self.stat(path), now_ns):
                        continue
                    path.unlink()
                except FileNotFoundError:
                    pass
            store.forget_file(path)
