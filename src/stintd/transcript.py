"""What every source produces, and helpers for reading files that grow."""

import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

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
    turns: list = field(default_factory=list)
    model_calls: list = field(default_factory=list)
    tool_calls: list = field(default_factory=list)

    def events(self):
        kinds = {"turn": 0, "model_call": 1, "tool_call": 2}
        return sorted(
            [*self.turns, *self.model_calls, *self.tool_calls],
            key=lambda e: (e.start_ns, kinds[e.type], e.id),
        )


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


@contextmanager
def read_only(path):
    """Open an agent's SQLite database without writing anything beside it.

    Even a read-only connection creates -wal and -shm files when there are none. No
    -wal file means no program has the database open, so it can be read as a plain
    file. If one appears meanwhile, what was read may be wrong.
    """
    log = path.with_name(f"{path.name}-wal")
    in_use = log.exists()
    db = sqlite3.connect(
        f"{path.as_uri()}?mode=ro{'' if in_use else '&immutable=1'}", uri=True, timeout=1, isolation_level=None
    )
    try:
        db.execute("BEGIN")
        yield db
    finally:
        db.close()
    if not in_use and log.exists():
        raise sqlite3.OperationalError("the database was opened while it was read")


class Tail:
    """Gives each complete line of a growing file once."""

    CHECK_BYTES = 256

    def __init__(self, path):
        self.path = Path(path)
        self.offset = 0
        self.inode = None
        self.before_offset = b""

    def read(self, restart, line):
        """Call line() for each new line, after restart() if the file was replaced."""
        with self.path.open("rb") as handle:
            if not self._same_file(handle):
                restart()
                self.offset = 0
                self.inode = os.fstat(handle.fileno()).st_ino
            handle.seek(self.offset)
            for text in handle:
                if not text.endswith(b"\n"):
                    # Still being written. Read it again next time.
                    break
                line(text)
                self.offset += len(text)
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
