"""What stintd asks of an operating system.

Interface asks the system that runs the tests, about real processes and locks, and is the same for every system.
"""

import contextlib
import fcntl
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

import isolated  # noqa: F401
import test_codex
import test_copilot
import test_live
from stintd import live, platforms, processes
from stintd.platforms import Held, linux

SRC = Path(__file__).resolve().parent.parent / "src"
GONE = 2 ** 22 + 1


def child(test, code="import sys; sys.stdin.read()", *arguments, **variables):
    """A Python program that runs until the test ends."""
    started = subprocess.Popen([sys.executable, "-c", f"print('ready', flush=True); {code}", *arguments],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={**os.environ, **variables})

    def stop():
        started.stdin.close()
        started.wait(10)
        started.stdout.close()

    test.addCleanup(stop)
    started.stdout.readline()
    return started


class Interface(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.system = platforms.processes()

    def holder(self, path):
        """Who holds a lock that is held. Linux can leave one out while other programs lock files, see issue 69."""
        return next((held for _ in range(10) if (held := self.system.locks().holder(path))), None)

    def test_a_process_that_runs(self):
        before = time.time()
        program = child(self)
        start = self.system.start(program.pid)
        self.assertIsInstance(start, str)
        self.assertEqual(self.system.start(program.pid), start)
        self.assertTrue(self.system.same_start(program.pid, start))
        self.assertFalse(self.system.same_start(program.pid, f"{start}0"))
        # Linux says when the computer started in whole seconds.
        self.assertAlmostEqual(self.system.started_ms(program.pid) / 1000, before, delta=3)
        self.assertEqual(self.system.parents()[program.pid], os.getpid())
        self.assertIn("python", self.system.command(program.pid).lower())

    def test_a_process_that_has_ended(self):
        program = subprocess.Popen([sys.executable, "-c", ""], stdout=subprocess.PIPE)
        with program:
            # It closes this at its end, and is not gone before its parent asks for it.
            program.stdout.read()
            deadline = time.monotonic() + 10
            while self.system.start(program.pid) is not None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIsNone(self.system.start(program.pid))
            self.assertEqual(self.system.started_ms(program.pid), 0)
        self.gone(program.pid)

    def test_a_process_that_never_was(self):
        self.gone(GONE)

    def gone(self, pid):
        self.assertIsNone(self.system.start(pid))
        self.assertFalse(self.system.same_start(pid, "1"))
        self.assertEqual(self.system.started_ms(pid), 0)
        self.assertNotIn(pid, self.system.parents())
        self.assertEqual(self.system.command(pid), "")
        self.assertEqual(self.system.arguments(pid), [])
        self.assertIsNone(self.system.environment(pid))
        self.assertEqual(self.system.open_files(pid), [])

    def test_what_a_process_was_started_with(self):
        program = child(self, "import sys; sys.stdin.read()", "two words", "", "last", MADE_UP="a=b c")
        self.assertEqual(self.system.arguments(program.pid)[-3:], ["two words", "", "last"])
        self.assertEqual(self.system.environment(program.pid)["MADE_UP"], "a=b c")

    def test_open_files(self):
        path = self.temp / "a file"
        self.assertNotIn(str(path), self.system.open_files(os.getpid()))
        with path.open("w"):
            self.assertIn(str(path), self.system.open_files(os.getpid()))

    def test_the_boot_and_its_time(self):
        self.assertTrue(self.system.boot_id())
        self.assertEqual(self.system.boot_id(), platforms.processes().boot_id())
        first = platforms.uptime_ns()
        self.assertGreater(first, 0)
        time.sleep(0.01)
        self.assertGreaterEqual(platforms.uptime_ns() - first, 10_000_000)

    def test_who_holds_a_lock(self):
        for kind in (fcntl.LOCK_EX, fcntl.LOCK_SH):
            path = self.temp / f"{kind}.lock"
            with path.open("w") as handle:
                self.assertIsNone(self.system.locks().holder(path))
                fcntl.flock(handle, kind)
                self.assertEqual(self.holder(path), Held(os.getpid()))
            self.assertIsNone(self.system.locks().holder(path))
        self.assertIsNone(self.system.locks().holder(self.temp / "missing.lock"))

    def test_who_has_a_database_open(self):
        path = self.temp / "some.db"
        with self.assertRaises(FileNotFoundError):
            self.system.locks().users(path)
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("CREATE TABLE t (n)")
            users = next((found for _ in range(10) if (found := self.system.locks().users(path))), None)
            self.assertEqual(users, {os.getpid()})


class WhatProcStandsFor(unittest.TestCase):
    def test_a_path_is_a_folder_like_proc(self):
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "7").mkdir()
            (Path(temp) / "7" / "comm").write_text("made up\n")
            for proc in (temp, Path(temp), platforms.processes(temp)):
                self.assertEqual(processes.command(7, proc), "made up")
                self.assertEqual(processes.command(8, proc), "")

    def test_a_line_about_a_process_that_was_cut_off(self):
        """The start is the 20th field after the name."""
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "7").mkdir()
            for fields, start in ((20, "123"), (19, None)):
                line = " ".join(["S", "1", *["0"] * 17, "123"][:fields])
                (Path(temp) / "7" / "stat").write_text(f"7 (made up) {line}\n")
                self.assertEqual(processes.process_start(7, temp), start)

    def test_the_system_is_the_default(self):
        self.assertEqual(processes.process_start(os.getpid()), platforms.processes().start(os.getpid()))
        self.assertEqual(processes.process_start(os.getpid(), processes.PROC), platforms.processes().start(os.getpid()))

    def test_another_system_fails_when_it_is_asked(self):
        """And not before, because most of stintd does not need this."""
        code = ("import sys; sys.platform = 'plan9'; from stintd import cli, live, platforms, processes\n"
                "for ask in (lambda: processes.process_start(1), platforms.uptime_ns, platforms.processes().locks):\n"
                "    try: ask()\n"
                "    except OSError as error: print(error)\n")
        done = subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(SRC)},
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((done.stdout, done.stderr), ("stintd does not support this on plan9 yet\n" * 3, ""))


