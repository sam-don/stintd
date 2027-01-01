"""The long-running service. It sleeps until a file changes or something is due."""

import os
import select
import signal
import sqlite3
import sys
import time
from pathlib import Path

from urllib.parse import urlsplit

from stintd import feed, hook, sender
from stintd.pricing import use as use_prices
from stintd.receiver import Receiver
from stintd.settings import CREDENTIALS, PRICES, SETTINGS, SIGNALS, settings_stamp
from stintd.sources import described, folder_problem, is_dir, known_sources, owner_of, open_sources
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
WATCHED = {SETTINGS, CREDENTIALS, PRICES}


def log(message):
    print(message, file=sys.stderr, flush=True)


def _prices_identity(directory):
    """inode, size and time of prices.json, or None when it is missing."""
    try:
        info = (directory / PRICES).stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns


def _where(source):
    problem = folder_problem(source.directory)
    return source.directory if problem is None else problem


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


def _same_source(left, right):
    return (
        getattr(left, "id", None) == getattr(right, "id", None)
        and getattr(left, "directory", left.root) == getattr(right, "directory", right.root)
    )


class Service:
    def __init__(self, sources, settings, store, watcher, clock=time.time_ns, log=log, saved=lambda: None, view=None,
                 receiver=None):
        self.settings, self.store = settings, store
        self.watcher, self.clock = watcher, clock
        # Called when there is new usage to show.
        self.saved = saved
        self.view = view
        # Takes telemetry from other programs, if the user turned that on.
        self.receiver = receiver
        self.problems = Problems(log)
        self.pinned = sources is not None
        self.sources = sources or []
        self.config = None
        # Why sources from other packages are not used.
        self.broken = []
        self.collector = Collector(store, self.sources)
        self.backends = dict.fromkeys(SIGNALS)
        self.changed = set()
        self.gather_until = None
        self.look_at = 0
        self.metrics_at = 0
        self.settings_stamp = None
        self.prices_id = None
        self.watch_settings()
        self.load_settings(startup=True)

    def settings_changed(self):
        """Whether a settings file changed since the last successful or kept snapshot."""
        return settings_stamp(self.settings.directory) != self.settings_stamp

    def watch_settings(self):
        self.settings.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.watcher.add(self.settings.directory)

    def load_settings(self, startup=False):
        # Stamp first, so a write during loading is still seen as a change.
        stamp = settings_stamp(self.settings.directory)
        try:
            config = self.settings.load()
            broken = []
            sources = self.sources if self.pinned else open_sources(config, problems=broken)
        except (OSError, ValueError) as error:
            if startup or self.config is None:
                raise
            # Keep using the last good settings. Remember this file so a later
            # deletion is noticed and the problem can clear.
            self.problems.update("settings", [f"settings: {error}"])
            self.settings_stamp = stamp
            self.prices_id = _prices_identity(self.settings.directory)
            return
        backends_changed = config.backends != self.backends
        identity_changed = self.config is None or config.host != self.config.host or config.attributes != self.config.attributes
        prices_changed = self.config is None or config.prices != self.config.prices
        # Before anything can be sent, because content or the project may just have been turned off.
        self.store.rewrite_waiting(
            config.content, config.project_path, config.host, config.attributes, self.clock(),
        )
        self.store.use_inputs(config.active_inputs, self.clock(), sources)
        if not self.pinned:
            self._swap_sources(sources)
        self.backends = config.backends
        self.collector.set_content(config.content)
        self.collector.set_project_path(config.project_path)
        self.config = config
        self.broken = described(broken)
        if self.view and not self.pinned:
            self.view.broken = tuple(self.broken)
            self.view.nudge()
        self.settings_stamp = stamp
        self.start_receiver()
        use_prices(config.prices or None)
        self.problems.update("settings", [])
        warnings = [*config.warnings, *config.price_warnings]
        if warnings or self.problems.current.get("settings warnings"):
            self.problems.update("settings warnings", warnings)
        if backends_changed and not startup:
            self.store.try_now()
        if identity_changed or backends_changed:
            self.metrics_at = 0
        self.prices_id = _prices_identity(self.settings.directory)
        if not self.pinned and not startup:
            for source in self.sources:
                self.problems.log(f"{source.name}: {_where(source)}")

    def start_receiver(self):
        """Make the receiver match the settings. Its port may be in use now and free later."""
        if self.receiver:
            problem = self.receiver.configure(self.config, self.store.current_inputs())
            self.problems.update("otlp receiver", [f"otlp receiver: {problem}"] if problem else [])

    def _swap_sources(self, sources):
        old = {(getattr(s, "id", s.agent), str(getattr(s, "directory", s.root))): s for s in self.sources}
        kept, added, removed = [], [], []
        duplicate_changed = False
        for source in sources:
            key = (getattr(source, "id", source.agent), str(getattr(source, "directory", source.root)))
            if key in old:
                previous = old.pop(key)
                duplicate = getattr(source, "duplicate", False)
                if getattr(previous, "duplicate", False) != duplicate:
                    duplicate_changed = True
                previous.duplicate = duplicate
                kept.append(previous)
            else:
                added.append(source)
        removed = list(old.values())
        remaining = [*kept, *added]
        readable = [source for source in remaining if not getattr(source, "duplicate", False)]
        if removed or duplicate_changed:
            keep = [self.settings.directory, *(source.root for source in readable)]
            drop = [source.root for source in removed]
            if duplicate_changed:
                drop += [source.root for source in remaining if getattr(source, "duplicate", False)]
            self.watcher.remove(drop, keep=keep)
            self.collector.followers = {
                path: follower for path, follower in self.collector.followers.items()
                if owner_of(path, readable) is not None
            }
            self.changed = {path for path in self.changed if owner_of(path, readable) is not None}
        self.sources = remaining
        self.collector.sources = self.sources
        if added or removed or duplicate_changed:
            self.look_at = 0
        if self.view:
            self.view.use(self.sources)

    def report_plugins(self):
        """Log what is wrong with sources from other packages. It stays wrong until a restart."""
        failures = [problem for source in self.sources for problem in getattr(source, "problems", ())]
        messages = [*self.broken, *failures]
        if messages or self.problems.current.get("plugins"):
            self.problems.update("plugins", messages)

    def _owned_due(self):
        due = {}
        for path, when in self.store.due().items():
            if owner_of(path, [s for s in self.sources if not getattr(s, "duplicate", False)]):
                due[path] = when
        return due

    def next_ns(self):
        """When there is something to do, unless a file changes first."""
        times = [self.look_at, *self._owned_due().values()]
        if self.gather_until is not None:
            times.append(self.gather_until)
        if self.backends["metrics"]:
            times.append(self.metrics_at)
        if self.backends["traces"] and (when := self.store.next_trace_ns()) is not None:
            times.append(when)
        return min(times)

    def file_events(self):
        changed, look_again = self.watcher.read()
        if changed & {self.settings.directory / name for name in WATCHED}:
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
        problem = folder_problem(root)
        if problem == "not found":
            return True
        if problem:
            return False
        try:
            return self.watcher.add_tree(root, lambda p: source.watches(p.relative_to(root).parts)) or not is_dir(root)
        except OSError:
            return False

    def work(self):
        now = self.clock()
        due = {Path(path) for path, when in self._owned_due().items() if when <= now}
        gathered = self.gather_until is not None and self.gather_until <= now
        if self.look_at <= now:
            watched = all([self.watch(source) for source in self.sources if not getattr(source, "duplicate", False)])
            self.problems.update("watching", [] if watched else ["cannot watch every folder, so checking often"])
            # Deleting prices.json is not an inotify event this watcher asks for.
            if _prices_identity(self.settings.directory) != self.prices_id:
                self.load_settings()
            if self.problems.current.get("otlp receiver"):
                self.start_receiver()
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
        self.report_plugins()
        self.send(now)

    def collect(self, now, paths=None):
        new, problems = self.collector.collect(now, paths, self.send_early)
        self.problems.update("reading", problems)
        if new:
            self.saved()

    def send_early(self):
        """Send traces while a long history is still being saved."""
        now = self.clock()
        # Reloading mid-read would drop the followers in use, so pause instead.
        if self.settings_changed():
            return
        if self.backends["traces"] and self.store.next_trace(now) and not self.store.backing_off(now):
            self.problems.update(
                "traces",
                sender.send_traces(self.store, self.backends["traces"], self.clock, stop=self.settings_changed),
            )

    def send(self, now):
        """Send traces that are due, and the totals once a minute.

        Totals are sent even when unchanged, or Prometheus treats them as gone.
        """
        if self.settings_changed():
            self.load_settings()
        traces = self.backends["traces"]
        if traces and self.store.next_trace(now):
            self.problems.update(
                "traces", sender.send_traces(self.store, traces, self.clock, stop=self.settings_changed),
            )
            if self.settings_changed():
                self.load_settings()
                if self.backends["traces"] and self.store.next_trace(now):
                    self.problems.update(
                        "traces",
                        sender.send_traces(
                            self.store, self.backends["traces"], self.clock, stop=self.settings_changed,
                        ),
                    )
        if self.settings_changed():
            self.load_settings()
        metrics = self.backends["metrics"]
        if metrics and self.metrics_at <= now and not self.settings_changed():
            self.problems.update(
                "metrics", sender.send_metrics(self.store, metrics, self.clock, stop=self.settings_changed),
            )
            if not self.settings_changed():
                self.metrics_at = now + METRICS_EVERY_NS

    def finish(self):
        """Save and send what is already known before stopping."""
        if self.receiver:
            self.receiver.stop()
        self.gather_until = None
        self.look_at = self.metrics_at = 0
        self.work()


