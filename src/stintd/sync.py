"""Read what is new, save it, and send it."""

import fcntl
import os
import socket
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from stintd import live, sender
from stintd.events import DEFAULT_CONTENT
from stintd.inputs import counts_from
from stintd.otlp import DEFAULT_PROJECT
from stintd.source import SourceError
from stintd.sources import owner_of
from stintd.store import SECOND, Store, better, ready_at
from stintd.transcript import originals_first

# A file quiet for this long is forgotten, and read from the start if it changes.
FOLLOW_NS = 3600 * SECOND
RETRY_READ_NS = 300 * SECOND
# Modification times move in steps: a few milliseconds on many systems, and up to two seconds on some
# file systems. Until a step has passed, another write can leave the time as it is.
TIME_STEP_NS = 2 * SECOND
# Save this many events at a time, so a long history can be sent before the queue is full.
GROUP_EVENTS = 1000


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


def open_store(directory, now_ns, sources=None):
    return Store(directory / STATE, socket.gethostname(), now_ns, sources)


def _to_save(stat, looked_ns):
    """The (size, time) to remember of a file, given when it was looked at.

    A database often keeps its size. So when it was written just now, its time is left out, and it is
    read again at the next look, whatever that finds.
    """
    size, changed_ns = stat
    return (size, -1) if abs(looked_ns - changed_ns) < TIME_STEP_NS else stat


class Collector:
    """Saves new events from every agent, reading each session only as it changes."""

    def __init__(self, store, sources, content=DEFAULT_CONTENT, project_path=DEFAULT_PROJECT,
                 origins=live.origins):
        self.store = store
        # Finds what runs each session, given the sources.
        self.origins = origins
        self.sources = sources
        self.content = content
        self.project_path = project_path
        self.followers = {}

    def set_content(self, content):
        """Change what content is kept in memory and sent, resetting open followers if needed."""
        if content != self.content:
            self.content = content
            self.followers.clear()

    def set_project_path(self, project_path):
        """Change which project attributes newly queued traces include."""
        self.project_path = project_path

    def collect(self, now_ns, paths=None, send=lambda: None):
        """Look at some sessions, or all of them. Return (new events, problems).

        `send` is called between groups when there is a lot to save.
        """
        self.store.ensure_roots(self.sources, now_ns)
        self.looked = False
        new, problems = 0, []
        grouped = {}
        for source in self.sources:
            if getattr(source, "duplicate", False):
                continue
            grouped.setdefault(getattr(source, "id", source.agent), []).append(source)
        for group in grouped.values():
            if paths is None:
                mine = []
                seen = set()
                for source in group:
                    try:
                        found = source.find()
                    except OSError as error:
                        problems.append(f"cannot read {source.directory}: {error.strerror}")
                        continue
                    for path in found:
                        owner = owner_of(path, group) or source
                        if path not in seen and not getattr(owner, "duplicate", False):
                            seen.add(path)
                            mine.append((owner, path))
            else:
                mine = []
                for path in paths:
                    owner = owner_of(path, [s for s in self.sources if not getattr(s, "duplicate", False)])
                    if owner and owner in group:
                        mine.append((owner, path))
            new += self._collect(group[0], mine, now_ns, problems, send)
        self.followers = {p: f for p, f in self.followers.items() if f[1] > now_ns - FOLLOW_NS or f[0].keep}
        if paths is None:
            for source in self.sources:
                if clean := getattr(source, "clean", None):
                    clean(self.store, now_ns)
        if paths is None and not problems:
            self.store.mark_history_complete(now_ns)
        return new, problems

    def _collect(self, source, owned, now_ns, problems, send):
        read = []
        for owner, path in owned:
            try:
                # The time of files is that of the computer, so `now_ns` does not do.
                looked_ns = time.time_ns()
                stat = owner.stat(path)
                if not self.store.needs_reading(path, stat, now_ns):
                    continue
                follower, _ = self.followers.get(path) or (owner.follow(path, content=self.content), None)
                read.append((path, _to_save(stat, looked_ns), follower.update(), owner))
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
        if not self.looked:
            # Now, because a turn is saved a while after it ends, when its program may be gone.
            self.looked = True
            self.store.save_origins(self.origins(self.sources), now_ns)
        transcripts = [transcript for _, _, transcript, _ in read]
        best, copies, hints = {}, {}, {}
        # Originals first, so an equal fork copy cannot replace the original.
        ordered = sorted(read, key=lambda item: originals_first(item[2]))
        for path, _, transcript, _ in ordered:
            for event in transcript.events():
                key = (event.agent, event.type, event.id)
                copies.setdefault(key, [])
                if path not in copies[key]:
                    copies[key].append(path)
                if key not in best or better(event, best[key]):
                    best[key] = event
                    hint = transcript.hints.get((event.type, event.id))
                    if hint:
                        hints[key] = hint
                    else:
                        hints.pop(key, None)
        by_transcript = {id(transcript): (path, stat) for path, stat, transcript, _ in read}
        try:
            pairs = source.originals(transcripts)
        except SourceError as error:
            problems.append(f"cannot read {source.name} sessions: {error}")
            for path, _, _, _ in read:
                # Or one that is due would be tried again at once, for ever.
                self.store.postpone_file(path, now_ns + RETRY_READ_NS)
            return 0
        files, periods = [], self.store.input_periods()
        for original, kept in pairs:
            events = []
            for event in kept.events():
                if not counts_from(event, original.input, periods):
                    continue
                chosen = best.get((event.agent, event.type, event.id), event)
                if chosen is not event and getattr(chosen, "session_id", None) != event.session_id:
                    chosen = replace(chosen, session_id=event.session_id)
                events.append(chosen)
            files.append((*by_transcript[id(original)], events))
        # Originals come first, so a copy saved later still counts as seen.
        new, group, size = 0, [], 0
        for number, file in enumerate(files, 1):
            group.append(file)
            size += len(file[2])
            if size >= GROUP_EVENTS or number == len(files):
                new += self.store.record(
                    group, now_ns, content=self.content, copies=copies, project_path=self.project_path, hints=hints,
                )
                group, size = [], 0
                if number < len(files):
                    send()
        for path, _, transcript, _ in read:
            saved = [e for e in transcript.events() if (ready_at(e) or now_ns + 1) <= now_ns]
            self.followers[path][0].forget(saved)
        return new


def sync(sources, traces=None, metrics=None, directory=None, clock=time.time_ns, content=DEFAULT_CONTENT,
         host=None, attributes=None, project_path=DEFAULT_PROJECT, stop=None, inputs=None):
    """Do one round. Return (new events, spans still waiting, problems)."""
    directory = directory or state_dir()
    with only_one(directory):
        store = open_store(directory, clock(), sources)
        try:
            use_host = store.host if host is None else host
            use_attributes = store.attributes if host is None else (attributes or {})
            store.rewrite_waiting(content, project_path, use_host, use_attributes, clock())
            store.ensure_roots(sources, clock())
            store.use_inputs(inputs or {}, clock(), sources)
            early = []

            def send():
                if traces and not store.backing_off(clock()):
                    early.extend(sender.send_traces(store, traces, clock, stop=stop))

            new, problems = Collector(store, sources, content=content, project_path=project_path).collect(
                clock(), send=send,
            )
            problems += early
            if traces:
                problems += sender.send_traces(store, traces, clock, stop=stop)
            if metrics and not (stop is not None and stop()):
                problems += sender.send_metrics(store, metrics, clock, stop=stop)
            return new, store.waiting_spans(), problems
        finally:
            store.close()
