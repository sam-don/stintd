"""What agents and wrappers say about their own sessions, with `stintd hook`.

The command writes one small file per session in a folder that only this user can open, and the
live view reads that folder. See docs/decisions/0018-live-state-from-hooks.md.

An agent can run this before and after every tool, and waits for it. So it imports little, prints
nothing to stdout, and never ends with status 2, which several agents take as a refusal.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import select
import stat
import sys
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass

from stintd.events import clean_project
from stintd.platforms import PROC, processes, state_dir, uptime_ns
from stintd.session import ALIASES, REASONS, STATES, Session

SECOND = 1_000_000_000
FOLDER = "live"
SUFFIX = ".json"
VERSION = 1
# A hook's JSON can hold a whole file that the agent wrote.
MAX_INPUT = 16 * 1024 * 1024
INPUT_SECONDS = 5
LOCK_SECONDS = 2
LOCK_TRIES = 10
MAX_RECORD = 32 * 1024
MAX_SESSIONS = 256
MAX_TTL = 24 * 3600
# How long a state is believed when nothing new is said.
TTL = {"blocked": 12 * 3600}
USUAL_TTL = 3600
# Keeps a hook that started before the end from opening the session again.
ENDED_SECONDS = 60
AGENT = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
SESSION = re.compile(r"[!-~]{1,256}")
# The reasons that explain each state.
EXPLAINS = {"blocked": tuple(r for r in REASONS if r != "background"), "idle": ("background",)}
# The names that agents use in the JSON they give a hook.
SESSION_NAMES = ("session_id", "sessionId")


def live_dir(environ=os.environ):
    return state_dir(environ) / FOLDER


@dataclass(frozen=True)
class Record:
    """The last thing that was said about a session."""

    agent: str
    session: str
    # None when the session has ended.
    state: str | None
    reason: str | None
    # When this was said, by the clock, and since the computer started.
    at_ms: int
    up_ns: int
    boot: str
    # When the state began.
    since_ms: int
    pid: int | None = None
    # The start time of that process, because its number can be used again.
    started: str | None = None
    cwd: str | None = None
    ttl: int | None = None

    def __post_init__(self):
        number = all(type(n) is int and n >= 0 for n in (self.at_ms, self.up_ns, self.since_ms))
        if not (isinstance(self.agent, str) and AGENT.fullmatch(self.agent)):
            raise ValueError("the agent must be lower-case letters, digits, dots, dashes, or underscores, at most 64")
        if not (isinstance(self.session, str) and SESSION.fullmatch(self.session)):
            raise ValueError("the session id must be 1 to 256 visible ASCII characters without spaces")
        if self.state is not None and self.state not in STATES:
            raise ValueError("unknown state")
        if self.reason is not None and self.reason not in EXPLAINS.get(self.state, ()):
            raise ValueError("this reason does not belong to this state")
        if self.pid is not None and not (type(self.pid) is int and self.pid > 0 and isinstance(self.started, str)):
            raise ValueError("the pid must be a process that runs")
        if self.ttl is not None and not (type(self.ttl) is int and 0 < self.ttl <= MAX_TTL):
            raise ValueError(f"the ttl must be 1 to {MAX_TTL} seconds")
        if not number or not isinstance(self.boot, str) or self.cwd != clean_project(self.cwd):
            raise ValueError("damaged")

    def runs(self, proc):
        return self.pid is not None and processes(proc).start(self.pid) == self.started

    def seen(self, proc, boot, now_ns):
        """The state to show, or None when the session is gone or nobody can tell."""
        age = now_ns - self.up_ns
        if self.state is None or self.boot != boot or age < 0 or (self.pid is not None and not self.runs(proc)):
            return None
        if age < (self.ttl or (USUAL_TTL if self.pid is None else TTL.get(self.state, USUAL_TTL))) * SECOND:
            return self.state
        if self.pid is None:
            return None
        # The others stay true until the process ends, unless the hook said for how long.
        return "unknown" if self.ttl or self.state in ("working", "blocked") else self.state

    def needed(self, proc, boot, now_ns):
        """Whether the file must be kept."""
        if self.state is None:
            return self.boot == boot and 0 <= now_ns - self.up_ns < ENDED_SECONDS * SECOND
        return self.seen(proc, boot, now_ns) is not None


@dataclass(frozen=True)
class Push:
    """A session as its hooks describe it, and when they last did."""

    session: Session
    at_ms: int


def _check(descriptor, is_kind):
    """Refuse what someone else put there, and close it to others if it was open to them."""
    about = os.fstat(descriptor)
    if not is_kind(about.st_mode):
        raise OSError("something else is in the place of the hook files")
    if about.st_uid != os.getuid():
        raise OSError("the hook files belong to another user")
    return about.st_mode & 0o077


@contextmanager
def _opened(folder):
    """The folder itself. All files are reached through it, so it cannot be swapped for another one meanwhile."""
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        yield descriptor, _check(descriptor, stat.S_ISDIR)
    finally:
        os.close(descriptor)


@contextmanager
def _prepared(folder):
    """The folder, made if needed, and open to this user only."""
    folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.mkdir(exist_ok=True, mode=0o700)
    with _opened(folder) as (descriptor, shared):
        # It may be from before, with other permissions.
        if shared:
            os.fchmod(descriptor, 0o700)
        yield descriptor


def _load(name, folder):
    """The record in a file, or None if it is damaged, not a file of this user, or was just removed."""
    try:
        # Without O_NONBLOCK, a named pipe would wait for a writer.
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
        try:
            _check(descriptor, stat.S_ISREG)
            with open(descriptor, "rb", closefd=False) as handle:
                raw = handle.read(MAX_RECORD + 1)
        finally:
            os.close(descriptor)
        about = json.loads(raw) if len(raw) <= MAX_RECORD else None
        if not isinstance(about, dict) or about.pop("version", None) != VERSION:
            return None
        return Record(**about)
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def _names(folder):
    return sorted(name for name in os.listdir(folder) if name.endswith(SUFFIX))


def read(folder=None, proc=PROC, now_ns=None):
    """A Push for each session that is open, as far as its hooks say, the newest last."""
    try:
        with _opened(folder or live_dir()) as (opened, _):
            records = [record for name in _names(opened) if (record := _load(name, opened))]
    except FileNotFoundError:
        return []
    if not records:
        return []
    # After loading them, so that none was said later than now.
    boot, now_ns = processes(proc).boot_id(), uptime_ns() if now_ns is None else now_ns
    records = [(record, state) for record in records if (state := record.seen(proc, boot, now_ns))]
    records.sort(key=lambda item: item[0].up_ns)
    newest = {(record.agent, record.pid): record.session for record, _ in records if record.pid is not None}
    found = []
    for record, state in records:
        # After `/clear`, a process goes on with another session. One that does something is always shown.
        if state not in ("working", "blocked") and newest.get((record.agent, record.pid), record.session) != record.session:
            continue
        same = state == record.state
        found.append(Push(Session(
            record.agent, record.session, state, "hook", record.reason if same else None,
            record.since_ms if same else None, record.pid, record.cwd,
        ), record.at_ms))
    return found


def prepare(folder=None):
    """Make the folder, so that it can be watched before anything arrives."""
    with _prepared(folder or live_dir()):
        pass


def _open_lock(folder):
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    for _ in range(LOCK_TRIES - 1):
        # macOS can say that it is not there when several hooks make it at the same time.
        with suppress(FileNotFoundError):
            return os.open(".lock", flags, 0o600, dir_fd=folder)
        time.sleep(0.001)
    return os.open(".lock", flags, 0o600, dir_fd=folder)


@contextmanager
def _locked(folder):
    # The agent waits for this, so it does not wait for long.
    deadline = time.monotonic() + LOCK_SECONDS
    lock = _open_lock(folder)
    try:
        if _check(lock, stat.S_ISREG):
            os.fchmod(lock, 0o600)
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise OSError("another hook holds the lock") from None
                time.sleep(0.01)
        yield
    finally:
        os.close(lock)


def _write(name, folder, about):
    """Only the holder of the lock writes, so one name is enough. A reader sees the old file or the new one."""
    # One that was left behind can be a link, or open to others.
    with suppress(FileNotFoundError):
        os.unlink(".new", dir_fd=folder)
    new = os.open(".new", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=folder)
    with open(new, "w") as handle:
        json.dump(about, handle)
    os.replace(".new", name, src_dir_fd=folder, dst_dir_fd=folder)


def _remove(name, folder):
    """Remove a file. It may be gone, or a folder, which stintd did not make, so that stays."""
    with suppress(FileNotFoundError, IsADirectoryError):
        try:
            os.unlink(name, dir_fd=folder)
        except PermissionError:
            # macOS says this about a folder too.
            if not stat.S_ISDIR(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode):
                raise


def push(agent, session, state, reason=None, pid=None, cwd=None, ttl=None, folder=None, proc=PROC, up_ns=None, now_ms=None):
    """Save what was said at this moment. `state` is None when the session ended.

    What is not said stays as it was. ValueError if something is wrong with it.
    """
    boot = processes(proc).boot_id()
    up_ns = uptime_ns() if up_ns is None else up_ns
    now_ms = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    if state is None:
        # The process may be gone already.
        pid = cwd = ttl = None
    started = processes(proc).start(pid) if type(pid) is int and pid > 0 else None
    record = Record(agent, session, state, reason, now_ms, up_ns, boot, now_ms, pid, started, clean_project(cwd), ttl)
    name = f"{hashlib.sha256(f'{agent} {session}'.encode()).hexdigest()}{SUFFIX}"
    with _prepared(folder or live_dir()) as opened, _locked(opened):
        old = _load(name, opened)
        if old and old.boot == boot:
            if old.up_ns > up_ns:
                return
            # Nothing is kept for a session that ended, and nothing of one that did.
            if state is not None and (seen := old.seen(proc, boot, up_ns)):
                about = dict(vars(record))
                if record.pid is None:
                    about.update(pid=old.pid, started=old.started)
                about["cwd"] = record.cwd or old.cwd
                # An old state that became unknown with time did not begin as unknown.
                if seen == old.state and (old.state, old.reason) == (state, reason):
                    about["since_ms"] = old.since_ms
                record = Record(**about)
        others = 0
        for other in _names(opened):
            if other == name:
                continue
            kept = _load(other, opened)
            # Another hook may have said something after this one started.
            if kept and kept.needed(proc, boot, max(up_ns, kept.up_ns)):
                others += 1
            else:
                _remove(other, opened)
        if others >= MAX_SESSIONS:
            raise OSError(f"there are already {MAX_SESSIONS} sessions")
        _write(name, opened, {"version": VERSION, **vars(record)})


def _input(stream):
    """The JSON object that the agent gives its hook."""
    if stream is None:
        raise ValueError("there is no input")
    data, deadline = bytearray(), time.monotonic() + INPUT_SECONDS
    descriptor = stream.fileno()
    # Not select(), which refuses a descriptor from 1024.
    waiting = select.poll()
    waiting.register(descriptor, select.POLLIN)
    while True:
        remaining = deadline - time.monotonic()
        # Also when there is more to read, or input that comes slowly would never be late.
        if remaining <= 0 or not waiting.poll(remaining * 1000):
            raise ValueError("the input did not end in time")
        piece = os.read(descriptor, 1 << 20)
        if not piece:
            break
        data += piece
        if len(data) > MAX_INPUT:
            raise ValueError("the input is too large")
    try:
        about = json.loads(data)
    except (ValueError, RecursionError):
        # Not the original error, because it can quote the input.
        about = None
    if not isinstance(about, dict):
        raise ValueError("the input must be one JSON object")
    return about


def add_arguments(parser):
    parser.add_argument("--agent", required=True, help="the agent's name, such as codex")
    parser.add_argument("--session", help="the agent's own id of the session")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--state", choices=STATES)
    what.add_argument("--end", action="store_true", help="the session is closed")
    parser.add_argument("--reason", choices=REASONS, help="what a blocked session waits for, or background for an idle one")
    parser.add_argument("--pid", type=int, help="the agent's process. When it ends, so does the session")
    parser.add_argument("--cwd", help="the folder the agent works in, as a full path")
    parser.add_argument("--ttl", type=int, metavar="SECONDS", help="how long to believe this when nothing new is said")
    parser.add_argument("--stdin", action="store_true",
                        help="take the session and the folder from the JSON that the agent gives its hook. Nothing else is kept")


def run(args, up_ns=None):
    """Save what the arguments say. Return 0, or 1 with the reason on stderr."""
    try:
        up_ns = uptime_ns() if up_ns is None else up_ns
        session, cwd = args.session, args.cwd
        if args.stdin:
            about = _input(sys.stdin)
            session = session or next((about[name] for name in SESSION_NAMES if about.get(name)), None)
            cwd = cwd or about.get("cwd")
        if not session:
            raise ValueError("the session is missing: give --session, or --stdin")
        push(ALIASES.get(args.agent, args.agent), session, None if args.end else args.state, args.reason, args.pid, cwd, args.ttl, up_ns=up_ns)
    except OSError as error:
        print(f"stintd: hook: cannot save: {error.strerror or error}", file=sys.stderr)
        return 1
    except ValueError as error:
        print(f"stintd: hook: {error}", file=sys.stderr)
        return 1
    return 0


class Parser(argparse.ArgumentParser):
    """Ends with 1 and not 2 after a mistake, and does not repeat what was typed."""

    def error(self, message):
        # argparse quotes the values that it does not know.
        self.exit(1, f"{self.prog}: error: wrong options, see `stintd hook --help`\n")


def main(argv):
    try:
        # First, because it counts from its start.
        up_ns = uptime_ns()
    except OSError:
        # run() asks again and says why, which --help does not need.
        up_ns = None
    parser = Parser(prog="stintd hook", description="Say what an agent's session is doing.")
    add_arguments(parser)
    return run(parser.parse_args(argv), up_ns)
