"""The telemetry that Gemini CLI writes to a file for stintd, and how that file stays small. Everything here is made up."""

import contextlib
import json
import os
import shutil
import stat
import sys
import unittest
from unittest import mock

import isolated  # noqa: F401
from make_fixtures import G_DEMO, GEMINI, gemini_failed, gemini_helpers, gemini_outfile, gemini_repeated, gemini_response, gemini_usage
from stintd import gemini_outfile as module
from stintd.events import to_json
from stintd.gemini_cli import GeminiCli
from stintd.inputs import HELPER
from stintd.store import SECOND, TURN_SETTLES_NS
from stintd.sync import Collector
from test_gemini_cli import LATER, START, Case

# Without a lease, stintd cannot tell whether Gemini CLI has the file open. So on macOS it never empties or removes it.
needs_a_lease = unittest.skipUnless(sys.platform == "linux", "needs a lease of Linux to empty or remove Gemini CLI's telemetry file")


def call(when=11, asked=60, role="utility_tool", **more):
    """One record of a call, as text."""
    return gemini_outfile(*gemini_response(G_DEMO, when, role, gemini_usage(asked, 0, 7), **more))[2]


def whole_run(number):
    """A run with one call. Gemini CLI ends each with its metrics, and real ones had up to 614 bytes in common at the end."""
    metrics = json.dumps({"startTime": [1767322800 + number, 0], "buckets": [0] * 150}, indent=2) + "\n"
    return call(number, number) + metrics


def state(follower):
    """Everything that it knows about the file."""
    return {**vars(follower), "tail": vars(follower.tail)}


class OutfileCase(Case):
    def setUp(self):
        super().setUp()
        self.path = self.source.telemetry
        self.path.parent.mkdir()
        self.settings = self.path.with_name("settings.json")
        self.settings.write_text(json.dumps({"telemetry": {"outfile": f"$HOME/.gemini/{module.NAME}"}}))
        self.now_ns = LATER
        self.db = self.store()
        self.collector = Collector(self.db, [self.source], origins=lambda _: {})

    def add(self, *texts):
        with self.path.open("a", encoding="utf-8") as file:
            file.write("".join(texts))

    def look(self, later=300):
        """A full look, as the service does every five minutes."""
        self.now_ns += later * SECOND
        new, problems = self.collector.collect(self.now_ns)
        self.assertEqual(problems, [])
        return new

    def restart(self):
        self.source = GeminiCli(self.source.directory)
        self.collector = Collector(self.db, [self.source], origins=lambda _: {})

    def saved(self):
        """The input of each helper call."""
        return sorted(row[0] for row in self.db.db.execute(
            f"SELECT input FROM model_calls WHERE substr(id, 1, {len(HELPER)}) = '{HELPER}'"))

    def size(self):
        return self.path.stat().st_size

    def long_ago(self):
        """The file did not just change, so its time is remembered as it is."""
        when = self.path.stat().st_mtime_ns - 10 * SECOND
        os.utime(self.path, ns=(when, when))

    def on_disk(self):
        return self.path.stat().st_blocks * 512


