"""Read what is new, save it, and send it."""

import fcntl
import os
import socket
import time
from contextlib import contextmanager
from pathlib import Path

from stintd import claude_transcript, sender
from stintd.store import Store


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


def collect(store, config, now_ns):
    """Save new events from Claude Code. Return how many, and any problems."""
    read, problems = [], []
    for path in claude_transcript.find(config):
        try:
            stat = path.stat()
            if store.needs_reading(path, stat):
                read.append((path, stat, claude_transcript.read(path)))
        except OSError as error:
            problems.append(f"cannot read {path}: {error.strerror}")
    by_transcript = {id(transcript): (path, stat) for path, stat, transcript in read}
    files = []
    for original, kept in claude_transcript.remove_copies([t for _, _, t in read]):
        path, stat = by_transcript[id(original)]
        files.append((path, stat, kept.events()))
    return (store.record(files, now_ns) if files else 0), problems


def sync(config, traces_url=None, metrics_url=None, directory=None, clock=time.time_ns):
    """Do one round. Return (new events, spans still waiting, problems)."""
    directory = directory or state_dir()
    with only_one(directory):
        store = Store(directory / "state.db", socket.gethostname(), clock())
        try:
            new, problems = collect(store, config, clock())
            if traces_url:
                problems += sender.send_traces(store, traces_url, clock)
            if metrics_url:
                problems += sender.send_metrics(store, metrics_url, clock)
            return new, store.waiting_spans(), problems
        finally:
            store.close()
