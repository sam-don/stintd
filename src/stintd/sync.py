"""Read what is new, save it, and send it."""

import fcntl
import os
import socket
import time
from contextlib import contextmanager
from pathlib import Path

from stintd import sender
from stintd.store import SECOND, Store, ready_at

# A file quiet for this long is forgotten, and read from the start if it changes.
FOLLOW_NS = 3600 * SECOND
RETRY_READ_NS = 300 * SECOND


def state_dir(environ=os.environ):
    return Path(environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "stintd"


@contextmanager
def only_one(directory):
    """Hold a lock, so two copies never send the same data at once."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(directory / "lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("stintd is already running") from None
        yield


STATE = "state.db"


def open_store(directory, now_ns):
    return Store(directory / STATE, socket.gethostname(), now_ns)


class Collector:
    """Saves new events from every agent, reading each session only as it changes."""

    def __init__(self, store, sources):
        self.store = store
        self.sources = sources
        self.followers = {}

    def collect(self, now_ns, paths=None):
        """Look at some sessions, or all of them. Return (new events, problems)."""
        new, problems = 0, []
        for source in self.sources:
            mine = source.find() if paths is None else sorted(p for p in paths if p.is_relative_to(source.root))
            new += self._collect(source, mine, now_ns, problems)
        self.followers = {p: f for p, f in self.followers.items() if f[1] > now_ns - FOLLOW_NS or f[0].keep}
        return new, problems

    def _collect(self, source, paths, now_ns, problems):
        read = []
        for path in paths:
            try:
                stat = source.stat(path)
                if not self.store.needs_reading(path, stat, now_ns):
                    continue
                follower, _ = self.followers.get(path) or (source.follow(path), None)
                read.append((path, stat, follower.update()))
                self.followers[path] = follower, now_ns
            except FileNotFoundError:
                self.followers.pop(path, None)
                self.store.forget_file(path)
            except (OSError, ValueError) as error:
                # One unreadable session must not stop the others.
                reason = f"cannot read {path}: {error.strerror}" if isinstance(error, OSError) else str(error)
                problems.append(reason)
                self.followers.pop(path, None)
                self.store.postpone_file(path, now_ns + RETRY_READ_NS)
        if not read:
            return 0
        by_transcript = {id(transcript): (path, stat) for path, stat, transcript in read}
        files = [
            (*by_transcript[id(original)], kept.events())
            for original, kept in source.originals([t for _, _, t in read])
        ]
        new = self.store.record(files, now_ns)
        for path, _, transcript in read:
            saved = [e for e in transcript.events() if (ready_at(e) or now_ns + 1) <= now_ns]
            self.followers[path][0].forget(saved)
        return new


def sync(sources, traces=None, metrics=None, directory=None, clock=time.time_ns):
    """Do one round. Return (new events, spans still waiting, problems)."""
    directory = directory or state_dir()
    with only_one(directory):
        store = open_store(directory, clock())
        try:
            new, problems = Collector(store, sources).collect(clock())
            if traces:
                problems += sender.send_traces(store, traces, clock)
            if metrics:
                problems += sender.send_metrics(store, metrics, clock)
            return new, store.waiting_spans(), problems
        finally:
            store.close()