class Reading(OutfileCase):
    def test_the_fixture_has_the_same_calls_as_the_receiver_gets(self):
        text = (GEMINI / "outfile.log").read_text("utf-8")
        for part in gemini_outfile(*gemini_repeated(GEMINI), *gemini_failed(), *gemini_helpers()):
            self.assertIn(part, text)
        self.assertIn("SECRET", text)
        shutil.copy(GEMINI / "outfile.log", self.path)
        found = self.source.read(self.path, content="full")
        self.assertEqual(sorted(to_json(e) for e in found.events()), sorted((GEMINI / "expected-telemetry.jsonl").read_text("utf-8").splitlines()))
        self.assertNotIn("SECRET", repr(found))
        # The one that was cut off in the middle, and not the one that is still being written.
        self.assertEqual((found.bad_lines, found.input, found.turns, found.tool_calls), (1, "files", [], []))

    def test_they_are_added_to_the_sessions(self):
        shutil.copytree(GEMINI / "tmp", self.source.root)
        alone = self.store("alone.db")
        from_files = self.collect(alone)
        shutil.copy(GEMINI / "outfile.log", self.path)
        self.assertEqual(self.source.find()[-1], self.path)
        helpers = len((GEMINI / "expected-telemetry.jsonl").read_text("utf-8").splitlines())
        self.assertEqual(self.look(), from_files + helpers)
        self.assertEqual((len(self.saved()), self.look()), (helpers, 0))

    def test_however_it_arrives_each_call_is_read_once(self):
        text = "".join([call(1, 1), *gemini_outfile()[:2], call(2, 2, "main"), call(3, 3)]).encode()
        for step in (1, 7, 300, 1999):
            with self.subTest(step=step):
                self.path.write_bytes(b"")
                follower, seen = module.Follower(self.path), []
                for start in range(0, len(text), step):
                    with self.path.open("ab") as file:
                        file.write(text[start:start + step])
                    found = follower.update()
                    self.assertEqual((found.bad_lines, found.turns), (0, []))
                    seen += [event.tokens.input for event in found.events()]
                    follower.forget(found.events())
                self.assertEqual((seen, follower.done), ([1, 3], len(text)))

    def test_a_first_line_that_is_still_being_written(self):
        tail, lines, restarts = module._Tail(self.path), [], []
        for text in ("made", " up", "\nnext\n"):
            self.add(text)
            tail.read(lambda: restarts.append(len(lines)), lines.append)
        self.assertEqual((lines, restarts), ([b"made up\n", b"next\n"], [0]))

    def test_what_is_not_a_record_is_left_out(self):
        good = call()
        broken = [good.replace('"_hrTime": [', '"_hrTime": [7,'), good.replace('"_hrTime"', '"other"'), good.replace('"attributes": {', '"attributes": {{'),
                  good.replace('"_rawAttributes": [', '"_rawAttributes": [5,')]
        self.path.write_text("x\n}\n" + "".join(broken) + good + "\n\n}\n")
        found = self.source.read(self.path)
        self.assertEqual((len(found.events()), found.bad_lines), (1, len(broken)))

    def test_content_needs_permission(self):
        self.path.write_text(call().replace('"role":', '"response_text": "made-up reply",\n    "role":'))
        self.assertEqual([self.source.read(self.path, content=mode).model_calls[0].output for mode in ("metadata_only", "no_tool_content")],
                         [None, "made-up reply"])

    def test_zeros_before_the_data_are_skipped_however_many(self):
        """Not every file system gives back whole blocks, or can say where the data begins."""
        block = self.temp.stat().st_blksize
        for zeros in (1, block - 1, block, block + 10, 40 * block + 7):
            for tells in (True, False):
                with self.subTest(zeros=zeros, tells=tells), mock.patch.object(os, "SEEK_DATA", os.SEEK_DATA if tells else -1):
                    self.path.write_bytes(bytes(zeros) + call().encode())
                    follower = module.Follower(self.path)
                    self.assertEqual((len(follower.update().events()), follower.bad_lines), (1, 0))
                    self.path.write_bytes(bytes(zeros))
                    follower = module.Follower(self.path)
                    follower.update()
                    follower.forget([])
                    self.assertEqual(follower.done, zeros)

    def test_a_record_without_a_session(self):
        self.path.write_text(call().replace('"session.id"', '"other"'))
        self.assertEqual(self.source.read(self.path).model_calls[0].session_id, "otlp:unknown")

    def test_which_file_it_is(self):
        self.assertEqual(self.source.find(), [])
        self.path.touch()
        # Nothing is in it, as after it was emptied.
        self.assertEqual(self.source.find(), [])
        self.add(call())
        self.assertEqual((self.source.find(), self.source.source_of(self.path)), ([self.path], self.path))
        self.assertIsNone(self.source.source_of(self.settings))
        self.assertEqual(GeminiCli(self.temp / "gone").find(), [])

    def test_it_counts_only_while_the_files_do(self):
        for chosen, counted in (("files", 1), ("logs", 0), ("off", 0)):
            with self.subTest(chosen):
                self.db = self.store(f"{chosen}.db")
                self.db.use_inputs({"gemini-cli": chosen}, START - SECOND, [self.source])
                self.restart()
                self.path.write_text(call())
                self.assertEqual(self.look(), counted)


