"""The long-running service. It sleeps until a file changes or something is due."""

import os
import select
import signal
import sqlite3
import sys
import time
from pathlib import Path

from stintd import feed, sender
from stintd.settings import CREDENTIALS, SETTINGS, SIGNALS
from stintd.store import SECOND, day_usage, local_day
from stintd.sync import STATE, Collector, only_one, open_store
from stintd.watcher import Watcher

# Wait this long after a change, because replies arrive as many small writes.
GATHER_NS = 1 * SECOND
METRICS_EVERY_NS = 60 * SECOND
# Changes normally arrive as events. This finds anything they missed.
LOOK_EVERY_NS = 300 * SECOND
# Used instead when Linux will not watch every folder.
POLL_EVERY_NS = 10 * SECOND


def log(message):
    print(message, file=sys.stderr, flush=True)


class Problems:
    """Logs a problem when it starts and ends, not every time it repeats."""

    def __init__(self, log):
        self.log = log
        self.current = {}

    def update(self, area, messages):
        messages = list(dict.fromkeys(messages))
        if messages == self.current.get(area, []):
            return
        for message in messages:
            self.log(message)
        if not messages:
            self.log(f"{area}: working again")
        self.current[area] = messages


class Service:
    def __init__(self, sources, settings, store, watcher, clock=time.time_ns, log=log, saved=lambda: None):
        self.sources, self.settings, self.store = sources, settings, store
        self.watcher, self.clock = watcher, clock
        # Called when there is new usage to show.
        self.saved = saved
        self.problems = Problems(log)
        self.collector = Collector(store, sources)
        self.backends = dict.fromkeys(SIGNALS)
        self.changed = set()
        self.gather_until = None
        self.look_at = 0
        self.metrics_at = 0
        self.watch_settings()
        self.load_settings()

    def watch_settings(self):
        self.settings.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.watcher.add(self.settings.directory)

    def load_settings(self):
        try:
            backends = {signal: self.settings.backend(signal) for signal in SIGNALS}
            content = self.settings.content()
        except (OSError, ValueError) as error:
            # Keep using the last good settings.
            self.problems.update("settings", [f"settings: {error}"])
            return
        # Before anything can be sent, because content may just have been turned off.
        self.store.limit_content(content)
        self.backends = backends
        self.collector.set_content(content)
        self.problems.update("settings", [])
        self.store.try_now()
        self.metrics_at = 0

    def next_ns(self):
        """When there is something to do, unless a file changes first."""
        times = [self.look_at, *self.store.due().values()]
        if self.gather_until is not None:
            times.append(self.gather_until)
        if self.backends["metrics"]:
            times.append(self.metrics_at)
        if self.backends["traces"] and (when := self.store.next_trace_ns()) is not None:
            times.append(when)
        return min(times)

    def file_events(self):
        changed, look_again = self.watcher.read()
        if changed & {self.settings.directory / SETTINGS, self.settings.directory / CREDENTIALS}:
            self.load_settings()
        files = {found for p in changed for s in self.sources if (found := s.source_of(p))}
        self.changed |= files
        if (files or look_again) and self.gather_until is None:
            self.gather_until = self.clock() + GATHER_NS
        if look_again:
            self.look_at = min(self.look_at, self.gather_until)

    def watch(self, source):
        """Watch an agent's folders. One that is not installed is not a problem."""
        root = source.root
        return self.watcher.add_tree(root, lambda p: source.watches(p.relative_to(root).parts)) or not root.is_dir()

    def work(self):
        now = self.clock()
        due = {Path(path) for path, when in self.store.due().items() if when <= now}
        gathered = self.gather_until is not None and self.gather_until <= now
        if self.look_at <= now:
            watched = all([self.watch(source) for source in self.sources])
            self.problems.update("watching", [] if watched else ["cannot watch every folder, so checking often"])
            self.collect(now)
            self.look_at = now + (LOOK_EVERY_NS if watched else POLL_EVERY_NS)
            self.changed.clear()
            self.gather_until = None
        elif gathered or due:
            changed = self.changed if gathered else set()
            # Files that share a session are read together, so copies are noticed.
            self.collect(now, changed | due)
            if gathered:
                self.changed.clear()
                self.gather_until = None
        self.send(now)

    def collect(self, now, paths=None):
        new, problems = self.collector.collect(now, paths, self.send_early)
        self.problems.update("reading", problems)
        if new:
            self.saved()

    def send_early(self):
        """Send traces while a long history is still being saved."""
        now = self.clock()
        if self.backends["traces"] and self.store.next_trace(now) and not self.store.backing_off(now):
            self.problems.update("traces", sender.send_traces(self.store, self.backends["traces"], self.clock))

    def send(self, now):
        """Send traces that are due, and the totals once a minute.

        Totals are sent even when unchanged, or Prometheus treats them as gone.
        """
        traces, metrics = self.backends["traces"], self.backends["metrics"]
        if traces and self.store.next_trace(now):
            self.problems.update("traces", sender.send_traces(self.store, traces, self.clock))
        if metrics and self.metrics_at <= now:
            self.problems.update("metrics", sender.send_metrics(self.store, metrics, self.clock))
            self.metrics_at = now + METRICS_EVERY_NS

    def finish(self):
        """Save and send what is already known before stopping."""
        self.gather_until = None
        self.look_at = self.metrics_at = 0
        self.work()


def start_feed(directory):
    """Start the live view, or return None if this computer cannot have one."""
    path = feed.socket_path()
    if path is None:
        log("live view: off, because XDG_RUNTIME_DIR is not set")
        return None

    def usage():
        now = time.time_ns()
        try:
            return {"day": local_day(now), "agents": day_usage(directory / STATE, local_day(now))}
        except sqlite3.Error:
            return None

    try:
        started = feed.Feed(path, usage, log)
    except OSError as error:
        log(f"live view: off: {error}")
        return None
    started.start()
    log(f"live view: {path}")
    return started


def run(sources, settings, directory):
    """Run until told to stop by SIGTERM or SIGINT."""
    # A signal writes to this pipe, which wakes select() without a race.
    wake, waker = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    stopping = []
    signal.set_wakeup_fd(waker)
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stopping.append(True))
    with only_one(directory):
        store = open_store(directory, time.time_ns())
        watcher = Watcher()
        view = start_feed(directory)
        try:
            service = Service(sources, settings, store, watcher, saved=view.nudge if view else lambda: None)
            for source in sources:
                log(f"{source.name}: {source.root if source.root.is_dir() else 'not found'}")
            for name, backend in service.backends.items():
                log(f"{name}: {backend.url if backend else 'no address set, see `stintd config`'}")
            log(f"content: {service.collector.content}")
            while not stopping:
                service.work()
                wait = max(0, service.next_ns() - time.time_ns()) / SECOND
                if stopping:
                    break
                ready, _, _ = select.select([watcher, wake], [], [], wait)
                if watcher in ready:
                    service.file_events()
            service.finish()
        finally:
            if view:
                view.stop()
            watcher.close()
            store.close()
