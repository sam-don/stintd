"""What every source produces, and helpers for reading files that grow."""

import json
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from stintd.mask import READ_CHARS

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class Subagent:
    id: str
    name: str | None = None
    parent_tool_id: str | None = None


@dataclass
class Transcript:
    session_id: str
    subagent: Subagent | None = None
    # True when this file starts with a copy of another session.
    fork: bool = False
    # Lines that were not a JSON object, such as one still being written.
    bad_lines: int = 0
    # Per-event orchestrator hints {(type, id): orchestrator} from the transcript itself.
    hints: dict = field(default_factory=dict)
    turns: list = field(default_factory=list)
    model_calls: list = field(default_factory=list)
    tool_calls: list = field(default_factory=list)
    # Where it came from: files the agent wrote, or a signal it exported. See inputs.py.
    input: str = "files"

    def events(self):
        kinds = {"turn": 0, "model_call": 1, "tool_call": 2}
        return sorted(
            [*self.turns, *self.model_calls, *self.tool_calls],
            key=lambda e: (e.start_ns, kinds[e.type], e.id),
        )


def originals_first(transcript):
    """Sorts transcripts so that one comes before those that can begin with a copy of it."""
    helper = transcript.subagent
    return helper is not None, transcript.fork, transcript.session_id, helper.id if helper else ""


def parse_time(value):
    """Return whole nanoseconds since 1970, or 0 when there is no usable time."""
    if not isinstance(value, str):
        return 0
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return 0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    gap = moment - EPOCH
    # Whole numbers only: a float loses the last digits.
    return max(0, ((gap.days * 86_400 + gap.seconds) * 1_000_000 + gap.microseconds) * 1000)


def as_dict(value):
    return value if isinstance(value, dict) else {}


def as_text(value):
    return value if isinstance(value, str) and value else None


def as_count(value):
    return value if type(value) is int and value > 0 else 0


def clip(text):
    """As much of some content as can be needed, so that long content is not kept."""
    return text[:READ_CHARS] if text else None


def _clip_value(value, left):
    """The start of decoded JSON. `left` holds how many more characters to keep."""
    if isinstance(value, str):
        value = value[: left[0]]
        left[0] -= len(value) + 1
        return value
    left[0] -= 1
    if isinstance(value, list):
        out = []
        for item in value:
            if left[0] <= 0:
                break
            out.append(_clip_value(item, left))
        return out
    if isinstance(value, dict):
        out = {}
        for key in sorted(value):
            if left[0] <= 0:
                break
            name = _clip_value(key, left)
            out[name] = _clip_value(value[key], left)
        return out
    return value


def compact_json(value):
    """Compact JSON, shortened if it is long but still valid."""
    def encode(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    text = encode(value)
    return text if len(text) <= READ_CHARS else encode(_clip_value(value, [READ_CHARS]))


def as_json_text(value):
    """Turn content into text, encoding dicts and lists as compact JSON."""
    if value is None:
        return None
    return clip(value) if isinstance(value, str) else compact_json(value)


@contextmanager
def read_only(path, keep_index=False):
    """Open an agent's SQLite database without writing anything beside it.

    Even a read-only connection creates -wal and -shm files when there are none. No
    -wal file means no program has the database open, so it can be read as a plain
    file. An empty one without a -shm file means the same. If that changes meanwhile,
    what was read may be wrong.

    A program that was killed leaves its -wal file behind. Then SQLite writes the -shm file again for
    every reader, with the same bytes. `keep_index` prevents that, so that looking at a database
    cannot seem to be a change to it. It also means that a -shm file is never made.

    Once SQLite has read something, the program cannot remove these files. If it does so just before
    that, this fails, and SQLite can leave an empty -wal file, which the next look ignores.
    """
    log, index = (path.with_name(f"{path.name}-{end}") for end in ("wal", "shm"))

    def is_in_use():
        try:
            return log.stat().st_size > 0 or index.exists()
        except OSError:
            return False

    in_use = is_in_use()
    db = sqlite3.connect(
        f"{path.as_uri()}?mode=ro{'' if in_use else '&immutable=1'}{'&readonly_shm=1' if keep_index else ''}",
        uri=True, timeout=1, isolation_level=None
    )
    try:
        db.execute("BEGIN")
        # BEGIN alone reads nothing.
        db.execute("PRAGMA schema_version").fetchone()
        yield db
    finally:
        db.close()
    if not in_use and is_in_use():
        raise sqlite3.OperationalError("the database was opened while it was read")


class Tail:
    """Gives each complete line of a growing file once."""

    CHECK_BYTES = 256

    def __init__(self, path):
        self.path = Path(path)
        self.offset = 0
        self.inode = None
        self.before_offset = b""

    def start(self, handle):
        """Where a file that was not read before begins."""
        return 0

    def read(self, restart, line):
        """Call line() for each new line, after restart() if the file was replaced."""
        with self.path.open("rb") as handle:
            if not self._same_file(handle):
                self.offset = self.start(handle)
                restart()
                self.inode = os.fstat(handle.fileno()).st_ino
            handle.seek(self.offset)
            for text in handle:
                if not text.endswith(b"\n"):
                    # Still being written. Read it again next time.
                    break
                line(text)
                self.offset += len(text)
            self.remember(handle)

    def remember(self, handle):
        """What is before the place that was reached, to know the file by."""
        start = max(0, self.offset - self.CHECK_BYTES)
        handle.seek(start)
        self.before_offset = handle.read(self.offset - start)

    def _same_file(self, handle):
        """Whether the part already read is still there, not replaced or rewritten."""
        stat = os.fstat(handle.fileno())
        if stat.st_ino != self.inode or stat.st_size < self.offset:
            return False
        handle.seek(self.offset - len(self.before_offset))
        return handle.read(len(self.before_offset)) == self.before_offset
