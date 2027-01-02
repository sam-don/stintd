"""What only macOS does. The same questions for every system are in test_platforms.py.

Most of this needs a Mac. There, the answers are compared with those of ps and lsof.
"""

import contextlib
import os
import resource
import select
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import isolated  # noqa: F401
from stintd import platforms
from stintd.platforms import Held, macos
from test_platforms import SRC, child
from watching import changes

ON_A_MAC = unittest.skipUnless(sys.platform == "darwin", "asks macOS")
# The form of KERN_PROCARGS2, after the number of arguments.
PROGRAM = b"/bin/made-up\0\0\0\0"
SYSTEM = b"\0" * 100 + b"ptr_munge=\0main_stack=\0\0\0executable_file=0x1\0\0"


class Forms(unittest.TestCase):
    """What needs no Mac."""

    def test_the_sizes_are_those_of_the_headers(self):
        self.assertEqual([form.size for form in (macos.BSD_INFO, macos.FD_INFO, macos.FILE_INFO, macos.PATH_INFO, macos.FLOCK)],
                         [136, 8, 176, 1200, 24])

    def read(self, count, after):
        arguments, rest = macos.split_arguments(struct.pack("I", count) + PROGRAM + after)
        return arguments, macos.variables(rest)

    def test_the_arguments_and_the_variables(self):
        for count, after, arguments, variables in (
                (2, b"made-up\0-x\0A=1\0B=b=c\0none\0C=\0" + SYSTEM, [b"made-up", b"-x"], {"A": "1", "B": "b=c", "C": ""}),
                (3, b"made-up\0\0last\0A=1\0" + SYSTEM, [b"made-up", b"", b"last"], {"A": "1"}),
                # None at all, which is not the same as hidden.
                (1, b"made-up\0" + SYSTEM, [b"made-up"], {}),
                (2, b"made-up\0-x\0", [b"made-up", b"-x"], None),
                (2, b"made-up\0-x\0\0\0", [b"made-up", b"-x"], None),
                # A title over three arguments.
                (3, b"title\0" + b"\0" * 9 + b"A=1\0B=2\0" + SYSTEM, [b"title", b"", b""], {"A": "1", "B": "2"}),
                (3, b"title\0" + b"\0" * 9 + SYSTEM, [b"title", b"", b""], {}),
                (3, b"title\0" + b"\0" * 9, [b"title", b"", b""], None),
                # Nobody can tell whose strings these are.
                (1, b"made-up\0" + b"\0" * 100 + b"something=new\0\0", [b"made-up"], None),
                (1, b"made-up\0" + b"\0" * 100 + b"something=new\0\0other=1\0", [b"made-up"], None),
                # Cut off.
                (4, b"made-up\0-x", [b"made-up", b"-x"], None),
                (0, b"", [], None)):
            with self.subTest(after=after):
                self.assertEqual(self.read(count, after), (arguments, variables))

    def test_what_claude_code_writes_down(self):
        moment = int(datetime(2027, 1, 2, 6, 12, 40, tzinfo=timezone.utc).timestamp())
        for text, seconds in (("Sat Jan  2 06:12:40 2027", moment), ("Sat Jan 12 06:12:40 2027", moment + 864000),
                              ("Sat Feb 31 06:12:40 2027", None), ("Sat Jan  2 25:12:40 2027", None),
                              ("Sam Jan  2 06:12:40 2027 ", None), ("Sat Mai  2 06:12:40 2027", None),
                              ("2027-01-02T06:12:40Z", None), ("123456", None), ("", None)):
            self.assertEqual(macos._seconds(text), seconds, text)

    def test_only_the_same_second_is_the_same_start(self):
        system = macos.MacProcesses()
        started = macos._seconds("Sat Jan  2 06:12:40 2027") * 1_000_000 + 999_999
        self.addCleanup(time.tzset)
        for zone in ("UTC", "Australia/Melbourne"):
            with mock.patch.dict(os.environ, TZ=zone), mock.patch.object(macos, "_about", return_value=(1, started, "made-up")):
                time.tzset()
                self.assertEqual([system.same_start(7, f"Sat Jan  2 06:12:{second} 2027") for second in (39, 40, 41)],
                                 [False, True, False])
                self.assertIsNone(system.same_start(7, "made up"))
                self.assertEqual((system.start(7), system.started_ms(7)), (str(started), started // 1000))
        with mock.patch.object(macos, "_about", side_effect=ProcessLookupError):
            self.assertIs(system.same_start(7, "Sat Jan  2 06:12:40 2027"), False)
            self.assertIs(system.same_start(7, "made up"), False)

    def test_a_number_that_no_process_can_have(self):
        for pid in (-1, 0, 1 << 31, (1 << 32) + os.getpid(), 1 << 80):
            self.assertRaises(ProcessLookupError, macos._number, pid)
        self.assertEqual(macos._number((1 << 31) - 1), (1 << 31) - 1)

    def test_an_answer_that_grows_is_asked_again(self):
        def has(many):
            def ask(buffer, size):
                sizes.append(size)
                buffer[:min(many, size)] = b"x" * min(many, size)
                return min(many, size)
            return ask

        for many, expected in ((0, [4]), (3, [4]), (4, [4, 8]), (20, [4, 8, 16, 32])):
            sizes = []
            self.assertEqual(macos._fetch(has(many), 4), b"x" * many)
            self.assertEqual(sizes, expected)
        with self.assertRaisesRegex(OSError, "does not fit in 32 bytes"):
            macos._fetch(has(32), 4)

    def test_what_counts_as_a_change(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp, "some.db-shm")
            path.write_bytes(b"1")
            before = macos._status(path.name, path.stat()), macos._status("some.db-wal", path.stat())
            path.write_bytes(b"12")
            after = macos._status(path.name, path.stat()), macos._status("some.db-wal", path.stat())
            # Reading a database writes to its -shm file too.
            self.assertEqual(before[0], after[0])
            self.assertNotEqual(before[1], after[1])


class WhereStintdLives(unittest.TestCase):
    """See docs/decisions/0023-where-stintd-lives-on-macos.md. None of it needs a Mac."""

    def setUp(self):
        # Not in the usual folder for temporary files, whose name is long on macOS.
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.home, self.path = Path(temp.name).resolve(), os.environ["PATH"]
        patch = mock.patch.dict(os.environ, {"HOME": "/h"}, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_folders(self):
        usual = Path("/h/Library/Application Support/stintd")
        for more, config, state, runtime in (
                ({}, usual, usual / "state", usual / "state/run"),
                ({"XDG_CONFIG_HOME": "", "XDG_STATE_HOME": "", "XDG_RUNTIME_DIR": ""}, usual, usual / "state", usual / "state/run"),
                ({"XDG_CONFIG_HOME": "/c"}, Path("/c/stintd"), usual / "state", usual / "state/run"),
                ({"XDG_STATE_HOME": "/s"}, usual, Path("/s/stintd"), Path("/s/stintd/run")),
                ({"XDG_STATE_HOME": "/s", "XDG_RUNTIME_DIR": "/r"}, usual, Path("/s/stintd"), Path("/r"))):
            environ = {"HOME": "/h", **more}
            with self.subTest(more):
                self.assertEqual([ask(environ) for ask in (macos.config_dir, macos.state_dir, macos.runtime_dir)],
                                 [config, state, runtime])
                with mock.patch.dict(os.environ, environ):
                    self.assertEqual([macos.config_dir(), macos.state_dir(), macos.runtime_dir()], [config, state, runtime])

    def test_without_home_the_system_knows_it(self):
        self.assertEqual(macos.config_dir({"HOME": "/other"}), Path("/other/Library/Application Support/stintd"))
        del os.environ["HOME"]
        self.assertEqual(macos.config_dir(), Path.home() / "Library/Application Support/stintd")

    def test_the_folder_of_the_socket_is_private(self):
        os.environ["XDG_STATE_HOME"] = str(self.home)
        folder = self.home / "stintd" / "run"
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        for mode in (None, 0o755, 0o700):
            if mode:
                folder.chmod(mode)
            macos.make_runtime_dir()
            self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in (folder, folder.parent)], [0o700, 0o700])

    def test_something_else_is_in_its_place(self):
        os.environ["XDG_STATE_HOME"] = str(self.home)
        folder, other = self.home / "stintd" / "run", self.home / "other"
        folder.parent.mkdir()
        other.mkdir(mode=0o755)
        folder.symlink_to(other)
        self.assertRaisesRegex(OSError, "not a folder of this user", macos.make_runtime_dir)
        self.assertEqual(stat.S_IMODE(other.stat().st_mode), 0o755)
        folder.unlink()
        folder.touch()
        self.assertRaises(OSError, macos.make_runtime_dir)
        folder.unlink()
        with mock.patch.object(macos.os, "getuid", lambda: os.geteuid() + 1):
            self.assertRaisesRegex(OSError, "not a folder of this user", macos.make_runtime_dir)

    def test_it_is_swapped_for_a_link_while_it_is_looked_at(self):
        os.environ["XDG_STATE_HOME"] = str(self.home)
        folder, moved, other = self.home / "stintd" / "run", self.home / "stintd" / "moved", self.home / "other"
        folder.mkdir(parents=True)
        for path in (folder, other):
            path.mkdir(exist_ok=True)
            path.chmod(0o755)

        def swapping(look):
            def swap(what, *args, **options):
                found = look(what, *args, **options)
                if not moved.exists():
                    folder.rename(moved)
                    folder.symlink_to(other)
                return found
            return swap

        # However it looks at the folder, what the link leads to stays as it is.
        with mock.patch("os.lstat", swapping(os.lstat)), mock.patch("os.fstat", swapping(os.fstat)):
            macos.make_runtime_dir()
        self.assertTrue(folder.is_symlink())
        self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in (moved, other)], [0o700, 0o755])

    def test_a_folder_that_the_user_names_is_not_made_or_changed(self):
        os.environ["XDG_RUNTIME_DIR"] = str(self.home / "r")
        macos.make_runtime_dir()
        self.assertFalse((self.home / "r").exists())
        (self.home / "r").mkdir(mode=0o755)
        macos.make_runtime_dir()
        self.assertEqual(stat.S_IMODE((self.home / "r").stat().st_mode), 0o755)

    def test_the_path_of_the_socket_is_too_long(self):
        """In bytes, because a name can have others than ASCII."""
        for name in ("XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
            ending = len("/stintd/run/stintd.sock" if name == "XDG_STATE_HOME" else "/stintd.sock")
            start = f"{self.home}/"
            for length, letter in ((103, "x"), (104, "x"), (103, "é"), (104, "é")):
                room = length - ending - len(start.encode())
                folder = start + letter * (room // len(letter.encode())) + "x" * (room % len(letter.encode()))
                with self.subTest(name=name, length=length, letter=letter), mock.patch.dict(os.environ, {name: folder}):
                    if length == 103:
                        macos.make_runtime_dir()
                    else:
                        with self.assertRaisesRegex(OSError, "too long, with 104 bytes where macOS takes 103: .*XDG_RUNTIME_DIR"):
                            macos.make_runtime_dir()
                        self.assertFalse(Path(folder).exists())

    def without_the_stand_in(self, code, *options):
        """Run code in a new process that uses none of the modules of the tests, and takes itself to be on macOS."""
        # On Linux, this part of Python cannot be loaded after that.
        code = f"import sys, urllib.request; sys.platform = 'darwin'; {code}"
        return subprocess.run([sys.executable, "-c", code, *options],
                              env={"HOME": str(self.home), "PATH": self.path, "PYTHONPATH": str(SRC)}, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60)

    def test_stintd_uses_these(self):
        names = ("config_dir", "state_dir", "runtime_dir", "make_runtime_dir", "service_manager", "uptime_ns")
        done = self.without_the_stand_in("from stintd import platforms; from stintd.platforms import macos\n"
                                         f"print([getattr(platforms, n) is getattr(macos, n) for n in {names}])")
        self.assertEqual((done.stdout, done.stderr), (f"{[True] * len(names)}\n", ""))

    def test_it_cannot_run_in_the_background_yet(self):
        """The real commands. This must fail when one of them works, and then goes."""
        for options in (["service", "install"], ["service", "remove"], ["doctor"], ["doctor", "--json"],
                        # Also before it says how to answer its questions.
                        ["init"], ["init", "--non-interactive", "--mode", "local"]):
            with self.subTest(options):
                done = self.without_the_stand_in("from stintd import cli; sys.exit(cli.main(sys.argv[1:]))", *options)
                self.assertEqual((done.returncode, done.stdout), (1, ""), done.stderr)
                self.assertRegex(done.stderr, "^stintd: stintd cannot run in the background on macOS yet, .*Use `stintd run`")
                self.assertNotIn("--non-interactive", done.stderr)
                self.assertEqual(list(self.home.iterdir()), [])


class WhoHasItOpen(unittest.TestCase):
    """Asking every process is slow, so the answer is kept for as long as it is still true."""

    FILE = (1, 2)

    def setUp(self):
        self.system, self.asked = macos.MacProcesses(), 0
        # {pid: (start, what it has open)}
        self.running = {7: ("70", {self.FILE}), 8: ("80", {(1, 3)})}

        def every():
            self.asked += 1
            return [*self.running, 9]

        def used(pid):
            if pid not in self.running:
                raise PermissionError
            return self.running[pid][1]

        for patch in (mock.patch.object(macos, "_every_pid", every), mock.patch.object(macos, "_used", used),
                      mock.patch.object(self.system, "start", lambda pid: self.running.get(pid, (None,))[0])):
            patch.start()
            self.addCleanup(patch.stop)

    def look(self, asked):
        """Who it is, after asking every process this often in all."""
        found = self.system.locks()._only_user(self.FILE)
        self.assertEqual(self.asked, asked)
        return found

    def test_it_is_asked_once(self):
        self.assertEqual([self.look(1), self.look(1)], [7, 7])

    def test_one_look_is_enough_for_many_files(self):
        locks = self.system.locks()
        self.assertEqual([locks._only_user(file) for file in (self.FILE, (1, 3), (1, 4))], [7, 8, None])
        self.assertEqual(self.asked, 1)

    def test_another_program_opens_it_later(self):
        self.look(1)
        self.running = {8: ("80", {self.FILE})}
        self.assertEqual(self.look(2), 8)

    def test_the_program_closes_it(self):
        self.look(1)
        self.running[7] = "70", set()
        self.assertIsNone(self.look(2))

    def test_another_process_with_the_same_number(self):
        self.look(1)
        self.running[7] = "71", {self.FILE}
        self.assertEqual(self.look(2), 7)

    def test_two_have_it_open(self):
        self.running[8] = "80", {self.FILE}
        self.assertEqual([self.look(1), self.look(1)], [None, None])
        del self.running[7]
        self.assertEqual(self.look(2), 8)

    def test_nobody_says(self):
        """It is asked again, because it can be a program that had just opened it."""
        self.running = {}
        self.assertEqual([self.look(1), self.look(2)], [None, None])
        with mock.patch.object(macos, "_every_pid", side_effect=OSError):
            self.assertIsNone(self.look(2))
            # Nobody has it open is another answer, which would be wrong.
            self.assertRaises(OSError, self.system.locks()._users, self.FILE)

    def test_a_failure_is_not_remembered_as_nobody(self):
        """One look is used for many files, and each of them is asked about after a failure."""
        locks = self.system.locks()
        with mock.patch.object(macos, "_every_pid", side_effect=OSError):
            for _ in range(2):
                self.assertRaises(OSError, locks._users, self.FILE)
        self.assertEqual(locks._users(self.FILE), {7})

    def test_it_does_not_grow_forever(self):
        with mock.patch.object(macos, "REMEMBERED", 2):
            for inode in range(5):
                self.system.locks()._only_user((1, inode))
        self.assertLessEqual(len(self.system.holders), 2)


class Opening(unittest.TestCase):
    """What a watcher opens, with a kqueue that never says anything. Every system drops the locks on a closed file."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name).resolve()
        self.events, self.opened, real = [], [], os.open

        def opens(path, *arguments, **options):
            self.opened.append(Path(path))
            return real(path, *arguments, **options)

        names = ("KQ_FILTER_TIMER", "KQ_FILTER_VNODE", "KQ_EV_ADD", "KQ_EV_CLEAR", "KQ_NOTE_WRITE", "KQ_NOTE_EXTEND",
                 "KQ_NOTE_DELETE", "KQ_NOTE_RENAME", "KQ_NOTE_REVOKE")
        queue = mock.Mock(control=lambda *_: [])
        made_up = SimpleNamespace(kqueue=lambda: queue, kevent=lambda *event: self.events.append(event), **dict.fromkeys(names, 1))
        for patch in (mock.patch.object(macos, "select", made_up), mock.patch.object(macos, "_descriptors", lambda: 100),
                      # It is another flag elsewhere.
                      mock.patch.object(macos, "O_EVTONLY", macos.O_EVTONLY if sys.platform == "darwin" else 0),
                      mock.patch.object(os, "open", opens)):
            patch.start()
            self.addCleanup(patch.stop)
        self.watcher = macos.MacWatcher()
        self.addCleanup(self.watcher.close)

    @contextlib.contextmanager
    def locked(self, path):
        """A database that SQLite has locked in this process. It must still be locked at the end."""
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.execute("CREATE TABLE t (n)")
            db.execute("BEGIN IMMEDIATE")
            yield
            other = ("import sqlite3, sys; db = sqlite3.connect(sys.argv[1], timeout=0)\n"
                     "try: db.execute('BEGIN IMMEDIATE')\n"
                     "except sqlite3.OperationalError as error: print(error)")
            done = subprocess.run([sys.executable, "-c", other, str(path)], capture_output=True, text=True, timeout=60)
            self.assertEqual((done.stdout, done.stderr), ("database is locked\n", ""))

    def test_a_database_in_place_of_a_folder(self):
        path = self.top / "some.db"
        with self.locked(path):
            self.assertFalse(self.watcher.add(path))
            self.assertFalse(self.watcher.add_tree(path, lambda path: True))
        self.assertNotIn(path, self.opened)

    def test_a_folder_that_becomes_a_database_just_before_it_is_opened(self):
        path, folder = self.top / "some.db", self.top / "folder"
        folder.mkdir()
        about = os.stat(folder)
        with self.locked(path), mock.patch.object(macos.os, "stat", return_value=about):
            self.assertFalse(self.watcher.add(path))
        self.assertEqual(self.watcher.descriptors, {})

    def test_a_link_to_a_database(self):
        """Its name says nothing about what it leads to."""
        path, link = self.top / "some.db", self.top / "a.jsonl"
        with self.locked(path):
            link.symlink_to(path)
            self.assertTrue(self.watcher.add(self.top))
            self.watcher.close()
        self.assertNotIn(link, self.watcher.descriptors)

    def test_a_folder_behind_a_link(self):
        (self.top / "real").mkdir()
        (self.top / "link").symlink_to(self.top / "real")
        self.assertTrue(self.watcher.add(self.top / "link"))
        self.assertEqual(set(self.watcher.descriptors), {self.top / "link"})
        self.watcher._choose()
        self.assertEqual(set(self.watcher.descriptors), {self.top / "link"})

    def test_what_cannot_be_added_changes_nothing(self):
        file, folder = self.top / "a.json", self.top / "folder"
        file.touch(), folder.mkdir()
        self.assertTrue(self.watcher.add(self.top))
        self.assertTrue(self.watcher.add(folder))
        before = dict(self.watcher.descriptors)
        self.assertEqual(set(before), {self.top, file, folder})
        self.assertFalse(self.watcher.add(file))
        # Its descriptor is what tells that it is gone.
        folder.rmdir()
        self.assertFalse(self.watcher.add(folder))
        self.assertEqual(self.watcher.descriptors, before)

    def test_a_folder_in_place_of_a_file(self):
        path = self.top / "a.json"
        path.touch()
        self.assertTrue(self.watcher.add(self.top))
        path.unlink()
        path.mkdir()
        self.assertTrue(self.watcher.add(path))
        self.assertTrue(stat.S_ISDIR(os.fstat(self.watcher.descriptors[path]).st_mode))

    def test_folders_that_are_named_one_at_a_time(self):
        for name in ("a", "b", "c"):
            (self.top / name).mkdir()
            self.assertTrue(self.watcher.add(self.top / name))
        self.watcher.remove(iter([self.top]), keep=iter([self.top / "c"]))
        self.assertEqual(set(self.watcher.folders), {self.top / "c"})

    def test_how_often_it_looks(self):
        for options, pause in (({}, 5000), ({"look_seconds": None}, 5000), ({"look_seconds": 1}, 1000),
                               ({"look_seconds": 0.0001}, 1)):
            macos.MacWatcher(**options).close()
            self.assertEqual(self.events[-1][-1], pause, options)


@ON_A_MAC
class AsPsAndLsof(unittest.TestCase):
    def setUp(self):
        self.system = platforms.processes()

    def output(self, *command):
        # Without a check, because lsof ends with 1 when it has only a warning.
        return subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=60,
                              env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}).stdout

    def everyone(self):
        return {pid: (parent, self.system.start(pid), self.system.command(pid)) for pid, parent in self.system.parents().items()}

    def test_parents_starts_and_names(self):
        before, listed = self.everyone(), {}
        for line in self.output("ps", "-axo", "pid=,ppid=,lstart=,ucomm=").splitlines():
            pid, parent, *started, name = line.split(None, 7)
            listed[int(pid)] = int(parent), " ".join(started), name.rstrip()
        after = self.everyone()
        # Only those that ran all the time.
        same = [pid for pid, found in before.items() if after.get(pid) == found and pid in listed]
        self.assertIn(os.getpid(), same)
        self.assertGreater(len(same), 10)
        for pid in same:
            parent, started, name = listed[pid]
            self.assertEqual(before[pid][0], parent)
            self.assertIs(self.system.same_start(pid, started), True, started)
            self.assertEqual(self.system.started_ms(pid) // 1000, macos._seconds(started))
            # ps writes other characters in its own way.
            if name.isascii() and before[pid][2].isascii():
                self.assertEqual(before[pid][2].rstrip(), name[:15].rstrip())

    def test_open_files(self):
        with tempfile.TemporaryDirectory() as temp:
            top = os.path.realpath(temp)
            paths = [os.path.join(top, f"made up {number}.jsonl") for number in range(20)]
            program = child(self, "import sys; files = [open(path, 'a') for path in sys.argv[1:]]; print(flush=True); "
                                  "sys.stdin.read()", *paths)
            program.stdout.readline()
            listed, kind = [], None
            for line in self.output("lsof", "-nP", "-a", "-p", str(program.pid), "-d", "0-9999", "-F", "ftn").splitlines():
                if line[:1] == "t":
                    kind = line[1:]
                elif line[:1] == "n" and kind in ("REG", "DIR"):
                    listed.append(line[1:])
            found = self.system.open_files(program.pid)
            self.assertLessEqual(set(paths), set(found))
            self.assertEqual(sorted(path for path in found if os.path.isfile(path) or os.path.isdir(path)), sorted(listed))

    def test_a_process_of_another_user(self):
        """What is refused is not known. It is no failure of everything else."""
        if os.getuid() == 0:
            self.skipTest("root can ask about everyone")
        self.assertIsNone(self.system.start(1))
        self.assertIsNone(self.system.environment(1))
        self.assertEqual((self.system.command(1), self.system.open_files(1), self.system.started_ms(1)), ("", [], 0))
        self.assertNotIn(1, self.system.parents())

    def test_a_process_that_has_ended_is_listed_and_not_told(self):
        with subprocess.Popen(["/usr/bin/true"]) as ended:
            deadline = time.monotonic() + 10
            while self.system.start(ended.pid) is not None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIn(ended.pid, macos._every_pid())
            self.assertNotIn(ended.pid, self.system.parents())
            self.assertIsNone(self.system.environment(ended.pid))

    def test_a_longer_number_is_not_cut_off(self):
        for pid in (os.getpid() + (1 << 32), 1 << 80):
            self.assertIsNone(self.system.start(pid))
            self.assertIs(self.system.same_start(pid, "made up"), False)
            self.assertEqual((self.system.arguments(pid), self.system.environment(pid), self.system.open_files(pid)), ([], None, []))

    def test_the_boot_is_that_of_sysctl(self):
        self.assertEqual(self.system.boot_id(), self.output("sysctl", "-n", "kern.bootsessionuuid").strip())


@ON_A_MAC
class Variables(unittest.TestCase):
    WAITS = "import sys; print('ready', flush=True); sys.stdin.read()"

    def setUp(self):
        self.system = platforms.processes()
        # On a Mac, `python` can be a small program that adds a variable and starts the real one.
        self.python = os.fsdecode(macos._started_with(os.getpid())[4:].partition(b"\0")[0])

    def run_with(self, environment, *command):
        program = subprocess.Popen(command, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE)

        def stop():
            program.stdin.close()
            program.wait(10)
            program.stdout.close()

        self.addCleanup(stop)
        return program

    def test_exactly_those_it_was_started_with(self):
        # The system fills up to 8 bytes after them.
        for given in ({}, *({"MADE_UP": "x" * length, "EMPTY": ""} for length in range(8))):
            program = self.run_with(given, self.python, "-I", "-c", self.WAITS)
            program.stdout.readline()
            self.assertEqual(self.system.environment(program.pid), given)
            self.assertEqual(self.system.arguments(program.pid)[1:], ["-I", "-c", self.WAITS])

    def test_a_program_that_writes_a_title_over_its_arguments(self):
        """As Node does for `process.title`."""
        code = ("import ctypes, sys; libc = ctypes.CDLL(None)\n"
                "libc._NSGetArgv.restype = ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))\n"
                "libc._NSGetArgc.restype = ctypes.POINTER(ctypes.c_int)\n"
                "first, count = libc._NSGetArgv().contents, libc._NSGetArgc().contents.value\n"
                "size = first[count - 1] + len(ctypes.string_at(first[count - 1])) - first[0]\n"
                "ctypes.memset(first[0], 0, size); ctypes.memmove(first[0], b'made-up', 7)\n" + self.WAITS)
        for given in ({"MADE_UP": "a=b"}, {}):
            program = self.run_with(given, self.python, "-I", "-c", code, "more", "arguments")
            program.stdout.readline()
            self.assertEqual(self.system.arguments(program.pid), ["made-up"])
            self.assertEqual(self.system.environment(program.pid), given)

    def test_a_program_of_the_system(self):
        """The system hides its variables, unless its protection is off as on GitHub. They never look like none."""
        program = self.run_with({"MADE_UP": "1"}, "/bin/cat")
        deadline = time.monotonic() + 10
        # Before it is /bin/cat, it is a copy of this process.
        while self.system.arguments(program.pid) != ["/bin/cat"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIn(self.system.environment(program.pid), (None, {"MADE_UP": "1"}))


@ON_A_MAC
class Locked(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name, "a.lock")
        self.path.touch()
        self.system = platforms.processes()

    def hold(self, how):
        """A program that has the file open, and maybe a lock on it."""
        program = child(self, "import fcntl, os, struct, sys; file = open(sys.argv[1], 'r+'); " + how + "; print(flush=True); "
                              "sys.stdin.read()", str(self.path))
        self.assertEqual(program.stdout.readline(), b"\n")
        return program

    def test_every_kind_of_lock(self):
        for how in ("fcntl.flock(file, fcntl.LOCK_EX)", "fcntl.flock(file, fcntl.LOCK_SH)", "fcntl.lockf(file, fcntl.LOCK_EX)",
                    # F_OFD_SETLK, which Python does not know on every system.
                    "fcntl.fcntl(file, 90, struct.pack('qqihh', 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET))"):
            with self.subTest(how):
                program = self.hold(how)
                self.assertEqual(self.system.locks().holder(self.path), Held(program.pid))
                program.stdin.close()
                program.wait(10)
                self.assertIsNone(self.system.locks().holder(self.path))

    def test_a_file_that_is_open_and_not_locked(self):
        self.hold("0")
        with mock.patch.object(macos, "_every_pid", side_effect=AssertionError("asked everyone")):
            self.assertIsNone(self.system.locks().holder(self.path))

    def test_every_process_is_asked_only_once(self):
        program = self.hold("fcntl.flock(file, fcntl.LOCK_EX)")
        self.assertEqual(self.system.locks().holder(self.path), Held(program.pid))
        with mock.patch.object(macos, "_every_pid", side_effect=AssertionError("asked everyone")):
            self.assertEqual(self.system.locks().holder(self.path), Held(program.pid))

    def test_two_programs_have_it_open(self):
        self.hold("fcntl.flock(file, fcntl.LOCK_EX)")
        self.hold("0")
        self.assertEqual(self.system.locks().holder(self.path), Held(None))

    def test_a_program_that_only_watches_it(self):
        """Such as another stintd. It has the file open too."""
        program = self.hold("fcntl.flock(file, fcntl.LOCK_EX)")
        other = child(self, "import os, sys; os.open(sys.argv[1], os.O_EVTONLY); print(flush=True); sys.stdin.read()", str(self.path))
        other.stdout.readline()
        self.assertIn(os.path.realpath(self.path), self.system.open_files(other.pid))
        self.assertEqual(self.system.locks().holder(self.path), Held(program.pid))

    def test_a_file_that_cannot_be_read(self):
        """Nobody can say whether it is locked."""
        if os.getuid() == 0:
            self.skipTest("root can read everything")
        self.path.chmod(0)
        self.assertRaises(PermissionError, self.system.locks().holder, self.path)

    def test_a_database_that_two_programs_use(self):
        path = self.path.with_name("some.db")
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("CREATE TABLE t (n)")
            other = child(self, "import sqlite3, sys; db = sqlite3.connect(sys.argv[1]); db.execute('SELECT * FROM t').fetchall(); "
                                "print(flush=True); sys.stdin.read()", str(path))
            other.stdout.readline()
            self.assertEqual(self.system.locks().users(path), {os.getpid(), other.pid})


@ON_A_MAC
class Looking(unittest.TestCase):
    """What the watcher finds by itself, and what it opens for that."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name).resolve()

    def watcher(self, **options):
        found = platforms.watcher(**options)
        self.addCleanup(found.close)
        return found

    def limit(self, most):
        patch = mock.patch.object(macos, "_descriptors", lambda: most)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_file_that_it_does_not_open(self):
        """kqueue says nothing about it, so only the regular look finds it."""
        path = self.top / "some.db-wal"
        path.touch()
        watcher = self.watcher(look_seconds=0.5)
        self.assertTrue(watcher.add(self.top))
        for _ in range(2):
            began = time.monotonic()
            with path.open("a") as file:
                file.write("x")
            self.assertEqual(changes(watcher, lambda changed, _: path in changed), ({path}, False))
            self.assertLess(time.monotonic() - began, 3)

    def test_without_any_descriptor(self):
        self.limit(0)
        (self.top / "old").mkdir()
        gone, path = self.top / "gone", self.top / "old" / "a.jsonl"
        gone.mkdir()
        watcher = self.watcher(look_seconds=0.2)
        self.assertTrue(watcher.add_tree(self.top, lambda path: True))
        self.assertTrue(watcher.add(gone))
        self.assertEqual(watcher.descriptors, {})
        path.touch()
        self.assertEqual(changes(watcher, lambda changed, _: path in changed), ({path}, False))
        path.write_text("more")
        self.assertEqual(changes(watcher, lambda changed, _: path in changed), ({path}, False))
        gone.rmdir()
        self.assertEqual(changes(watcher, lambda changed, _: gone in changed), ({gone}, False))
        (self.top / "new").mkdir()
        self.assertEqual(changes(watcher, lambda _, look_again: look_again), (set(), True))

    def test_how_often_it_looks(self):
        watcher = self.watcher(look_seconds=0.3)
        self.assertTrue(watcher.add(self.top))
        began = time.monotonic()
        for _ in range(3):
            self.assertTrue(select.select([watcher], [], [], 5)[0])
            self.assertEqual(watcher.read(), (set(), False))
            self.assertFalse(select.select([watcher], [], [], 0)[0])
        self.assertGreater(time.monotonic() - began, 0.6)
        with mock.patch.object(macos.select, "kevent", wraps=select.kevent) as asked:
            self.watcher()
        self.assertEqual(asked.call_args.args[-1], 5000)

    def test_it_never_opens_a_file_of_sqlite(self):
        """Closing it again would drop the locks that SQLite has on it in this process."""
        for name in ("a.db", "a.db-wal", "a.db-shm", "a.db-journal", "state.vscdb", "a.lock", "a.jsonl", "a.json"):
            (self.top / name).touch()
        old = self.top / "old.jsonl"
        old.touch()
        os.utime(old, (0, 0))
        watcher = self.watcher(look_seconds=0.2)
        self.assertTrue(watcher.add(self.top))
        (self.top / "b.db").touch()
        changes(watcher, lambda changed, _: self.top / "b.db" in changed)
        (self.top / "a.db").write_text("made up")
        changes(watcher, lambda changed, _: self.top / "a.db" in changed)
        opened = {path for path in platforms.processes().open_files(os.getpid()) if Path(path).is_relative_to(self.top)}
        self.assertEqual(opened, {str(path) for path in (self.top, self.top / "a.jsonl", self.top / "a.json")})

    def test_the_lock_of_sqlite_stays(self):
        path = self.top / "a.db"
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.execute("CREATE TABLE t (n)")
            db.execute("BEGIN IMMEDIATE")
            watcher = platforms.watcher()
            self.assertTrue(watcher.add(self.top))
            (self.top / "new").touch()
            changes(watcher, lambda changed, _: self.top / "new" in changed)
            watcher.close()
            other = ("import sqlite3, sys; db = sqlite3.connect(sys.argv[1], timeout=0)\n"
                     "try: db.execute('BEGIN IMMEDIATE')\n"
                     "except sqlite3.OperationalError as error: print(error)")
            done = subprocess.run([sys.executable, "-c", other, str(path)], capture_output=True, text=True, timeout=60)
            self.assertEqual((done.stdout, done.stderr), ("database is locked\n", ""))

    def test_what_changed_last_gets_the_descriptors(self):
        # One watcher can have three of these four.
        self.limit(4)
        files = [self.top / f"{number}.jsonl" for number in range(6)]
        for age, path in enumerate(files):
            path.touch()
            os.utime(path, (time.time() - 100 * (age + 1),) * 2)
        watcher = self.watcher(look_seconds=0.2)
        self.assertTrue(watcher.add(self.top))
        deadline = time.monotonic() + 10
        while set(watcher.descriptors) != {self.top, files[0], files[1]} and time.monotonic() < deadline:
            select.select([watcher], [], [], 1)
            self.assertEqual(watcher.read(), (set(), False))
        self.assertEqual(set(watcher.descriptors), {self.top, files[0], files[1]})
        files[5].write_text("made up")
        changes(watcher, lambda changed, _: files[5] in changed)
        self.assertEqual(set(watcher.descriptors), {self.top, files[5], files[0]})
        # Another one gets what is left.
        other = self.watcher()
        self.assertTrue(other.add(self.top))
        self.assertEqual(len(other.descriptors), 1)
        watcher.close()
        self.assertEqual(macos.MacWatcher.every, set(other.paths))

    def test_a_file_that_grows_is_told_at_once(self):
        path = self.top / "a.jsonl"
        path.touch()
        watcher = self.watcher(look_seconds=3600)
        self.assertTrue(watcher.add(self.top))
        for _ in range(3):
            with path.open("a") as file:
                file.write("x")
            self.assertEqual(changes(watcher, lambda changed, _: path in changed, 5), ({path}, False))
        # Also after another file has taken its place.
        new = self.top / "new"
        new.touch()
        os.replace(new, path)
        changes(watcher, lambda changed, _: path in changed, 5)
        path.write_text("made up")
        self.assertEqual(changes(watcher, lambda changed, _: path in changed, 5), ({path}, False))

    def test_many_folders(self):
        """More than there are descriptors for."""
        self.limit(64)
        for number in range(200):
            (self.top / str(number)).mkdir()
        watcher = self.watcher(look_seconds=0.5)
        self.assertTrue(watcher.add_tree(self.top, lambda path: True))
        self.assertEqual(len(watcher.descriptors), 48)
        made = {self.top / str(number) / "a.jsonl" for number in range(200)}
        for path in made:
            path.touch()
        self.assertEqual(changes(watcher, lambda changed, _: made <= changed), (made, False))
        self.assertEqual(len(watcher.descriptors), 48)

    def test_the_limit_of_open_files(self):
        code = ("import resource, sys; from stintd import platforms\n"
                "soft, hard = (int(text) if int(text) >= 0 else resource.RLIM_INFINITY for text in sys.argv[1:])\n"
                "resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))\n"
                "print(platforms.watcher().most, resource.getrlimit(resource.RLIMIT_NOFILE)[0])")
        for soft, hard, most, raised in ((256, -1, 512, 1024), (256, 300, 150, 300), (2000, -1, 512, 2000), (1024, 1024, 512, 1024)):
            if hard < 0 and resource.getrlimit(resource.RLIMIT_NOFILE)[1] != resource.RLIM_INFINITY:
                continue
            done = subprocess.run([sys.executable, "-c", code, str(soft), str(hard)], env={**os.environ, "PYTHONPATH": str(SRC)},
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual((done.stdout, done.stderr), (f"{most} {raised}\n", ""))


@ON_A_MAC
class Following(unittest.TestCase):
    def test_numbers_that_no_process_can_have(self):
        with closing(platforms.exits()) as exits:
            self.assertFalse(exits.follow({os.getpid(), os.getpid() + (1 << 32), 1 << 80}))
            self.assertEqual(exits.followed, {os.getpid()})
            self.assertTrue(exits.follow({os.getpid()}))


if __name__ == "__main__":
    unittest.main()
