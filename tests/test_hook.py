"""Live state that agents and wrappers push. Every id and path here is made up."""

import contextlib
import errno
import fcntl
import io
import json
import os
import re
import resource
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import isolated  # noqa: F401
from stintd import cli, feed, hook, live, platforms, service
from stintd.session import REASONS, Session

ROOT = Path(__file__).resolve().parent.parent
HOUR = 3600
BOOT = "made-up-boot"


@contextlib.contextmanager
def within(seconds):
    """Fail instead of waiting for ever."""
    def late(*_):
        raise AssertionError(f"took more than {seconds} seconds")

    before = signal.signal(signal.SIGALRM, late)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.folder = self.temp / "state" / "stintd" / "live"
        self.proc = self.temp / "proc"
        self.boot(BOOT)
        self.process(10)

    def boot(self, name):
        path = self.proc / "sys" / "kernel" / "random" / "boot_id"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name + "\n")

    def process(self, pid, start=500, status="S"):
        (self.proc / str(pid)).mkdir(parents=True, exist_ok=True)
        (self.proc / str(pid) / "stat").write_text(f"{pid} (agent) {status} {'0 ' * 18}{start} 0 0\n")

    def end(self, pid):
        (self.proc / str(pid) / "stat").unlink()

    def push(self, at=0, state="working", session="s1", agent="codex", **more):
        """Say something `at` seconds after the computer has run for 1000."""
        hook.push(agent, session, state, folder=self.folder, proc=self.proc, up_ns=(1000 + at) * hook.SECOND,
                  now_ms=(5000 + at) * 1000, **more)

    def read(self, at=0):
        return hook.read(self.folder, self.proc, (1000 + at) * hook.SECOND)

    def seen(self, at=0):
        return [(p.session.session_id, p.session.state, p.session.reason) for p in self.read(at)]