class LinuxLocks(unittest.TestCase):
    def test_each_kind_of_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            path, index = Path(temp) / "some.db", Path(temp) / "some.db-shm"
            path.touch(), index.touch()
            held, used = path.stat().st_ino, index.stat().st_ino
            locks = linux.LinuxLocks(
                f"1: POSIX  ADVISORY  WRITE 5 00:21:{held} 0 EOF\n"
                f"2: -> FLOCK  ADVISORY  WRITE 6 00:21:{held} 0 EOF\n"
                f"3: FLOCK  ADVISORY  WRITE 7 00:21:{held} 0 EOF\n"
                f"4: POSIX  ADVISORY  READ 8 00:21:{used} 128 128\n"
                f"5: POSIX  ADVISORY  READ 9 00:21:{used} 124 124\n"
                f"6: OFDLCK ADVISORY  READ -1 00:21:{used} 128 128\n"
                "something else\n")
            self.assertEqual(locks.holder(path), Held(7))
            self.assertIsNone(locks.holder(index))
            self.assertEqual(locks.users(path), {8})


class HeldByNobodyKnowsWhom(linux.LinuxProcesses):
    """A system that says that a file is locked, and not by whom."""

    def locks(self):
        locks = super().locks()
        found = locks.holder
        locks.holder = lambda path: found(path) and Held(None)
        return locks

    def start(self, pid):
        if pid is None:
            raise AssertionError("asked about no process")
        return super().start(pid)

    def arguments(self, pid):
        if pid is None:
            raise AssertionError("asked about no process")
        return super().arguments(pid)


class AnUnknownHolder(unittest.TestCase):
    """The session is open, so it is listed, without a process."""

    @contextlib.contextmanager
    def made_up(self, kind):
        case = kind()
        case.setUp()
        try:
            yield case
        finally:
            case.doCleanups()

    def found(self, read, case):
        return [(s.state, s.pid) for s in read(case.home, HeldByNobodyKnowsWhom(case.proc))]

    def test_antigravity(self):
        with self.made_up(test_live.Antigravity) as case:
            self.assertEqual(self.found(live.antigravity, case), [])
            case.hold(case.lock)
            self.assertEqual(self.found(live.antigravity, case), [("idle", None)])

    def test_grok(self):
        with self.made_up(test_live.Grok) as case:
            self.assertEqual(self.found(live.grok, case), [])
            case.hold(case.lock)
            self.assertEqual(self.found(live.grok, case), [("idle", None)])

    def test_codex(self):
        """Whether its turn was cut off depends on when the process started, so that is unknown too."""
        with self.made_up(test_codex.State) as case:
            case.open(case.rollout)
            case.rollout.write()
            self.assertEqual(self.found(live.codex, case), [("idle", None)])
            case.rollout.begin(5, "turn-1", "Go")
            case.rollout.write()
            self.assertEqual(self.found(live.codex, case), [("unknown", None)])
            case.rollout.end(6)
            case.rollout.write()
            self.assertEqual(self.found(live.codex, case), [("idle", None)])

    def test_copilot(self):
        with self.made_up(test_copilot.State) as case:
            case.open(case.log)
            case.log.write()
            self.assertEqual(self.found(live.copilot, case), [("idle", None)])
            case.log.asks(5, "turn-a", "Go")
            case.log.write()
            self.assertEqual(self.found(live.copilot, case), [("unknown", None)])