def start_feed(directory, sources=None):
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
        # Otherwise the first hook would only be noticed at the next look.
        hook.prepare()
    except OSError as error:
        log(f"live view: cannot use {hook.live_dir()}: {error.strerror or error}")
    try:
        if sources is None:
            started = feed.Feed(path, usage, log)
        else:
            started = feed.Feed(
                path, usage, log,
                read=lambda: feed.live.read_all(sources=sources),
                folders=lambda: feed.live.folders(sources),
            )
    except OSError as error:
        log(f"live view: off: {error}")
        return None
    started.start()
    log(f"live view: {path}")
    return started


def run(sources, settings, directory):
    """Run until told to stop by SIGTERM or SIGINT."""
    config = settings.load()
    if sources is None:
        sources = open_sources(config)
    # A signal writes to this pipe, which wakes select() without a race.
    wake, waker = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    stopping = []
    signal.set_wakeup_fd(waker)
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stopping.append(True))
    with only_one(directory):
        store = open_store(directory, time.time_ns(), known_sources(config, extra=sources))
        watcher = Watcher()
        receiver = Receiver(log)
        view = start_feed(directory, sources)
        try:
            service = Service(
                None, settings, store, watcher,
                saved=view.nudge if view else lambda: None, view=view, receiver=receiver,
            )
            for source in service.sources:
                log(f"{source.name}: {_where(source)}")
            for name, backend in service.backends.items():
                if backend:
                    parts = urlsplit(backend.url)
                    log(f"{name}: {parts.scheme}://{parts.netloc}{parts.path}")
                else:
                    log(f"{name}: no address set, see `stintd config`")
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
            receiver.stop()
            if view:
                view.stop()
            watcher.close()
            store.close()