class Saying(Case):
    def test_everything_that_was_said(self):
        self.push(state="blocked", reason="permission", pid=10, cwd="/work/demo")
        self.assertEqual(self.read(), [hook.Push(
            Session("codex", "s1", "blocked", "hook", "permission", 5_000_000, 10, "/work/demo"), 5_000_000)])

    def test_what_was_not_said_is_unknown(self):
        self.push(state="blocked")
        session = self.read()[0].session
        self.assertEqual((session.reason, session.pid, session.cwd, session.client, session.orchestrator), (None,) * 5)

    def test_nothing_was_said(self):
        self.assertEqual(self.read(), [])

    def test_the_process_and_folder_are_remembered(self):
        self.push(pid=10, cwd="/work/demo")
        self.push(1, "idle")
        self.assertEqual([(p.session.pid, p.session.cwd) for p in self.read(1)], [(10, "/work/demo")])
        self.end(10)
        self.assertEqual(self.read(1), [])

    def test_an_ended_process_is_not_remembered(self):
        self.push(pid=10)
        self.end(10)
        self.push(1)
        self.assertEqual([p.session.pid for p in self.read(1)], [None])

    def test_a_state_begins_once(self):
        def since(at):
            return self.read(at)[0].session.since_ms // 1000 - 5000

        self.push(0, pid=10)
        self.push(60, pid=10)
        self.assertEqual(since(60), 0)
        self.push(70, "blocked", reason="permission", pid=10)
        self.assertEqual(since(70), 70)
        self.push(80, "blocked", reason="question", pid=10)
        self.assertEqual(since(80), 80)
        self.push(90, pid=10)
        self.assertEqual(since(90), 90)
        # It was unknown in between.
        self.push(90 + 2 * HOUR, pid=10)
        self.assertEqual(since(90 + 2 * HOUR), 90 + 2 * HOUR)

    def test_a_hook_that_started_earlier_does_not_win(self):
        self.push(5, "idle")
        self.push(4, "working")
        self.assertEqual(self.seen(5), [("s1", "idle", None)])
        self.push(5, "working")
        self.assertEqual(self.seen(5), [("s1", "working", None)])

    def test_the_same_id_of_two_agents(self):
        self.push()
        self.push(1, "idle", agent="gemini-cli")
        self.assertEqual([(p.session.agent, p.session.state) for p in self.read(1)], [("codex", "working"), ("gemini-cli", "idle")])

    def test_the_end(self):
        self.push(pid=10)
        # Its process may be gone first.
        self.push(5, None, pid=99)
        self.assertEqual(self.seen(5), [])
        # This one only took longer.
        self.push(4, pid=10)
        self.assertEqual(self.seen(5), [])
        # Opened again.
        self.push(6, pid=10)
        self.assertEqual(self.seen(6), [("s1", "working", None)])

    def test_the_end_keeps_nothing_about_the_session(self):
        self.push(pid=10, cwd="/work/demo", ttl=60)
        self.push(1, None)
        [path] = self.folder.glob("*.json")
        saved = json.loads(path.read_text())
        self.assertEqual([saved[name] for name in ("state", "pid", "started", "cwd", "ttl")], [None] * 5)

    def test_unknown_after_it_was_forgotten_begins_now(self):
        for state, reason in (("working", None), ("blocked", "question")):
            self.push(0, state, reason=reason, session=state, pid=10)
            self.push(13 * HOUR, "unknown", session=state, pid=10)
            [since] = [p.session.since_ms for p in self.read(13 * HOUR) if p.session.session_id == state]
            self.assertEqual(since, (5000 + 13 * HOUR) * 1000)
        self.push(13 * HOUR + 5, "unknown", session="working", pid=10)
        [since] = [p.session.since_ms for p in self.read(13 * HOUR + 5) if p.session.session_id == "working"]
        self.assertEqual(since, (5000 + 13 * HOUR) * 1000)

    def test_what_is_refused(self):
        for wrong in (
            {"agent": "Codex"}, {"agent": ""}, {"agent": "../x"}, {"agent": "a" * 65}, {"session": ""}, {"session": "a b"},
            {"session": "a\x1b"}, {"session": "a" * 257}, {"session": 7}, {"state": "busy"}, {"reason": "permission"},
            {"state": "blocked", "reason": "background"}, {"state": "idle", "reason": "question"},
            {"state": "blocked", "reason": "lunch"}, {"state": None, "reason": "other"}, {"pid": 99}, {"pid": 0}, {"pid": -1}, {"pid": 1 << 31},
            {"ttl": 0}, {"ttl": hook.MAX_TTL + 1},
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                self.push(**wrong)
        self.assertEqual(self.read(), [])

    def test_the_limits_are_allowed(self):
        self.push(agent="a" * 64, session="s" * 256, ttl=hook.MAX_TTL)
        self.assertEqual(len(self.read()), 1)

    def test_every_reason_has_a_state(self):
        for reason in REASONS:
            self.push(state="idle" if reason == "background" else "blocked", reason=reason, session=reason)
        self.assertEqual({p.session.reason for p in self.read()}, set(REASONS))

    def test_a_folder_that_is_no_full_path_is_unknown(self):
        for cwd in ("work/demo", "/" + "a" * 5000, ["/work"]):
            self.push(cwd=cwd)
            self.assertIsNone(self.read()[0].session.cwd)


class Lasting(Case):
    """An agent that crashed or was interrupted never stays working or blocked."""

    def test_the_process_ends(self):
        for state in ("working", "blocked", "idle", "done", "error"):
            with self.subTest(state=state):
                self.process(10)
                self.push(state=state, pid=10)
                self.assertEqual(self.seen(), [("s1", state, None)])
                self.end(10)
                self.assertEqual(self.seen(), [])

    def test_a_process_nobody_waited_for(self):
        self.push(pid=10)
        self.process(10, status="Z")
        self.assertEqual(self.seen(), [])

    def test_the_number_of_the_process_is_used_again(self):
        self.push(pid=10)
        self.process(10, start=900)
        self.assertEqual(self.seen(), [])

    def test_the_computer_started_again(self):
        self.push()
        self.boot("another")
        self.assertEqual(self.seen(5), [])
        self.boot(BOOT)
        self.assertEqual(self.seen(-5), [])

    def test_a_process_that_goes_on(self):
        for state, hours in (("working", 1), ("blocked", 12)):
            with self.subTest(state=state):
                self.push(0, state, reason="question" if state == "blocked" else None, session=state, pid=10)
                before, after = ([p.session for p in self.read(at) if p.session.session_id == state][0]
                                 for at in (hours * HOUR - 1, hours * HOUR))
                self.assertEqual(before.state, state)
                self.assertEqual((after.state, after.reason, after.since_ms), ("unknown", None, None))
                hook.push("codex", state, None, folder=self.folder, proc=self.proc, up_ns=1001 * hook.SECOND)
        for state in ("idle", "done", "error"):
            self.push(0, state, session="quiet", pid=10)
            self.assertEqual(self.seen(300 * HOUR), [("quiet", state, None)])

    def test_without_a_process(self):
        for state in ("working", "blocked", "idle", "done", "error"):
            self.push(state=state)
            self.assertEqual(self.seen(HOUR - 1), [("s1", state, None)])
            self.assertEqual(self.seen(HOUR), [])

    def test_a_time_of_its_own(self):
        self.push(ttl=10)
        self.push(session="s2", pid=10, ttl=3 * HOUR)
        self.assertEqual(sorted(self.seen(9)), [("s1", "working", None), ("s2", "working", None)])
        self.assertEqual(self.seen(10), [("s2", "working", None)])
        self.assertEqual(self.seen(3 * HOUR), [("s2", "unknown", None)])

    def test_a_time_of_its_own_is_for_every_state(self):
        for state in ("working", "blocked", "idle", "done", "error"):
            with self.subTest(state=state):
                self.push(0, state, pid=10, ttl=300)
                self.assertEqual(self.seen(299), [("s1", state, None)])
                self.assertEqual(self.seen(300), [("s1", "unknown", None)])
                self.assertIsNone(self.read(300)[0].session.since_ms)

    def test_a_process_goes_on_with_another_session(self):
        self.push(0, "idle", pid=10)
        self.push(1, "working", session="s2", pid=10)
        self.assertEqual(self.seen(1), [("s2", "working", None)])
        # Several can work in one server.
        self.push(2, "working", pid=10)
        self.assertEqual(self.seen(2), [("s2", "working", None), ("s1", "working", None)])
        # Without a process, nobody can tell.
        self.push(3, "idle", session="s3")
        self.push(4, "idle", session="s4")
        self.assertEqual([s for s, _, _ in self.seen(4)], ["s2", "s1", "s3", "s4"])


class Files(Case):
    def names(self):
        return sorted(path.name for path in self.folder.glob("*.json"))

    def test_only_this_user_can_open_them(self):
        self.folder.mkdir(parents=True, mode=0o755)
        self.folder.chmod(0o755)
        before = os.umask(0)
        self.addCleanup(os.umask, before)
        self.push(session="../../escape")
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        found = [path for path in self.temp.rglob("*") if path.is_file() and self.proc not in path.parents]
        self.assertEqual({path.parent for path in found}, {self.folder})
        self.assertEqual({path.stat().st_mode & 0o777 for path in found}, {0o600})

    def test_a_folder_that_is_a_link_is_not_used(self):
        other = self.temp / "other"
        other.mkdir(mode=0o755)
        other.chmod(0o755)
        (other / "mine.json").write_text("{}")
        self.folder.parent.mkdir(parents=True)
        self.folder.symlink_to(other)
        for use in (self.push, self.read, lambda: hook.prepare(self.folder)):
            with self.assertRaises(OSError):
                use()
        self.assertEqual([path.name for path in other.iterdir()], ["mine.json"])
        self.assertEqual(other.stat().st_mode & 0o777, 0o755)

    def test_a_link_above_the_folder_is_fine(self):
        (self.temp / "moved").mkdir()
        (self.temp / "state").symlink_to(self.temp / "moved")
        self.push()
        self.assertEqual(self.seen(), [("s1", "working", None)])

    def test_a_folder_or_file_of_another_user_is_not_used(self):
        self.push()
        with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
            for use in (self.push, self.read, lambda: hook.prepare(self.folder)):
                with self.assertRaisesRegex(OSError, "another user"):
                    use()
        mine, real = os.getuid(), os.fstat
        # Left by someone while the folder was open to others.
        def owner(descriptor):
            found = real(descriptor)
            return found if stat.S_ISDIR(found.st_mode) else os.stat_result([*found[:4], mine + 1, *found[5:]])

        with mock.patch.object(os, "fstat", owner):
            self.assertEqual(self.seen(), [])
            with self.assertRaisesRegex(OSError, "another user"):
                self.push(1)

    def test_links_in_the_folder_are_not_followed(self):
        self.push()
        victim = self.temp / "victim"
        victim.write_text("keep this")
        (self.folder / ".new").symlink_to(victim)
        self.push(1, "idle")
        self.assertEqual(victim.read_text(), "keep this")
        self.assertEqual(self.seen(1), [("s1", "idle", None)])
        self.assertEqual([path.is_symlink() for path in self.folder.glob("*.json")], [False])
        # One that would be read, if links were.
        [path] = self.folder.glob("*.json")
        copy = self.temp / "copy"
        copy.write_text(path.read_text().replace('"s1"', '"s2"'))
        (self.folder / "link.json").symlink_to(copy)
        self.assertEqual(self.seen(1), [("s1", "idle", None)])
        self.push(2)
        self.assertEqual(len(self.names()), 1)
        self.assertTrue(copy.exists())
        (self.folder / ".lock").unlink()
        (self.folder / ".lock").symlink_to(self.temp / "made")
        with self.assertRaises(OSError):
            self.push(3)
        self.assertFalse((self.temp / "made").exists())

    def test_files_that_others_could_read_before(self):
        self.folder.mkdir(parents=True)
        for name in (".lock", ".new"):
            (self.folder / name).write_text("")
            (self.folder / name).chmod(0o644)
        self.push()
        self.assertEqual({path.stat().st_mode & 0o777 for path in self.folder.iterdir()}, {0o600})
        self.assertEqual(len(list(self.folder.iterdir())), 2)

    def test_a_pipe_does_not_stop_it(self):
        self.push()
        os.mkfifo(self.folder / "pipe.json")
        with within(5):
            self.assertEqual(self.seen(), [("s1", "working", None)])
            self.push(1, "idle")
            self.assertEqual(self.seen(1), [("s1", "idle", None)])
            (self.folder / ".lock").unlink()
            os.mkfifo(self.folder / ".lock")
            with self.assertRaises(OSError):
                self.push(2)

    def test_a_folder_among_the_files_does_not_stop_it(self):
        self.push()
        (self.folder / "a folder.json").mkdir()
        self.push(1, "idle")
        self.push(1, session="s2")
        self.assertEqual(sorted(self.seen(1)), [("s1", "idle", None), ("s2", "working", None)])
        self.assertTrue((self.folder / "a folder.json").is_dir())

    def test_what_macos_says_about_a_folder(self):
        """PermissionError, where Linux says IsADirectoryError. About a file, it is a problem on both."""
        remove = os.unlink

        def unlink(name, dir_fd):
            if name != ".new":
                raise PermissionError(errno.EPERM, "Operation not permitted", name)
            remove(name, dir_fd=dir_fd)

        self.push()
        (self.folder / "a folder.json").mkdir()
        with mock.patch("os.unlink", unlink):
            self.push(1, "idle")
            self.assertEqual(self.seen(1), [("s1", "idle", None)])
            # A link to a folder is not one.
            for make in (lambda path: path.write_text("made up"), lambda path: path.symlink_to(self.folder)):
                make(self.folder / "damaged.json")
                with self.assertRaises(PermissionError):
                    self.push(2)
                remove(self.folder / "damaged.json")

    def test_old_ones_are_removed(self):
        self.push(pid=10)
        self.push(session="s2")
        self.push(session="s3")
        self.push(1, None, session="s3")
        (self.folder / "broken.json").write_text("{")
        self.end(10)
        self.push(hook.ENDED_SECONDS, session="s4")
        self.assertEqual(len(self.names()), 3, "s2, the end of s3, and s4")
        self.push(hook.ENDED_SECONDS + 1, session="s4")
        self.assertEqual(len(self.names()), 2)
        self.push(HOUR, session="s4")
        self.assertEqual(len(self.names()), 1)

    def test_one_that_started_earlier_removes_nothing_newer(self):
        self.push(5)
        self.push(4, session="s2")
        self.assertEqual(sorted(s for s, _, _ in self.seen(5)), ["s1", "s2"])

    def test_a_late_hook_does_not_open_it_again_after_others_were_heard(self):
        self.push(5, None)
        self.push(5, session="s2")
        self.push(4)
        self.assertEqual(self.seen(5), [("s2", "working", None)])

    def test_old_ones_are_found_wherever_they_are(self):
        for number in range(6):
            self.push(session=f"s{number}")
        for number in range(6):
            self.push(HOUR + number, session=f"s{number}")
            self.assertEqual(len(self.names()), number + 1)

    def test_the_usual_folder(self):
        self.assertEqual(hook.live_dir({"HOME": "/home/me"}), platforms.state_dir({"HOME": "/home/me"}) / "live")
        self.assertEqual(hook.live_dir({"HOME": "/home/me", "XDG_STATE_HOME": "/data"}), Path("/data/stintd/live"))

    def test_no_more_than_so_many(self):
        with mock.patch.object(hook, "MAX_SESSIONS", 2):
            self.push()
            self.push(session="s2")
            with self.assertRaisesRegex(OSError, "already 2"):
                self.push(session="s3")
            self.push(1, "idle")
            self.push(HOUR, session="s3")
        self.assertEqual(self.seen(HOUR), [("s1", "idle", None), ("s3", "working", None)])

    def test_damaged_files_do_not_hide_good_ones(self):
        self.push()
        good = json.loads((self.folder / self.names()[0]).read_text())
        for number, text in enumerate((
            "", "[]", "{}", "[" * 100_000, json.dumps(good | {"version": 2}), json.dumps(good | {"extra": 1}),
            json.dumps(good | {"state": "busy"}), json.dumps(good | {"state": ["idle"]}), json.dumps(good | {"up_ns": "soon"}),
            json.dumps(good | {"at_ms": -1}), json.dumps(good | {"since_ms": None}), json.dumps(good | {"cwd": "work"}),
            json.dumps(good | {"pid": 10}), json.dumps(good | {"pid": True, "started": "500"}), json.dumps(good | {"boot": 1}),
            json.dumps(good) + " " * hook.MAX_RECORD,
        )):
            (self.folder / f"{number}.json").write_text(text)
        (self.folder / "a folder.json").mkdir()
        (self.folder / "99.json").write_bytes(b"\xff\xfe")
        self.assertEqual(self.seen(), [("s1", "working", None)])

    def test_many_at_once(self):
        def say(number):
            for at in range(5):
                self.push(number * 5 + at, session=f"s{number}")
                self.push(number * 5 + at, session="same", cwd=f"/work/{number * 5 + at}")

        threads = [threading.Thread(target=say, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        found = {p.session.session_id: p.session.cwd for p in self.read(40)}
        self.assertEqual(found.pop("same"), "/work/39")
        self.assertEqual(sorted(found), [f"s{n}" for n in range(8)])

    def test_the_lock_is_not_there_although_it_was_just_made(self):
        """As macOS says now and then when several hooks make it at the same time."""
        real, answers = os.open, []

        def opened(path, *arguments, **more):
            if path == ".lock" and answers:
                answers.pop()
                raise FileNotFoundError(errno.ENOENT, "made up", path)
            return real(path, *arguments, **more)

        with mock.patch.object(hook.os, "open", opened):
            answers[:] = [None] * (hook.LOCK_TRIES - 1)
            self.push()
            self.assertEqual((self.seen(), answers), ([("s1", "working", None)], []))
            # Something else is wrong, such as a folder that was removed.
            answers[:] = [None] * hook.LOCK_TRIES
            self.assertRaises(FileNotFoundError, self.push, 1)

    def test_it_does_not_wait_long_for_another(self):
        self.push()
        with open(self.folder / ".lock") as lock, mock.patch.object(hook, "LOCK_SECONDS", 0.05):
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(OSError, "another hook"):
                self.push(1, "idle")
        self.assertEqual(self.seen(1), [("s1", "working", None)])


class Together(unittest.TestCase):
    """With the sessions that stintd reads from the files of an agent."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        patch = mock.patch.dict(os.environ, {"XDG_STATE_HOME": temp.name})
        patch.start()
        self.addCleanup(patch.stop)
        self.pid = os.getpid()

    def show(self, *sessions):
        source = SimpleNamespace(name="made up", live=lambda proc: list(sessions))
        look = SimpleNamespace(add_to=lambda found, shown: found, problems=[])
        found, problems = live.read_all(sources=[source], look=look)
        self.assertEqual(problems, [])
        return found

    def test_one_that_only_a_hook_knows(self):
        own = Session("grok", "g1", "idle", "native")
        hook.push("codex", "s1", "working", pid=self.pid, cwd="/work/demo", now_ms=7000)
        self.assertEqual(self.show(own), [own, Session("codex", "s1", "working", "hook", None, 7000, self.pid, "/work/demo")])

    def test_several(self):
        for name in ("g1", "s1", "g2", "s2"):
            hook.push("grok", name, "blocked")
        shown = self.show(*(Session("grok", name, "unknown", "native") for name in ("g1", "g2")))
        self.assertEqual([(s.session_id, s.state) for s in shown], [(name, "blocked") for name in ("g1", "g2", "s1", "s2")])

    def test_the_files_of_the_agent_win(self):
        for own, said, reason in (("idle", "working", None), ("idle", "blocked", "question"), ("working", "idle", None), ("working", "error", None),
                                  ("blocked", "working", None), ("error", "working", None), ("unknown", "unknown", None)):
            with self.subTest(own=own, said=said):
                hook.push("grok", "g1", said, reason)
                session = Session("grok", "g1", own, "native", since_ms=5, pid=self.pid)
                self.assertEqual(self.show(session), [session])

    def test_a_hook_fills_in_what_they_do_not_say(self):
        hook.push("grok", "g1", "blocked", "permission", cwd="/other", now_ms=9000)
        for state, since in (("unknown", None), ("unknown", 9999), ("working", None), ("working", 8000), ("working", 9000)):
            with self.subTest(state=state, since=since):
                own = Session("grok", "g1", state, "native", since_ms=since, pid=self.pid, cwd="/work", client="cli")
                self.assertEqual(self.show(own), [
                    Session("grok", "g1", "blocked", "hook", "permission", 9000, self.pid, "/work", client="cli")])

    def test_an_old_hook_does_not_hide_that_it_works_again(self):
        hook.push("grok", "g1", "blocked", "permission", now_ms=9000)
        own = Session("grok", "g1", "working", "native", since_ms=9001)
        self.assertEqual(self.show(own), [own])

    def test_open_twice(self):
        hook.push("grok", "g1", "blocked", pid=self.pid)
        here, there = (Session("grok", "g1", "working", "native", pid=pid) for pid in (self.pid, 1))
        self.assertEqual([s.state for s in self.show(there, here)], ["working", "blocked"])
        hook.push("grok", "g1", None)
        hook.push("grok", "g2", "blocked")
        here, there = (Session("grok", "g2", "working", "native", pid=pid) for pid in (None, 1))
        self.assertEqual([s.state for s in self.show(there, here)], ["working", "working"])

    def test_a_process_that_runs_another_session(self):
        hook.push("claude", "s1", "working", pid=self.pid)
        for own in (Session("claude", "s2", "idle", "native", pid=self.pid), Session("grok", "s1", "idle", "native", pid=self.pid, client="cli")):
            self.assertEqual(self.show(own), [own])
        # This program runs many.
        server = Session("opencode", "o1", "working", "native", pid=self.pid)
        self.assertEqual([s.session_id for s in self.show(server)], ["o1", "s1"])

    def test_an_orchestrator_comes_after_it(self):
        hook.push("codex", "s1", "working", pid=self.pid)
        seen = []
        look = SimpleNamespace(add_to=lambda found, shown: seen.extend(found) or found, problems=[])
        live.read_all(sources=[], look=look)
        self.assertEqual([(s.session_id, s.state_source) for s in seen], [("s1", "hook")])

    def test_a_folder_that_cannot_be_read(self):
        with mock.patch.object(hook, "read", side_effect=PermissionError(13, "Permission denied")):
            sessions, problems = live.read_all(sources=[])
        self.assertEqual(sessions, [])
        self.assertIn("cannot read hook sessions", problems[0])

    def test_status_shows_it(self):
        hook.push("codex", "s1", "blocked", "permission", cwd="/work/demo")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["status", "--json"]), 0)
        shown = json.loads(out.getvalue())["sessions"]
        self.assertEqual([(s["agent"], s["state"], s["reason"], s["state_source"]) for s in shown], [("codex", "blocked", "permission", "hook")])

    def test_a_client_is_told_at_once(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": temp}), \
                mock.patch.object(service, "log"), mock.patch.object(feed, "LOOK_ANYWAY_SECONDS", 60):
            view = service.start_feed(Path(temp), [])
            self.addCleanup(view.stop)
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(10)
                client.connect(str(feed.socket_path()))
                with client.makefile("rb") as lines:
                    self.assertEqual(json.loads(lines.readline())["sessions"], [])
                    agent = subprocess.Popen(["sleep", "60"])
                    try:
                        hook.push("codex", "s1", "working", pid=agent.pid)
                        self.assertEqual([s["state"] for s in json.loads(lines.readline())["sessions"]], ["working"])
                    finally:
                        agent.kill()
                        agent.wait()
                    self.assertEqual(json.loads(lines.readline())["sessions"], [])


class GrokSdk(unittest.TestCase):
    """With a made-up store of Grok Build's SDK, alone and as T3 Code runs it."""

    def setUp(self):
        from make_fixtures import SIZES, SdkAgent
        from stintd.grok_sdk import GrokSdk as Source
        from test_orchestrator import Case as Programs

        self.id, self.programs = SIZES, Programs("run")
        self.programs.setUp()
        self.addCleanup(self.programs.doCleanups)
        folder, proc = self.programs.temp / ".cursor", self.programs.proc
        self.programs.process(77, start=150, environ={"HC_TERMINAL_SOCKET": "x"})
        owner = {"runId": "run-1-q1", "pid": 77}
        SdkAgent(folder, SIZES).run("q1", "RUNNING", 0, checkpoint=False, resume=json.dumps({"owner": owner}))
        self.source = SimpleNamespace(id="grok-sdk", name="grok sdk", configured="default", live=lambda _: Source(folder).live(proc))

    def show(self):
        sessions, problems = live.read_all(sources=[self.source], look=self.programs.look())
        self.assertEqual(problems, [])
        return [(s.session_id, s.state, s.reason, s.state_source, s.client, s.orchestrator) for s in sessions]

    def test_its_own_store(self):
        self.assertEqual(self.show(), [(self.id, "working", None, "native", "sdk", None)])
        hook.push("grok", self.id, "blocked", "permission")
        self.assertEqual(self.show(), [(self.id, "blocked", "permission", "hook", "sdk", None)])
        hook.push("grok", self.id, "working")
        self.assertEqual(self.show(), [(self.id, "working", None, "native", "sdk", None)])

    def test_another_session_in_its_process(self):
        said = hook.Push(Session("grok", "g2", "working", "hook", pid=77), 1)
        with mock.patch.object(hook, "read", return_value=[said]):
            # The process is in herdr, but it runs many sessions.
            self.assertEqual(self.show()[1:], [("g2", "working", None, "hook", "sdk", None)])

    def test_in_t3_code(self):
        t3 = self.programs
        t3.t3_server()
        t3.t3_thread("a", driver="cursor", native=self.id)
        t3.t3_turn("a", "running")
        hook.push("grok", self.id, "working")
        self.assertEqual(self.show(), [(self.id, "working", None, "native", "sdk", "t3code")])
        t3.t3_request("a", "command")
        self.assertEqual(self.show(), [(self.id, "blocked", "permission", "t3code", "sdk", "t3code")])
        hook.push("grok", self.id, "blocked", "permission")
        self.assertEqual(self.show(), [(self.id, "blocked", "permission", "hook", "sdk", "t3code")])
        # Answered there, and the next hook only runs when the tool ends.
        t3.t3_request("a", "command", status="resolved")
        self.assertEqual(self.show(), [(self.id, "working", None, "t3code", "sdk", "t3code")])

    def test_one_that_t3_code_and_a_hook_know(self):
        t3 = self.programs
        t3.t3_server()
        t3.t3_thread("b", driver="cursor", native="b1")
        t3.t3_turn("b", "running")
        hook.push("grok", "b1", "working")
        self.assertEqual(self.show()[1:], [("b1", "working", None, "hook", None, "t3code")])


class Shell(unittest.TestCase):
    """Runs the real command, as an agent does."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "state"
        program = Path(temp.name) / "bin" / "stintd"
        program.parent.mkdir()
        program.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m stintd "$@"\n')
        program.chmod(0o755)
        self.environment = os.environ | {
            "XDG_STATE_HOME": str(self.state), "PYTHONPATH": str(ROOT / "src"), "PATH": f"{program.parent}:{os.environ['PATH']}"}

    def shell(self, command, given=b""):
        """Run a command like an agent does: with a shell that this process started."""
        return subprocess.run(["sh", "-c", command], input=given, capture_output=True, env=self.environment, timeout=30)

    def read(self):
        return [p.session for p in hook.read(self.state / "stintd" / "live")]

    def saved(self):
        return b"".join(path.read_bytes() for path in self.state.rglob("*") if path.is_file())


class Command(Shell):
    def test_it_keeps_only_the_session_and_folder(self):
        given = {"session_id": "s1", "cwd": "/work/demo", "prompt": "SECRET one", "tool_input": {"content": "SECRET two" * 200_000},
                 "transcript_path": "/home/SECRET"}
        done = self.shell("stintd hook --agent codex --state working --stdin --pid $PPID", json.dumps(given).encode())
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"", b""))
        [session] = self.read()
        self.assertEqual((session.session_id, session.cwd, session.pid), ("s1", "/work/demo", os.getpid()))
        self.assertNotIn(b"SECRET", self.saved())

    def test_when_it_was_said(self):
        before = time.time_ns() // 1_000_000
        self.shell("stintd hook --agent codex --session s1 --state working")
        self.assertTrue(before <= self.read()[0].since_ms <= time.time_ns() // 1_000_000)
        # It counts from its start, however long the input took.
        with mock.patch.dict(os.environ, self.environment), mock.patch.object(hook, "uptime_ns", side_effect=[7, 9]):
            self.assertEqual(hook.main(["--agent", "codex", "--session", "s2", "--state", "working"]), 0)
        self.assertIn(b'"up_ns": 7,', self.saved())

    def test_options_win_over_the_input(self):
        given = json.dumps({"sessionId": "s1", "cwd": "/work/demo"}).encode()
        self.shell("stintd hook --agent codex --state idle --stdin --session s2 --cwd /work/other", given)
        self.assertEqual([(s.session_id, s.cwd) for s in self.read()], [("s2", "/work/other")])

    def test_a_mistake_never_refuses_what_the_agent_does(self):
        given = b'{"session_id": "has a SECRET", "cwd": "/SECRET"}'
        for command in (
            "stintd hook", "stintd hook --agent codex --session s1", "stintd hook --agent codex --session s1 --state SECRET",
            "stintd hook --agent codex --session s1 --state idle --end", "stintd hook --agent codex --session s1 --state idle --pid SECRET",
            "stintd hook --agent codex --session s1 --state idle --SECRET", "stintd hook --agent SECRET --session s1 --state idle",
            "stintd hook --agent codex --state idle", "stintd hook --agent codex --state idle --stdin",
            "stintd hook --agent codex --state idle --stdin <&-", "echo '[\"SECRET\"]' | stintd hook --agent codex --state idle --stdin",
            "echo 'SECRET{' | stintd hook --agent codex --state idle --stdin", "stintd hook --agent codex --session s1 --state idle --pid 999999999",
            "XDG_STATE_HOME=/dev/null stintd hook --agent codex --session s1 --state idle",
        ):
            with self.subTest(command=command):
                done = self.shell(command, given)
                self.assertEqual((done.returncode, done.stdout), (1, b""))
                self.assertTrue(done.stderr.startswith(b"stintd"), done.stderr)
                self.assertNotIn(b"SECRET", done.stderr)
                self.assertNotIn(b"Traceback", done.stderr)
        self.assertEqual(self.read(), [])

    def test_the_rest_of_the_command_still_works(self):
        self.assertIn(b"stintd ", self.shell("stintd --version").stdout)
        self.assertIn(b"--reason", self.shell("stintd hook --help").stdout)
        self.assertIn(b"hook", self.shell("stintd --help").stdout)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
            cli.main(["hook", "--state", "idle"])
        self.assertEqual(stopped.exception.code, 1)

    def test_input_that_is_too_large_or_never_ends(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        with open(reader, "rb") as stream, mock.patch.object(hook, "INPUT_SECONDS", 0.05):
            with self.assertRaisesRegex(ValueError, "in time"):
                hook._input(stream)
        with tempfile.TemporaryFile() as stream, mock.patch.object(hook, "MAX_INPUT", 10):
            stream.write(b'{"a": 1}  ')
            stream.seek(0)
            self.assertEqual(hook._input(stream), {"a": 1})
            stream.write(b" ")
            stream.seek(0)
            with self.assertRaisesRegex(ValueError, "too large"):
                hook._input(stream)

    def test_input_that_comes_slowly(self):
        """A little at a time, with always something to read."""
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        real = os.read

        def read(descriptor, size):
            piece = real(descriptor, size)
            time.sleep(0.001)
            os.write(writer, b" ")
            return piece

        os.write(writer, b" ")
        with open(reader, "rb") as stream, mock.patch.object(hook, "INPUT_SECONDS", 0.1), mock.patch.object(os, "read", read):
            with within(3), self.assertRaisesRegex(ValueError, "in time"):
                hook._input(stream)

    def test_input_with_a_high_number(self):
        """select() refuses descriptors from 1024."""
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if hard != resource.RLIM_INFINITY and hard < 1100:
            self.skipTest("too few descriptors are allowed")
        resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, 1100), hard))
        self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        with tempfile.TemporaryFile() as low:
            low.write(b"{}")
            low.seek(0)
            with open(fcntl.fcntl(low, fcntl.F_DUPFD_CLOEXEC, 1050), "rb") as stream:
                self.assertEqual(hook._input(stream), {})

    def test_it_starts_without_the_rest_of_stintd(self):
        done = self.shell(f'"{sys.executable}" -X importtime -m stintd hook --agent codex --session s1 --state idle')
        for name in (b"stintd.cli", b"stintd.live", b"sqlite3", b"urllib.request"):
            self.assertNotIn(name, done.stderr)


class Snippets(Shell):
    """What docs/hooks.md tells people to paste."""

    # What each event of an agent must lead to. None is the end.
    STATES = {
        "sessionstart": "idle", "userpromptsubmit": "working", "userpromptsubmitted": "working", "beforeagent": "working",
        "posttooluse": "working", "posttoolusefailure": "working", "aftertool": "working", "pretooluse": "blocked",
        "permissionrequest": "blocked", "notification": "blocked", "stop": "idle", "agentstop": "idle", "afteragent": "idle",
        "interrupt": "idle", "stopfailure": "error", "sessionend": None,
    }

    def setUp(self):
        super().setUp()
        self.text = (ROOT / "docs" / "hooks.md").read_text()

    def commands(self, event, items):
        for item in items:
            if "hooks" in item:
                yield from self.commands(event, item["hooks"])
            else:
                self.assertEqual(item["type"], "command")
                yield event, item.get("command") or item["bash"]

    def test_every_snippet(self):
        found = re.findall(r"^```json (\S+)\n(.*?)^```$", self.text, re.M | re.S)
        self.assertEqual([agent for agent, _ in found], ["codex", "gemini-cli", "copilot-cli", "qwen-code", "claude"])
        for agent, text in found:
            name = "sessionId" if agent == "copilot-cli" else "session_id"
            given = json.dumps({name: f"{agent}-1", "cwd": "/work/demo", "prompt": "SECRET"}).encode()
            for event, items in json.loads(text)["hooks"].items():
                for event, command in self.commands(event, items):
                    with self.subTest(agent=agent, command=command):
                        done = self.shell(command, given)
                        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"", b""))
                        wanted = self.STATES[event.lower()]
                        session = next((s for s in self.read() if s.agent == agent), None)
                        self.assertEqual(session and session.state, wanted)
                        if wanted:
                            self.assertEqual((session.session_id, session.pid, session.cwd), (f"{agent}-1", os.getpid(), "/work/demo"))
                            self.assertEqual(session.reason is not None, wanted == "blocked")
        self.assertNotIn(b"SECRET", self.saved())

    def test_claude_starts_a_session_in_each_way(self):
        """`compact` is not one: it also happens in the middle of a turn."""
        [text] = re.findall(r"^```json claude\n(.*?)^```$", self.text, re.M | re.S)
        [start] = json.loads(text)["hooks"]["SessionStart"]
        self.assertEqual(start["matcher"].split("|"), ["startup", "resume", "clear", "fork"])

    def test_the_wrapper(self):
        script = re.search(r"^```sh\n(.*?)^```$", self.text, re.M | re.S)[1]
        here = "stintd status --json | grep -e '\"state\"' -e '\"reason\"'"
        done = self.shell(re.sub(r"^# \.\.\. .*$", lambda _: here, script, flags=re.M))
        self.assertEqual(done.stderr, b"")
        self.assertEqual(re.findall(r'"state": "(\w+)",\s+"reason": "?(\w+)', done.stdout.decode()), [("working", "null"), ("blocked", "question")])
        self.assertEqual(self.read(), [], "it says when it ends")


if __name__ == "__main__":
    unittest.main()
