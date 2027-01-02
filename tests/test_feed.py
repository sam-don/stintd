"""The live view: what a connected bar is told, and when."""

import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import feed, live, platforms
from stintd.events import ModelCall, Tokens, Turn
from stintd.session import Session
from stintd.store import SECOND, Store, day_usage, local_day

NOON = int(time.mktime((2026, 1, 2, 12, 0, 0, 0, 0, -1))) * SECOND


class Feeding(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.path = self.temp / "stintd.sock"
        self.files = self.temp / "agent"
        self.files.mkdir()
        self.sessions, self.looks, self.logged, self.used = [], 0, [], 0

    def start(self):
        def read():
            self.looks += 1
            if isinstance(self.sessions, Exception):
                raise self.sessions
            return list(self.sessions), []

        self.feed = feed.Feed(self.path, lambda: self.used, self.logged.append, read, lambda: [self.files])
        self.feed.start()
        self.addCleanup(self.feed.stop)

    def connect(self):
        client = socket.socket(socket.AF_UNIX)
        self.addCleanup(client.close)
        client.settimeout(5)
        client.connect(str(self.path))
        lines = client.makefile("rb")
        self.addCleanup(lines.close)
        return client, lambda: json.loads(lines.readline())

    def until(self, true):
        deadline = time.monotonic() + 5
        while not true() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(true())

    def test_changes_are_sent_as_they_happen(self):
        self.start()
        time.sleep(0.05)
        self.assertEqual(self.looks, 0, "nothing is read while no one looks")
        _, read = self.connect()
        self.assertEqual(read(), {"protocol": 1, "number": 1, "sessions": [], "today": 0, "problems": []})
        began = time.monotonic()
        self.sessions = [Session("claude", "s", "working", "native", cwd="/work/a")]
        (self.files / "1.json").write_text("{}")
        message = read()
        self.assertLess(time.monotonic() - began, 3)
        self.assertEqual((message["number"], message["sessions"][0]["state"]), (2, "working"))
        # New usage is told too.
        self.used = 7
        self.feed.nudge()
        self.assertEqual(read()["today"], 7)
        # A second client is told at once, without another look.
        looks = self.looks
        self.assertEqual(self.connect()[1]()["number"], 3)
        self.assertEqual(self.looks, looks)

    def test_a_program_that_ends_is_noticed(self):
        program = subprocess.Popen(["sleep", "60"])
        self.addCleanup(program.wait)
        self.addCleanup(program.kill)
        self.sessions = [Session("claude", "s", "working", "native", pid=program.pid)]
        self.start()
        _, read = self.connect()
        self.assertEqual(len(read()["sessions"]), 1)
        self.sessions = []
        began = time.monotonic()
        program.kill()
        self.assertEqual(read()["sessions"], [])
        self.assertLess(time.monotonic() - began, 3)

    def test_a_program_that_was_gone_already(self):
        """It ended between the look and the moment it was followed."""
        self.sessions = [Session("claude", "s", "working", "native", pid=2 ** 22 + 1)]
        self.start()
        _, read = self.connect()
        self.assertEqual(len(read()["sessions"]), 1)
        self.sessions = []
        began = time.monotonic()
        self.assertEqual(read()["sessions"], [])
        self.assertLess(time.monotonic() - began, 3)

    def test_a_folder_that_comes_or_goes(self):
        """A new one can be the folder of a new session."""
        self.start()
        _, read = self.connect()
        read()
        for name, change in (("made", (self.files / "new").mkdir), ("gone", lambda: shutil.rmtree(self.files))):
            self.sessions = [Session("claude", name, "working", "native")]
            began = time.monotonic()
            change()
            self.assertEqual(read()["sessions"][0]["session_id"], name)
            self.assertLess(time.monotonic() - began, 3)

    def wakes_up(self, kind, read, **others):
        """Start with a made-up watcher or Exits. Returns what wakes it up with what read() is then given."""
        wake, waker = platforms.wake_pipe()
        self.addCleanup(os.close, waker)
        reads = []

        def reading(_):
            reads.append(os.read(wake, 9))
            return read[reads[-1]]

        made_up = type("MadeUp", (kind,), {
            "fileno": lambda _: wake, "read": reading, "close": lambda _: os.close(wake), **others})
        patched = mock.patch.object(platforms, {platforms.Watcher: "watcher", platforms.Exits: "exits"}[kind], made_up)
        patched.start()
        self.addCleanup(patched.stop)
        self.start()
        self.connect()[1]()
        self.until(lambda: self.looks == 1)

        def tell(what):
            told = len(reads)
            os.write(waker, what)
            self.until(lambda: len(reads) > told)

        return tell

    def only_looks_for(self, tell, nothing, *something):
        """A system can wake up the feed when nothing changed. Reading every session then would be a waste."""
        tell(nothing)
        time.sleep(0.7)
        self.assertEqual(self.looks, 1)
        for looks, what in enumerate(something, 2):
            tell(what)
            self.until(lambda: self.looks == looks)

    def test_a_watcher_with_nothing_to_report(self):
        asked = []
        tell = self.wakes_up(platforms.Watcher, {b"0": (set(), False), b"1": ({Path("changed")}, False), b"2": (set(), True)},
                             add=lambda *_: True, __init__=lambda _, look_seconds: asked.append(look_seconds))
        self.only_looks_for(tell, b"0", b"1", b"2")
        # A system that has to look regularly does it more often than for the service.
        self.assertEqual(asked, [1])

    def test_exits_with_nothing_to_report(self):
        tell = self.wakes_up(platforms.Exits, {b"0": set(), b"1": {7}}, follow=lambda *_: True)
        self.only_looks_for(tell, b"0", b"1")

    def test_it_rests_when_the_last_client_leaves(self):
        self.sessions = [Session("claude", "s", "idle", "native", pid=os.getpid())]
        self.start()
        client, read = self.connect()
        read()
        self.until(lambda: self.feed.watcher and self.feed.exits)
        client.shutdown(socket.SHUT_RDWR)
        self.until(lambda: self.feed.watcher is None and self.feed.exits is None and not self.feed.clients)
        looks = self.looks
        self.feed.nudge()
        time.sleep(0.7)
        self.assertEqual(self.looks, looks)
        self.assertEqual(self.connect()[1]()["sessions"][0]["state"], "idle")

    def test_many_writes_are_one_look(self):
        self.start()
        _, read = self.connect()
        read()
        looks, until = self.looks, time.monotonic() + 1
        while time.monotonic() < until:
            (self.files / "busy").write_text("x")
            time.sleep(0.005)
        self.assertLessEqual(self.looks - looks, 3)

    def test_a_slow_client_gets_the_newest_and_delays_no_one(self):
        self.start()
        self.connect()
        _, read = self.connect()
        read()
        for size in range(1, 6):
            self.sessions = [Session("claude", str(size), "idle", "native", cwd="/x" * 200_000)]
            self.feed.nudge()
            self.assertEqual(read()["sessions"][0]["session_id"], str(size))
        slow = next(c for c in self.feed.clients if c.sending)
        self.assertIn(b'"session_id":"5"', slow.next)

    def test_only_this_user_and_only_one(self):
        self.start()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        with self.assertRaisesRegex(OSError, "belongs to another stintd"):
            feed.listen(self.path)
        self.feed.stop()
        self.assertFalse(self.path.exists())
        # Left behind by one that was killed.
        with socket.socket(socket.AF_UNIX) as old:
            old.bind(str(self.path))
        self.start()
        self.assertEqual(self.connect()[1]()["number"], 1)

    def test_use_keeps_a_connected_client(self):
        self.start()
        client, read = self.connect()
        self.assertEqual(read()["number"], 1)
        self.feed.use([])
        self.until(lambda: self.feed.is_alive() and self.feed.clients)
        self.assertGreaterEqual(client.fileno(), 0)
        self.used = 3
        self.feed.nudge()
        self.assertEqual(read()["today"], 3)

    def test_a_fault_is_logged_and_ends_only_the_view(self):
        self.start()
        self.sessions = RuntimeError("odd")
        self.connect()
        self.until(lambda: not self.feed.is_alive())
        self.assertEqual(self.logged, ["live view: stopped: RuntimeError: odd"])
        self.feed.nudge()

    def test_no_place_for_it(self):
        with mock.patch("stintd.platforms.runtime_dir", lambda environ: None):
            self.assertIsNone(feed.socket_path())
        self.assertTrue(all(f.is_dir() for f in live.folders()))


class Days(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "a?b.db"
        self.store = Store(self.path, "h", NOON)
        self.addCleanup(self.store.close)

    def call(self, name, at, tokens, cost=None):
        return ModelCall(agent="claude", session_id="s", turn_id="t", id=name, model="m", start_ns=at, end_ns=at,
                         complete=True, error=False, stop_reason=None, tokens=tokens, cost_nano_usd=cost)

    def test_usage_is_on_the_day_it_happened(self):
        day = 86_400 * SECOND
        turn = Turn(agent="grok", session_id="s", id="t", origin="human", start_ns=NOON, end_ns=NOON, outcome="completed")
        events = [self.call("a", NOON, Tokens(input=1, output=2), 5 * 10**8), self.call("b", NOON, Tokens(cache_read=4)),
                  self.call("c", NOON, None), self.call("old", NOON - day, Tokens(input=9), 1), turn]
        for _ in range(2):
            self.store.record([(Path("f"), (1, 1), events)], NOON + 3600 * SECOND)
        self.assertEqual(day_usage(self.path, local_day(NOON)), {
            "claude": {"turns": 0, "tokens": 7, "cost_usd": 0.5}, "grok": {"turns": 1, "tokens": 0, "cost_usd": 0}})
        self.assertEqual(day_usage(self.path, local_day(NOON - day))["claude"]["tokens"], 9)
        self.assertEqual(day_usage(self.path, "2020-01-01"), {})

    def test_a_file_from_the_first_version_is_updated(self):
        self.store.close()
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE days")
            db.execute("PRAGMA user_version = 1")
        db.close()
        for _ in range(2):
            self.store = Store(self.path, "h", 0)
            self.addCleanup(self.store.close)
            self.assertEqual((self.store.installed_ns, day_usage(self.path, "2026-01-02")), (NOON, {}))


if __name__ == "__main__":
    unittest.main()