class Trimming(OutfileCase):
    @needs_a_lease
    def test_it_is_emptied_once_its_calls_are_saved(self):
        for number in (1, 2, 3):
            self.add(*gemini_outfile()[:2], call(number, number))
            self.assertEqual((self.look(), self.size(), self.saved()), (1, 0, list(range(1, number + 1))))
            self.assertEqual(self.look(), 0)
            if number == 2:
                self.restart()
        self.assertIsNone(self.db.db.execute("SELECT 1 FROM files WHERE path = ? AND size < 0", (str(self.path),)).fetchone())

    @needs_a_lease
    def test_a_run_that_ends_like_the_one_before(self):
        """Same length, and the same end. Only what is before that differs."""
        runs = [whole_run(number) for number in (11, 12, 13, 14)]
        self.assertEqual({(len(run), run[-614:]) for run in runs}, {(len(runs[0]), runs[0][-614:])})
        for number, run in enumerate(runs, 11):
            self.add(run)
            self.assertEqual((self.look(), self.saved(), self.size()), (1, list(range(11, number + 1)), 0))

    def test_a_run_that_ends_like_the_one_before_when_something_else_emptied_it(self):
        with mock.patch.object(module, "_alone", return_value=False), mock.patch.object(module, "_take_out", return_value=False):
            for number in (11, 12, 13):
                # The same file, so its number does not show it.
                with self.path.open("w") as file:
                    file.write(whole_run(number))
                self.assertEqual((self.look(), self.saved()), (1, list(range(11, number + 1))))

    @needs_a_lease
    def test_nothing_is_remembered_of_what_was_taken_out(self):
        for how in ("emptied", "removed", "only its space"):
            with self.subTest(how):
                self.settings.write_text("{}" if how == "removed" else module.NAME)
                self.path.write_text("}\n" + whole_run(5) + call().replace('"attributes": {', "{{") + call()[:50] * (how == "only its space"))
                follower = self.source.follow(self.path)
                fresh = state(module.Follower(self.path))
                follower.forget(follower.update().events())
                self.assertNotEqual(state(follower), fresh)
                with self.path.open("a") if how == "only its space" else contextlib.nullcontext():
                    self.source.clean(self.db, self.now_ns)
                self.assertEqual(self.path.exists() and self.size() > 0, how == "only its space")
                self.assertEqual(state(follower), fresh)
                self.path.unlink(missing_ok=True)

    @needs_a_lease
    def test_a_restart_before_the_session_ends(self):
        for remove in (False, True):
            for command in (False, True):
                with self.subTest(remove=remove, command=command):
                    self.settings.write_text(module.NAME)
                    self.restart()
                    before = len(self.saved())
                    with self.path.open("a") as session:
                        session.write(whole_run(before + 1))
                        session.flush()
                        # The first look takes the data out, which changes the time. The second one finds nothing.
                        for new in (1, 0):
                            self.long_ago()
                            self.assertEqual(self.look(), new)
                    self.assertGreater(self.size(), 0)
                    self.restart()
                    if remove:
                        self.settings.write_text("{}")
                    if command:
                        # As `stintd init` and `stintd service remove` do, which have read nothing.
                        module.trim(self.path, None, remove)
                    else:
                        self.assertEqual(self.look(), 0)
                    self.assertEqual(self.path.exists(), not remove)
                    self.assertEqual(self.path.exists() and self.size(), 0)

    @needs_a_lease
    def test_a_restart_after_the_calls_are_saved_and_before_they_are_taken_out(self):
        self.add(call(1, 1))
        self.long_ago()
        with mock.patch.object(self.source, "clean"):
            self.assertEqual(self.look(), 1)
        self.restart()
        size = self.size()
        # Nobody has read it since, so what is in it is not known to be saved.
        module.trim(self.path, None, True)
        self.assertEqual(self.size(), size)
        # So it is read again, and nothing counts twice.
        self.assertEqual((self.look(), self.look(), self.saved(), self.size()), (0, 0, [1], 0))

    @needs_a_lease
    def test_while_a_session_has_it_open_only_its_space_is_given_back(self):
        """Gemini CLI goes on writing at the end, so the end must stay where it is."""
        big = gemini_outfile()[0].replace("SECRET", "x" * 100_000)
        half = len(big) // 2
        with self.path.open("a") as session:
            def write(text):
                session.write(text)
                session.flush()

            write(big * 3 + call(1, 1) + big[:half])
            before = self.size()
            self.assertEqual((self.look(), self.size()), (1, before))
            self.assertLess(self.on_disk(), 2 * half)
            # The rest of the record that was being written.
            write(big[half:] + call(2, 2))
            self.assertEqual((self.look(), self.saved()), (1, [1, 2]))
            self.assertLess(self.on_disk(), 10_000)
            # A new start has to find where the data begins.
            self.restart()
            write(call(3, 3))
            follower = self.source.follow(self.path)
            self.assertEqual([e.tokens.input for e in follower.update().events()], [3])
            # A quiet one may be forgotten after an hour, because the file says where to begin.
            self.assertEqual((follower.bad_lines, follower.keep), (0, False))
            self.assertGreater(follower.tail.offset, before)
            self.restart()
            self.assertEqual((self.look(), self.saved()), (1, [1, 2, 3]))
            self.assertEqual((self.look(), self.size() > before), (0, True))
            write(big)
        self.assertEqual((self.look(), self.size()), (0, 0))

    def test_nothing_is_written_while_there_is_nothing_new(self):
        with self.path.open("a") as session:
            session.write(call())
            session.flush()
            self.look()
            before = self.path.stat().st_mtime_ns
            with mock.patch.object(module, "_take_out") as take_out:
                self.assertEqual(self.look(), 0)
            self.assertFalse(take_out.called)
            self.assertEqual(self.path.stat().st_mtime_ns, before)

    def test_an_empty_file_is_left_alone(self):
        module.make(self.path)
        self.long_ago()
        before = self.path.stat()
        self.look()
        self.assertEqual((self.path.stat().st_mtime_ns, self.path.stat().st_ctime_ns), (before.st_mtime_ns, before.st_ctime_ns))

    @needs_a_lease
    def test_what_is_not_saved_yet_stays(self):
        # Without tokens, the event is only final after a while.
        unfinished = call(1800, role="utility_router").replace('"input_token_count"', '"other"')
        self.now_ns = START + 1800 * SECOND
        self.add(call(1, 1), unfinished)
        size = self.size()
        self.assertEqual((self.look(0), self.size()), (1, size))
        self.assertEqual((self.look(TURN_SETTLES_NS // SECOND + 1), self.size()), (1, 0))

    @needs_a_lease
    def test_what_could_not_be_saved_stays(self):
        self.add(call())
        size = self.size()
        with mock.patch.object(self.db, "record", side_effect=RuntimeError("made up")), self.assertRaises(RuntimeError):
            self.look()
        self.source.clean(self.db, self.now_ns)
        self.assertEqual(self.size(), size)
        self.assertEqual((self.look(), self.size()), (1, 0))

    @needs_a_lease
    def test_what_arrives_after_it_was_read_stays(self):
        self.add(call(1, 1))
        real = self.source.clean

        def clean(*arguments):
            self.add(call(2, 2))
            real(*arguments)

        with mock.patch.object(self.source, "clean", clean):
            self.assertEqual(self.look(), 1)
        self.assertGreater(self.size(), 0)
        self.assertEqual((self.look(), self.saved(), self.size()), (1, [1, 2], 0))

    def test_another_file_in_its_place_is_not_touched_before_it_is_read(self):
        with self.path.open("a") as session:
            session.write(call(1, 1))
            session.flush()
            self.look()
            size = self.size()
            for number, replaced in ((2, False), (3, True)):
                with self.subTest(replaced=replaced):
                    if replaced:
                        self.path.unlink()
                    # Longer than the first, so its size does not show it.
                    self.path.write_text(call(number, number) * 2)
                    self.source.clean(self.db, self.now_ns)
                    self.assertTrue(self.path.read_text().startswith("{\n"))
                    self.assertGreater(self.size(), size)
                    self.assertEqual(self.look(), 1)
        self.assertEqual(self.saved(), [1, 2, 3])

    @needs_a_lease
    def test_it_is_removed_when_gemini_cli_no_longer_writes_it(self):
        self.settings.write_text("{}")
        for number, restarts in enumerate((False, True), 1):
            with self.subTest(restarts=restarts):
                self.add(call(number, number))
                # A session that began before goes on writing.
                with self.path.open("a"):
                    self.assertEqual(self.look(), 1)
                    self.assertLess(self.on_disk(), 5000)
                    self.assertTrue(self.path.exists())
                if restarts:
                    self.restart()
                self.assertEqual((self.look(), self.path.exists()), (0, False))
        self.add(call(3, 3))
        self.assertEqual((self.look(), self.path.exists()), (1, False))
        # Also an empty one that was never read, and without any settings.
        self.restart()
        self.settings.unlink()
        self.path.touch()
        self.look()
        self.assertFalse(self.path.exists())
        self.settings.write_text(module.NAME)
        self.path.touch()
        self.look()
        self.assertTrue(self.path.exists())

    def test_only_this_user_can_read_it(self):
        """Gemini CLI makes it again if someone removed it, and then others may read it."""
        self.add(call())
        self.path.chmod(0o664)
        self.look()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.path.unlink()
        module.make(self.path)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.path.chmod(0o644)
        module.make(self.path)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_a_link_is_read_but_what_it_points_to_is_not_changed(self):
        other = self.temp / "other.log"
        other.write_text(call())
        other.chmod(0o644)
        self.path.symlink_to(other)
        self.assertEqual(self.look(), 1)
        self.assertEqual((other.read_text(), stat.S_IMODE(other.stat().st_mode)), (call(), 0o644))
        with self.assertRaises(OSError):
            module.make(self.path)

    def test_a_system_that_cannot_do_any_of_this_still_counts_once(self):
        with mock.patch.object(module.fcntl, "F_SETLEASE", -1, create=True), mock.patch.object(module, "_take_out"), \
                mock.patch.object(os, "SEEK_DATA", -1):
            self.add(call(1, 1))
            self.assertEqual(self.look(), 1)
            size = self.size()
            self.assertGreater(size, 0)
            self.add(call(2, 2))
            self.assertEqual(self.look(), 1)
            self.restart()
            self.add(call(3, 3))
            self.assertEqual((self.look(), self.saved()), (1, [1, 2, 3]))
            self.assertGreater(self.size(), size)

    def test_where_space_cannot_be_given_back_it_keeps_its_place(self):
        """Or it would read the whole file again at every look."""
        refuses = mock.Mock(fallocate64=mock.Mock(return_value=-1))
        for name, libc in (("no such function", object()), ("the file system refuses", refuses)):
            with (self.subTest(name), self.path.open("w") as session,
                  mock.patch.object(module.ctypes, "CDLL", return_value=libc)):
                session.write(call(1, 1))
                session.flush()
                self.look()
                self.assertEqual(self.source._telemetry.tail.offset, self.size())

    @needs_a_lease
    def test_a_program_that_opens_it_meanwhile_waits_and_ends_nothing(self):
        self.path.touch()
        handle = os.open(self.path, os.O_RDWR)
        try:
            self.assertTrue(module._alone(handle))
            # It would wait, if it were not asked not to. This process is told, and must survive that.
            with self.assertRaises(BlockingIOError):
                os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_NONBLOCK)
        finally:
            os.close(handle)
        with self.path.open("a"):
            handle = os.open(self.path, os.O_RDWR)
            try:
                self.assertFalse(module._alone(handle))
            finally:
                os.close(handle)


if __name__ == "__main__":
    unittest.main()
