"""The file that Gemini CLI writes its telemetry to, once `stintd init` has turned that on.

It has the calls that no session file has. See docs/decisions/0020-gemini-cli-from-its-files.md. All sessions append
to the same file, one JSON object after another, each from a line `{` to a line `}`. Gemini CLI never makes it smaller, so
stintd takes out what it has read and saved. It is the only file with an agent's data that stintd changes.
"""

import ctypes
import errno
import fcntl
import io
import json
import os
import signal
import time
from pathlib import Path

from stintd.events import DEFAULT_CONTENT, filter_content
from stintd.otlp_in import Log
from stintd.otlp_rows import Batch
from stintd.otlp_source import SECOND, UNKNOWN_SESSION, _model_call
from stintd.transcript import Tail, Transcript, as_dict, as_text

NAME = "stintd-telemetry.log"
# Most of the file is about other things, which need no parsing.
WANTED = b'"gemini_cli.api_response"'
# From linux/falloc.h: give the space of a part back (2), and keep the size (1).
PUNCH_HOLE = 3


def data_start(handle):
    """Where the data begins, after the part that was taken out. That is the end if all of it was."""
    try:
        place = os.lseek(handle.fileno(), 0, os.SEEK_DATA)
    except OSError as error:
        # Nothing but space that was given back, or a system that cannot tell.
        place = os.fstat(handle.fileno()).st_size if error.errno == errno.ENXIO else 0
    # Zeros can be in place of some of it, because a file system gives back whole blocks, and they can be large.
    handle.seek(place)
    while data := handle.read(io.DEFAULT_BUFFER_SIZE):
        rest = data.lstrip(b"\0")
        place += len(data) - len(rest)
        if rest:
            break
    return place


class _Tail(Tail):
    # Gemini CLI ends each run with its metrics, and two runs can have hundreds of bytes in common there.
    CHECK_BYTES = 65536

    def start(self, handle):
        return data_start(handle)


class Follower:
    """Reads the records as they arrive, and keeps only the calls that no session file has."""

    keep = False

    def __init__(self, path, content=DEFAULT_CONTENT):
        self.path, self.content = Path(path), content
        self.tail = _Tail(path)
        self._restart()

    def reset(self):
        """Know nothing, because what was read is no longer there. What is left is read again, from where it begins."""
        self.tail.reset()
        self._restart()

    def _restart(self):
        # Rows that are not saved yet, and the lines of a record whose end is still to come.
        self.rows, self.lines, self.bad_lines = {}, [], 0
        # Where the last whole record ends, up to where everything is saved, and up to where that was taken out.
        self.end = self.done = self.freed = self.tail.offset

    def _line(self, text):
        if text == b"{\n":
            # Something stopped in the middle of the one before.
            self.bad_lines += bool(self.lines)
            self.lines = []
        elif not self.lines:
            return
        self.lines.append(text)
        if text == b"}\n":
            self._record(b"".join(self.lines))
            self.lines, self.end = [], self.tail.offset + len(text)

    def _record(self, data):
        if WANTED not in data:
            return
        try:
            row = json.loads(data)
            resource = dict(as_dict(row.get("resource")).get("_rawAttributes") or ())
            seconds, rest = row["_hrTime"]
            log = Log(resource, "", as_dict(row.get("attributes")), end_ns=int(seconds) * SECOND + int(rest),
                      body=as_text(row.get("_body")))
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            self.bad_lines += 1
            return
        # As if the receiver got it, for an agent that is counted from its files.
        batch = Batch({}, self.content, time.time_ns())
        batch.add("logs", [log])
        self.rows.update((row["id"], row) for rows in batch.files.values() for row in rows)

    def update(self):
        self.tail.read(self._restart, self._line)
        calls = [filter_content(_model_call(row, row.get("session") or UNKNOWN_SESSION, None), self.content)
                 for row in self.rows.values()]
        return Transcript(self.path.stem, bad_lines=self.bad_lines, model_calls=calls)

    def forget(self, events):
        for event in events:
            self.rows.pop(event.id, None)
        if not self.rows:
            self.done = self.end


def make(path):
    """Make the file before Gemini CLI does, which would let other users read it."""
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.fchmod(handle, 0o600)
    finally:
        os.close(handle)


def is_named(folder):
    """Whether the settings of Gemini CLI in this folder mention the file."""
    try:
        return NAME.encode() in (Path(folder) / "settings.json").read_bytes()
    except FileNotFoundError:
        return False


def _alone(handle):
    """Whether no other program has the file open. Until it is closed here, one that opens it has to wait."""
    try:
        # Linux tells us when one waits. The usual signal for that would end this process, and this one does nothing.
        fcntl.fcntl(handle, fcntl.F_SETSIG, signal.SIGURG)
        fcntl.fcntl(handle, fcntl.F_SETLEASE, fcntl.F_WRLCK)
    except (AttributeError, OSError):
        return False
    return True


def _take_out(handle, end):
    """Give back the space up to `end`, while Gemini CLI goes on writing. Return whether this file system can."""
    libc = ctypes.CDLL(None)
    call = getattr(libc, "fallocate64", None) or getattr(libc, "fallocate", None)
    if not call:
        return False
    call.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int64, ctypes.c_int64]
    return call(handle, PUNCH_HOLE, 0, end) == 0


def trim(path, follower, remove):
    """Take out what `follower` has read and that is saved. With `remove`, a file without anything else goes too."""
    try:
        handle = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return
    with os.fdopen(handle, "r+b", buffering=0) as file:
        if os.fstat(handle).st_mode & 0o077:
            os.fchmod(handle, 0o600)
        alone = _alone(handle)
        # Not when it is another file by now, or begins anew.
        known = follower is not None and follower.tail._same_file(file)
        # Otherwise only what was taken out before is known to be saved.
        done = follower.done if known else data_start(file)
        if alone and os.fstat(handle).st_size == done:
            if remove:
                os.unlink(path)
            elif done:
                os.ftruncate(handle, 0)
        elif not known or done <= follower.freed:
            return
        elif not _take_out(handle, done):
            follower.freed = done
            return
    if follower:
        # The next run can look the same where this one ended.
        follower.reset()
