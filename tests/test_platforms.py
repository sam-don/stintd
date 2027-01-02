"""What stintd asks of an operating system.

The classes that say so ask the system that runs the tests, about real processes, locks, files, and folders. They
are the same for every system.
"""

import ast
import calendar
import contextlib
import errno
import fcntl
import json
import os
import select
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from contextlib import closing
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
import managing
import test_codex
import test_copilot
import test_live
from stintd import claude_state, doctor, feed, hook, live, otlp_source, platforms, processes, service, watch
from stintd.platforms import Held, linux
from watching import changes

SRC = Path(__file__).resolve().parent.parent / "src"
GONE = 2 ** 22 + 1


def ticks(pid, later):
    fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    return str(int(fields[19]) + later * os.sysconf("SC_CLK_TCK"))


def date(pid, later):
    """In UTC, as "Sat Jan  2 06:12:40 2027"."""
    listed = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], env={"PATH": os.environ["PATH"], "TZ": "UTC", "LC_ALL": "C"},
                            capture_output=True, text=True, check=True).stdout.strip()
    return time.asctime(time.gmtime(calendar.timegm(time.strptime(listed)) + later))


# What Claude Code would write down about a process that started this many seconds later than this one.
# It is not made with start(), because that can have another form. Each system adds its own.
WRITTEN_DOWN = {"linux": ticks, "darwin": date}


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
        written_down = WRITTEN_DOWN[sys.platform]
        self.assertIs(self.system.same_start(program.pid, written_down(program.pid, 0)), True)
        self.assertIs(self.system.same_start(program.pid, written_down(program.pid, 60)), False)
        # None if the system can tell that this is no start at all.
        self.assertFalse(self.system.same_start(program.pid, "made up"))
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
        # Also when the text cannot be read, because it is gone in any case.
        for recorded in (WRITTEN_DOWN[sys.platform](os.getpid(), 0), "made up"):
            self.assertIs(self.system.same_start(pid, recorded), False)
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

    def test_the_name_of_a_program_behind_a_link(self):
        """Linux takes the name of the link, and macOS that of the file."""
        link = self.temp / "made-up-agent"
        link.symlink_to("/bin/bash")
        with subprocess.Popen([link, "-c", "echo; read line"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as program:
            program.stdout.readline()
            self.assertEqual([self.system.named(program.pid, names) for names in (("made-up",), ("x", "made-up-agent"), ("agent", "x"))],
                             [True, True, False])
            program.stdin.close()
        self.assertFalse(self.system.named(program.pid, ("made-up",)))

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

    def test_the_holder_is_another_process(self):
        """This one looks at the file and watches it, which does not make it the holder. Nor does asking change anything."""
        path = self.temp / "a.json"
        path.touch()
        watcher = platforms.watcher()
        self.addCleanup(watcher.close)
        self.assertTrue(watcher.add(self.temp))
        program = child(self, "import fcntl, sys; file = open(sys.argv[1], 'a'); fcntl.flock(file, fcntl.LOCK_EX); "
                              "print(flush=True); sys.stdin.read()", str(path))
        program.stdout.readline()
        for _ in range(2):
            self.assertEqual(self.holder(path), Held(program.pid))
        with path.open() as handle, self.assertRaises(BlockingIOError):
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        program.stdin.close()
        program.wait(10)
        self.assertIsNone(self.system.locks().holder(path))

    def test_who_has_a_database_open(self):
        path = self.temp / "some.db"
        with contextlib.suppress(FileNotFoundError):
            self.assertEqual(self.system.locks().users(path), set())
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("CREATE TABLE t (n)")
            users = next((found for _ in range(10) if (found := self.system.locks().users(path))), None)
            self.assertEqual(users, {os.getpid()})


class Watching(unittest.TestCase):
    """Which files change, asked of the system that runs the tests. Some systems need a moment to notice."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name).resolve()
        self.watcher = platforms.watcher()
        self.addCleanup(self.watcher.close)

    def until(self, told):
        return changes(self.watcher, told)

    def test_a_file_that_is_made_grows_or_is_replaced(self):
        path, new = self.top / "log.jsonl", self.top / "log.new"
        self.assertTrue(self.watcher.add(self.top))
        self.assertEqual(self.watcher.read(), (set(), False))
        for change in (lambda: path.write_text("one\n"), lambda: new.write_text("two\n"), lambda: os.replace(new, path)):
            change()
            about = new if new.exists() else path
            changed, look_again = self.until(lambda changed, _: about in changed)
            self.assertLessEqual(changed, {path, new})
            self.assertFalse(look_again)
        with path.open("a") as handle:
            # It stays open, as in an agent.
            for line in ("three\n", "four\n"):
                handle.write(line)
                handle.flush()
                self.assertEqual(self.until(lambda changed, _: path in changed), ({path}, False))

    def test_folders_below(self):
        for name in ("old", "no"):
            (self.top / name / "deep").mkdir(parents=True)
        self.assertTrue(self.watcher.add_tree(self.top, lambda path: path.name != "no"))
        (self.top / "no" / "deep" / "hidden").touch()
        (self.top / "no" / "hidden").touch()
        (self.top / "old" / "deep" / "seen").touch()
        seen = self.top / "old" / "deep" / "seen"
        self.assertEqual(self.until(lambda changed, _: seen in changed), ({seen}, False))

    def test_a_new_folder_that_is_wanted(self):
        """A file can be in it before it is watched, so everything must be looked at again."""
        self.assertTrue(self.watcher.add_tree(self.top, lambda path: path.name != "no"))
        made = self.top / "new" / "deep"
        made.mkdir(parents=True)
        self.until(lambda _, look_again: look_again)
        (made / "a").touch()
        self.until(lambda changed, _: made / "a" in changed)
        # It can go and come back.
        shutil.rmtree(self.top / "new")
        made.mkdir(parents=True)
        self.until(lambda _, look_again: look_again)
        (made / "b").touch()
        self.until(lambda changed, _: made / "b" in changed)

    def test_a_new_folder_that_is_not_wanted(self):
        self.assertTrue(self.watcher.add_tree(self.top, lambda path: path.name != "no"))
        (self.top / "no").mkdir()
        (self.top / "no" / "hidden").touch()
        (self.top / "seen").touch()
        self.assertEqual(self.until(lambda changed, _: self.top / "seen" in changed), ({self.top / "seen"}, False))

    def test_a_folder_that_is_watched_alone(self):
        """Nobody chose what to follow below it, so its new folders are told and not followed."""
        alone, below = self.top / "alone", self.top / "alone" / "below"
        alone.mkdir()
        self.assertTrue(self.watcher.add(alone))
        below.mkdir()
        self.assertEqual(self.until(lambda changed, _: below in changed), ({below}, False))
        (below / "hidden").touch()
        (alone / "seen").touch()
        self.assertEqual(self.until(lambda changed, _: alone / "seen" in changed), ({alone / "seen"}, False))
        shutil.rmtree(alone)
        self.until(lambda changed, _: alone in changed)
        # It can come back.
        alone.mkdir()
        self.assertTrue(self.watcher.add(alone))
        (alone / "seen").touch()
        self.until(lambda changed, _: alone / "seen" in changed)

    def test_a_folder_that_is_removed(self):
        for name in ("out/kept/deep", "out/gone", "other"):
            (self.top / name).mkdir(parents=True)
        self.assertTrue(self.watcher.add_tree(self.top, lambda path: True))
        self.watcher.remove([self.top / "out"], keep=[self.top / "out" / "kept"])
        seen = {self.top / name / "seen" for name in ("out/kept", "out/kept/deep", "other")}
        for path in (self.top / "out" / "hidden", self.top / "out" / "gone" / "hidden", *seen):
            path.touch()
        self.assertEqual(self.until(lambda changed, _: seen <= changed), (seen, False))

    def test_what_cannot_be_watched(self):
        (self.top / "file").touch()
        for name in ("missing", "file"):
            self.assertFalse(self.watcher.add(self.top / name))
            self.assertFalse(self.watcher.add_tree(self.top / name, lambda path: True))

    @unittest.skipUnless(sys.platform == "linux", "the queue of inotify")
    def test_too_many_changes_at_once(self):
        most = int(Path("/proc/sys/fs/inotify/max_queued_events").read_text())
        if most > 200_000:
            self.skipTest("its queue is very long here")
        self.assertTrue(self.watcher.add(self.top))
        with (self.top / "a").open("wb", 0) as one, (self.top / "b").open("wb", 0) as two:
            # The same change twice in a row is told once, so take turns.
            for _ in range(most // 2 + 1):
                one.write(b"x"), two.write(b"x")
        self.assertEqual(self.watcher.read(), ({self.top / "a", self.top / "b"}, True))


class Ending(unittest.TestCase):
    """When a process ends, asked of the system that runs the tests."""

    def setUp(self):
        self.exits = platforms.exits()
        self.addCleanup(self.exits.close)

    def ready(self, seconds=10):
        return bool(select.select([self.exits], [], [], seconds)[0])

    def ended(self):
        """The processes that are told next."""
        deadline = time.monotonic() + 10
        while self.ready(max(0, deadline - time.monotonic())):
            if found := self.exits.read():
                return found
        self.fail("no process has ended")

    def end(self, program):
        program.stdin.close()
        program.wait(10)

    def test_each_is_told_once(self):
        one, two = child(self), child(self)
        self.assertTrue(self.exits.follow({one.pid, two.pid}))
        began = time.monotonic()
        self.assertEqual(self.exits.read(), set())
        self.assertLess(time.monotonic() - began, 0.5, "it does not wait")
        self.end(one)
        self.assertEqual(self.ended(), {one.pid})
        self.assertEqual(self.exits.read(), set())
        self.assertFalse(self.ready(0.05))
        self.end(two)
        self.assertEqual(self.ended(), {two.pid})

    def test_only_those_that_were_named_last(self):
        one, two, three = child(self), child(self), child(self)
        self.assertTrue(self.exits.follow({one.pid, two.pid}))
        self.assertTrue(self.exits.follow({two.pid, three.pid}))
        for program in (one, two, three):
            self.end(program)
        found = self.ended()
        while found != {two.pid, three.pid}:
            self.assertLess(found, {two.pid, three.pid})
            found |= self.ended()

    def test_a_process_that_is_no_child(self):
        """No agent is a child of stintd."""
        program = child(self, "import subprocess, sys; "
                              "other = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], "
                              "stdin=subprocess.PIPE); "
                              "print(other.pid, flush=True); input(); other.communicate(); input()")
        other = int(program.stdout.readline())
        self.assertTrue(self.exits.follow({other}))
        self.assertEqual(self.exits.read(), set())
        program.stdin.write(b"\n")
        program.stdin.flush()
        self.assertEqual(self.ended(), {other})
        program.stdin.write(b"\n")

    def test_one_that_is_gone_already(self):
        program = child(self)
        # Many, so that the one that runs is not the first.
        pids = {program.pid, *range(GONE, GONE + 64)}
        for _ in range(2):
            self.assertFalse(self.exits.follow(pids))
        self.end(program)
        self.assertEqual(self.ended(), {program.pid})

    def test_one_whose_parent_has_not_asked_for_it(self):
        program = subprocess.Popen([sys.executable, "-c", ""], stdout=subprocess.PIPE)
        with program:
            program.stdout.read()
            # A system can say so at once, or as for one that ends later.
            if self.exits.follow({program.pid}):
                self.assertEqual(self.ended(), {program.pid})


@unittest.skipUnless(sys.platform == "linux", "epoll")
class NoRoomInEpoll(unittest.TestCase):
    """Linux limits how much one user can wait for, in fs.epoll.max_user_watches."""

    def test_it_is_tried_again_and_nothing_is_left_open(self):
        class Limited:
            """An epoll that says for each of the next calls whether there is room."""

            def __init__(self):
                self.real, self.room = real(), []

            def register(self, *arguments):
                if not self.room.pop(0):
                    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                self.real.register(*arguments)

            def __getattr__(self, name):
                return getattr(self.real, name)

        real = select.epoll
        programs = [child(self), child(self)]
        pids = {program.pid for program in programs}
        before = len(os.listdir("/dev/fd"))
        with mock.patch.object(linux.select, "epoll", Limited):
            exits = platforms.exits()
        try:
            for room, followed in (([False, False], 0), ([False, True], 1), ([False], 1)):
                exits.epoll.room = room
                self.assertFalse(exits.follow(pids))
                # One for the epoll, and one for each process that is followed.
                self.assertEqual(len(os.listdir("/dev/fd")), before + 1 + followed)
            exits.epoll.room = [True]
            self.assertTrue(exits.follow(pids))
            for program in programs:
                program.kill()
                program.wait(10)
            self.assertEqual(exits.read(), pids)
            exits.epoll.room = [True, False]
            self.assertFalse(exits.follow({os.getpid(), os.getppid()}))
        finally:
            exits.close()
        self.assertEqual(len(os.listdir("/dev/fd")), before)


class Waking(unittest.TestCase):
    def test_neither_end_blocks_or_is_passed_on(self):
        wake, waker = platforms.wake_pipe()
        try:
            # First, or the rest would wait forever.
            self.assertEqual([os.get_blocking(end) for end in (wake, waker)], [False, False])
            self.assertRaises(BlockingIOError, os.read, wake, 1)
            os.write(waker, b"!")
            self.assertTrue(select.select([wake], [], [], 5)[0])
            self.assertEqual(os.read(wake, 9), b"!")
            with self.assertRaises(BlockingIOError):
                while True:
                    os.write(waker, b"!" * 4096)
            self.assertEqual([os.get_inheritable(end) for end in (wake, waker)], [False, False])
        finally:
            os.close(wake), os.close(waker)

    def test_no_descriptor_is_left(self):
        """The log says why, so that someone can raise the limit."""
        code = ("import errno, resource; from stintd import platforms\n"
                "for make in (platforms.watcher, platforms.exits): make().close()\n"
                "resource.setrlimit(resource.RLIMIT_NOFILE, (3, 3))\n"
                "for make in (platforms.watcher, platforms.exits):\n"
                "    try: make()\n"
                "    except OSError as error: print(errno.errorcode.get(error.errno))\n")
        done = subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(SRC)},
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((done.stdout, done.stderr), ("EMFILE\n" * 2, ""))

    def test_closing_gives_every_descriptor_back(self):
        """The service runs for weeks, and a bar can come and go."""
        program = child(self)
        before = len(os.listdir("/dev/fd"))
        with tempfile.TemporaryDirectory() as temp:
            watcher, exits = platforms.watcher(), platforms.exits()
            self.assertTrue(watcher.add(temp))
            self.assertTrue(exits.follow({os.getpid(), program.pid}))
            self.assertTrue(exits.follow({os.getpid()}))
            for waited in (watcher, exits):
                self.assertFalse(os.get_inheritable(waited.fileno()))
                waited.close()
        self.assertEqual(len(os.listdir("/dev/fd")), before)


class Folders(unittest.TestCase):
    """Where stintd keeps its own files, asked of the system that runs the tests."""

    HOME = {"HOME": "/home/me"}

    def test_in_the_home_folder(self):
        config, state = platforms.config_dir(self.HOME), platforms.state_dir(self.HOME)
        for folder in (config, state):
            self.assertTrue(folder.is_relative_to("/home/me"), folder)
            self.assertIn("stintd", folder.parts)
        # The service watches the settings, and would wake up for its own database.
        self.assertNotEqual(config, state)

    def test_the_user_can_move_them(self):
        for ask, name in ((platforms.config_dir, "XDG_CONFIG_HOME"), (platforms.state_dir, "XDG_STATE_HOME")):
            self.assertEqual(ask({**self.HOME, name: "/data"}), Path("/data/stintd"))
            # An empty one counts as not set.
            self.assertEqual(ask({**self.HOME, name: ""}), ask(self.HOME))
        self.assertEqual(platforms.runtime_dir({**self.HOME, "XDG_RUNTIME_DIR": "/run/me"}), Path("/run/me"))

    def test_a_relative_path_is_used_as_it_is(self):
        """The same on every system. See decision 23."""
        environ = {**self.HOME, "XDG_CONFIG_HOME": "c", "XDG_STATE_HOME": "s", "XDG_RUNTIME_DIR": "r"}
        self.assertEqual([ask(environ) for ask in (platforms.config_dir, platforms.state_dir, platforms.runtime_dir)],
                         [Path("c/stintd"), Path("s/stintd"), Path("r")])

    def test_the_variables_of_this_process_are_the_default(self):
        names = ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR")
        with mock.patch.dict(os.environ, {name: f"/{name}" for name in names}):
            self.assertEqual([platforms.config_dir(), platforms.state_dir(), platforms.runtime_dir()],
                             [Path("/XDG_CONFIG_HOME/stintd"), Path("/XDG_STATE_HOME/stintd"), Path("/XDG_RUNTIME_DIR")])

    def test_everything_that_is_saved_is_in_one_folder(self):
        for environ in (self.HOME, {**self.HOME, "XDG_STATE_HOME": "/data"}):
            for folder in (hook.live_dir(environ), otlp_source.spool_dir(environ)):
                self.assertEqual(folder.parent, platforms.state_dir(environ))

    @unittest.skipUnless(sys.platform == "linux", "where they are on Linux")
    def test_on_linux(self):
        """Anyone's settings and history are there already, so these never change."""
        self.assertEqual(platforms.config_dir(self.HOME), Path("/home/me/.config/stintd"))
        self.assertEqual(platforms.state_dir(self.HOME), Path("/home/me/.local/state/stintd"))
        for environ in (self.HOME, {**self.HOME, "XDG_RUNTIME_DIR": ""}):
            self.assertIsNone(platforms.runtime_dir(environ))
        self.assertEqual(feed.socket_path({"XDG_RUNTIME_DIR": "/run/user/1000"}), Path("/run/user/1000/stintd.sock"))
        # Without HOME, the system knows where it is.
        with mock.patch.dict(os.environ):
            del os.environ["HOME"]
            home = Path.home()
            self.assertEqual(platforms.config_dir({}), home / ".config" / "stintd")
            self.assertEqual(platforms.state_dir({}), home / ".local" / "state" / "stintd")

    @unittest.skipUnless(sys.platform == "darwin", "where they are on macOS")
    def test_on_macos(self):
        """See docs/decisions/0023-where-stintd-lives-on-macos.md. These never change either."""
        usual = Path("/home/me/Library/Application Support/stintd")
        self.assertEqual(platforms.config_dir(self.HOME), usual)
        self.assertEqual(platforms.state_dir(self.HOME), usual / "state")
        for environ in (self.HOME, {**self.HOME, "XDG_RUNTIME_DIR": ""}):
            self.assertEqual(feed.socket_path(environ), usual / "state" / "run" / "stintd.sock")


@managing.needs_a_real_one
class Service(unittest.TestCase):
    """The service manager of the system that runs the tests, with a made-up program in place of its tool."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.tools = managing.tool(self, self.home)
        # What a shell has that matters to stintd. The name of a folder can have anything in it.
        self.given = {"CODEX_HOME": '/a "b"/50%/$x/\\e', "XDG_STATE_HOME": str(self.home / "state")}
        patch = mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": str(self.tools), "OTHER": "x", **self.given}, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.manager = platforms.service_manager()

    def files(self):
        return {path for path in self.home.rglob("*") if not path.is_dir() and path.parent != self.tools}

    def test_it_is_installed_and_removed(self):
        self.assertIsInstance(self.manager, platforms.ServiceManager)
        self.assertTrue(self.manager.available())
        self.assertFalse(self.manager.installed())
        self.assertEqual(self.manager.environment(), {})
        self.assertIn("not installed", self.manager.remove())
        self.assertFalse((self.tools / "calls").exists())
        # Twice, as after an update.
        for _ in range(2):
            self.assertIn(self.manager.log_hint(), self.manager.install())
            self.assertTrue(self.manager.installed())
            self.assertEqual(self.manager.environment(), self.given)
        self.assertTrue(platforms.service_manager().installed())
        self.assertIn("removed", self.manager.remove())
        self.assertFalse(self.manager.installed())
        self.assertEqual(self.manager.environment(), {})
        self.assertEqual(self.files(), set())

    def test_an_install_that_fails(self):
        managing.fail(self.tools)
        with self.assertRaisesRegex(RuntimeError, "made-up failure"):
            self.manager.install()
        self.manager.forget_failed_install()
        self.assertFalse(self.manager.installed())
        self.assertEqual(self.files(), set())
        # Also when there is nothing to forget.
        self.manager.forget_failed_install()

    def test_a_computer_without_it(self):
        for path in self.tools.iterdir():
            if path.name != "stintd":
                path.unlink()
        self.assertFalse(self.manager.available())
        with self.assertRaisesRegex(RuntimeError, f"{self.manager.name} is not available, so use `stintd run` instead"):
            self.manager.install()

    def test_doctor_says_how_to_see_the_log(self):
        check = doctor.check_service(self.home / "state", True)
        self.assertEqual((check.status, check.hint), ("fail", f"See why with `{self.manager.log_hint()}`."))


class LiveViewFolder(unittest.TestCase):
    """The service opens the socket where the system says, and makes the folder only if that says so."""

    def setUp(self):
        # Not in the usual folder for temporary files, whose name is long on macOS.
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        for patch in (mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True),
                      mock.patch.object(service, "log", lambda message: self.logged.append(message))):
            patch.start()
            self.addCleanup(patch.stop)
        self.logged = []

    def start(self):
        view = service.start_feed(self.home, [])
        if view:
            self.addCleanup(view.stop)
        return view

    def check_it_works(self, folder):
        self.assertTrue(self.start(), self.logged)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        link = watch.open_feed()
        self.assertIsNotNone(link)
        link.close()

    def test_without_a_variable(self):
        folder = platforms.runtime_dir()
        if folder is None:
            self.assertIsNone(self.start())
            self.assertEqual(self.logged, ["live view: off, because XDG_RUNTIME_DIR is not set"])
        else:
            # `stintd watch` asks where it is too, and changes nothing.
            self.assertFalse(folder.exists())
            self.check_it_works(folder)

    def test_a_system_where_stintd_makes_the_folder(self):
        """As on macOS. Only the two functions of the system differ."""
        folder = self.home / "state" / "run"
        with mock.patch.object(platforms, "runtime_dir", lambda environ=None: folder), \
                mock.patch.object(platforms, "make_runtime_dir", lambda: folder.mkdir(parents=True, mode=0o700)):
            self.check_it_works(folder)

    def test_the_folder_cannot_be_made(self):
        os.environ["XDG_RUNTIME_DIR"] = str(self.home)
        with mock.patch.object(platforms, "make_runtime_dir", side_effect=PermissionError(errno.EACCES, "made up")):
            self.assertIsNone(self.start())
        self.assertRegex(self.logged[-1], "^live view: off: .*made up")

    def test_a_name_that_is_too_long(self):
        """A socket takes 107 bytes on Linux, and 103 on macOS."""
        most = {"linux": 107, "darwin": 103}[sys.platform]
        for length in (most, most + 1):
            folder = self.home / ("x" * (length - len(os.fsencode(self.home / "x" / feed.NAME)) + 1))
            folder.mkdir()
            os.environ["XDG_RUNTIME_DIR"] = str(folder)
            self.assertEqual(len(os.fsencode(feed.socket_path())), length)
            self.assertEqual(self.start() is not None, length == most, self.logged)
        self.assertRegex(self.logged[-1], "^live view: off: .*too long")

    def test_the_folder_of_the_user_is_not_made(self):
        """On every system, a folder that the user names is there already, or the name is wrong."""
        os.environ["XDG_RUNTIME_DIR"] = str(self.home / "missing")
        self.assertIsNone(self.start())
        self.assertRegex(self.logged[-1], "^live view: off: .*No such file")
        self.assertFalse((self.home / "missing").exists())


class OnePlace(unittest.TestCase):
    """What only one system has is used only in its own modules. See docs/decisions/0022-one-platform-layer.md."""

    SYSTEM = {"platforms/linux.py", "platforms/macos.py", "systemd.py"}
    WORDS = ("/proc", "pidfd", "inotify", "epoll", "pipe2", "CLOCK_BOOTTIME", "systemctl", "journalctl", "systemd",
             "libproc", "proc_pid", "sysctl", "kqueue", "F_GETLK", "O_EVTONLY", "platforms.linux", "platforms.macos", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR")
    # How often each is used.
    ALLOWED = {
        # For this system, and for a path in place of `proc`.
        "platforms/__init__.py": {"platforms.linux": 2, "platforms.macos": 1},
        # What the user can set for the service, by name.
        "installing.py": {"XDG_CONFIG_HOME": 1, "XDG_STATE_HOME": 1},
        # Says why there is no live view.
        "service.py": {"XDG_RUNTIME_DIR": 1},
        # The folders of other programs.
        "source.py": {"XDG_CONFIG_HOME": 1}, "live.py": {"XDG_STATE_HOME": 1}, "herdr.py": {"XDG_STATE_HOME": 1},
    }

    def used(self, text):
        """{word: how often the code has it} in names, strings, and imports. Comments and docstrings can say anything."""
        tree, found = ast.parse(text), Counter()
        explained = {id(node.body[0].value) for node in ast.walk(tree)
                     if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                     and node.body and isinstance(node.body[0], ast.Expr)}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                said = " ".join([node.module or "", *(f"{node.module}.{name.name}" for name in node.names)])
            elif isinstance(node, ast.Import):
                said = " ".join(name.name for name in node.names)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in explained:
                said = node.value
            else:
                said = {ast.Name: "id", ast.Attribute: "attr"}.get(type(node))
                said = getattr(node, said) if said else ""
            found.update(word for word in self.WORDS if word in said)
        return dict(found)

    def test_nothing_else_asks_one_system(self):
        top = SRC / "stintd"
        names = {path.relative_to(top).as_posix(): path for path in top.rglob("*.py")}
        found = {name: self.used(path.read_text(encoding="utf-8")) for name, path in names.items() if name not in self.SYSTEM}
        self.assertEqual({name: words for name, words in found.items() if words}, self.ALLOWED, "ask stintd.platforms instead")

    def test_what_counts(self):
        for text, words in (
                ("# /proc\ndef f():\n    'Not inotify.'\n    return 1", {}),
                ("os.pipe2(0)", {"pipe2": 1}), ("open(f'/proc/{pid}')", {"/proc": 1}),
                ("a['XDG_STATE_HOME'], b['XDG_STATE_HOME']", {"XDG_STATE_HOME": 2}),
                ("from stintd.platforms import linux", {"platforms.linux": 1}),
                ("from stintd.platforms.linux import PROC", {"platforms.linux": 1}),
                ("import stintd.platforms.linux", {"platforms.linux": 1}),
                ("from stintd import systemd", {"systemd": 1}), ("from os import pidfd_open", {"pidfd": 1})):
            self.assertEqual(self.used(text), words, text)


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

    def test_only_this_system_is_loaded(self):
        """`stintd hook` runs before and after every tool. ctypes takes longer to load than the rest of a module."""
        code = ("import sys; from stintd import hook, platforms; platforms.uptime_ns()\n"
                "print([name for name in ('linux', 'macos') if f'stintd.platforms.{name}' in sys.modules], 'ctypes' in sys.modules)")
        done = subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(SRC)},
                              capture_output=True, text=True, timeout=60)
        mine = {"linux": "linux", "darwin": "macos"}[sys.platform]
        self.assertEqual((done.stdout, done.stderr), (f"['{mine}'] False\n", ""))

    def test_another_system_fails_when_it_is_asked(self):
        """And not before, because most of stintd does not need this."""
        code = ("import sys; sys.platform = 'plan9'; from stintd import cli, live, platforms, processes\n"
                "for ask in (lambda: processes.process_start(1), platforms.uptime_ns, platforms.processes().locks,\n"
                "            platforms.watcher, platforms.exits, platforms.config_dir, platforms.state_dir,\n"
                "            platforms.runtime_dir, platforms.make_runtime_dir, platforms.service_manager):\n"
                "    try: ask()\n"
                "    except OSError as error: print(error)\n")
        done = subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(SRC)},
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((done.stdout, done.stderr), ("stintd does not support this on plan9 yet\n" * 10, ""))

    def test_a_hook_says_that_it_cannot_save(self):
        code = "import sys; sys.platform = 'plan9'; from stintd import hook; sys.exit(hook.main(sys.argv[1:]))"
        for options, status, error in (
                (["--help"], 0, ""),
                (["--agent", "codex", "--session", "s1", "--state", "idle"], 1,
                 "stintd: hook: cannot save: stintd does not support this on plan9 yet\n")):
            done = subprocess.run([sys.executable, "-c", code, *options], env={**os.environ, "PYTHONPATH": str(SRC)},
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual((done.returncode, done.stderr), (status, error))
            self.assertEqual("usage:" in done.stdout, status == 0)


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

    def test_a_holder_that_is_no_process_here(self):
        with tempfile.NamedTemporaryFile() as file:
            inode = os.stat(file.name).st_ino
            # An agent can be process 1 in a container.
            for pid, holder in ((1, 1), (0, None), (-1, None)):
                locks = linux.LinuxLocks(f"1: FLOCK  ADVISORY  WRITE {pid} 00:21:{inode} 0 EOF\n")
                self.assertEqual(locks.holder(file.name), Held(holder))


class AnotherForm(linux.LinuxProcesses):
    """A system where an agent writes down a start in another form than start() has, as on macOS."""

    def start(self, pid):
        return None if super().start(pid) is None else "another form"

    def same_start(self, pid, recorded):
        if self.start(pid) is None:
            return False
        return None if recorded == "made up" else recorded == "Sat Jan  2 06:12:40 2027"


class WhatClaudeWroteDown(unittest.TestCase):
    def test_a_start_in_another_form(self):
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "7").mkdir()
            (Path(temp) / "7" / "stat").write_text(f"7 (made up) S {'1 ' * 18}123 0\n")
            path = Path(temp) / "7.json"
            for recorded, shown in (("Sat Jan  2 06:12:40 2027", True), ("Sat Jan  2 06:12:41 2027", False),
                                    ("another form", False), ("made up", False), (None, True)):
                path.write_text(json.dumps({"sessionId": "s1", "status": "busy", "procStart": recorded}))
                session = claude_state.read_session(path, AnotherForm(temp))
                self.assertEqual(session is not None, shown, recorded)


class HeldByNobodyKnowsWhom(linux.LinuxProcesses):
    """A system that says that a file is locked, and not by whom. It knows that only for the processes in `known`."""

    def __init__(self, folder, known=()):
        super().__init__(folder)
        self.known = known

    def locks(self):
        locks = super().locks()
        found = locks.holder
        locks.holder = lambda path: (held := found(path)) and (held if held.pid in self.known else Held(None))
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

    def found(self, read, case, *known):
        return [(s.state, s.pid) for s in read(case.home, HeldByNobodyKnowsWhom(case.proc, known))]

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

    def test_codex_before_a_thread_has_a_file(self):
        """Two programs that are not known are not one program that has both threads."""
        with self.made_up(test_codex.State) as case:
            case.open(case.rollout)
            case.open(case.thread(2), pid=200)
            case.rollout.write()
            self.assertEqual(self.found(live.codex, case, 100, 200), [("idle", 100), ("idle", 200)])
            self.assertEqual(self.found(live.codex, case), [("idle", None), ("idle", None)])
            self.assertEqual(self.found(live.codex, case, 100), [("idle", 100), ("idle", None)])

    def test_copilot_in_two_programs(self):
        """A turn from before the known one started can be a turn of the other."""
        with self.made_up(test_copilot.State) as case:
            case.open(case.log)
            case.open(case.log, pid=200, started=60)
            case.log.asks(5, "turn-a", "Go")
            case.log.write()
            self.assertEqual(self.found(live.copilot, case, 100, 200), [("working", None)])
            self.assertEqual(self.found(live.copilot, case, 200), [("unknown", None)])
            # This one started before the turn, so it still runs, whoever the other is.
            self.assertEqual(self.found(live.copilot, case, 100), [("working", None)])

    def test_copilot(self):
        with self.made_up(test_copilot.State) as case:
            case.open(case.log)
            case.log.write()
            self.assertEqual(self.found(live.copilot, case), [("idle", None)])
            case.log.asks(5, "turn-a", "Go")
            case.log.write()
            self.assertEqual(self.found(live.copilot, case), [("unknown", None)])

