"""The fault-injection script, run on small made-up projects. It never runs stintd's own tests here."""

import ast
import contextlib
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import plant_faults  # noqa: E402

SHOP = """\
FREE_FROM = 50


def shipping(total):
    if total >= FREE_FROM:
        return 0
    return 4


def unused(total):
    return total == 7
"""
# Notices every fault in shipping(), and none in unused().
TESTS = """\
import unittest

from shop import shipping


class Shipping(unittest.TestCase):
    def test_shipping(self):
        self.assertEqual([shipping(n) for n in (49, 50, 51)], [4, 0, 0])
"""


def faults(source, file="shop.py"):
    return plant_faults.find_faults(file, source)


def changes(source):
    return {f.after.strip() for f in faults(source)}


class Project(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "project"
        self.write("src/shop.py", SHOP)
        self.write("tests/test_shop.py", TESTS)
        self.git("init", "-q", "-b", "main")
        self.commit()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def git(self, *args):
        # Without maintenance, which goes on in the background after a commit and changes files.
        subprocess.run(["git", "-C", self.root, "-c", "user.name=Example", "-c", "user.email=me@example.com",
                        "-c", "commit.gpgsign=false", "-c", "maintenance.auto=false", *args], check=True, capture_output=True)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "test: example")

    def run_tool(self, *args, files=("src/shop.py",)):
        out, self.progress = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(self.progress):
            code = plant_faults.main([*(str(self.root / f) for f in files), *args], root=self.root)
        return code, out.getvalue()

    def ids(self, line):
        return [f.id for f in faults((self.root / "src/shop.py").read_text(encoding="utf-8"), "src/shop.py")
                if f.line == line]

    def contents(self):
        return {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}


class Runs(Project):
    def test_missed_faults_are_listed_and_the_exit_code_is_0(self):
        before = self.contents()
        code, text = self.run_tool("--max-faults", "50")
        self.assertEqual(code, 0)
        self.assertIn("The tests missed **2 of 7** faults", text)
        self.assertIn("src/shop.py:11\n\n```diff\n-    return total == 7\n+    return total != 7\n```", text)
        self.assertIn("+    return total == 8\n", text)
        self.assertNotIn("FREE_FROM", text)
        # The working tree was only read, down to its caches.
        self.assertEqual(self.contents(), before)

    def test_nothing_is_planted_when_the_unchanged_code_fails(self):
        self.write("src/shop.py", SHOP.replace("return 4", "return 5"))
        summary = self.root / "summary.md"
        code, text = self.run_tool("--summary", str(summary))
        self.assertEqual(code, 1)
        self.assertIn("Stopped: the tests fail on the unchanged code", text)
        # Only when asked.
        self.assertNotIn("::error", text)
        self.assertNotIn("missed", text)
        self.assertIn("AssertionError", self.progress.getvalue())
        self.assertNotIn("caught", self.progress.getvalue())
        self.assertIn("Stopped", summary.read_text(encoding="utf-8"))

    def test_the_result_can_be_an_annotation(self):
        def last(*args, **options):
            code, text = self.run_tool("--annotate", *args, **options)
            return code, text.splitlines()[-1]

        self.assertEqual(last("--max-faults", "50"), (
            0, "::notice title=Planted faults::The tests missed 2 of 7 faults planted in these files. "
               "Caught: 5, timed out: 0, crashed: 0, marked harmless: 0."))
        self.assertEqual(last(files=()), (
            0, "::notice title=Planted faults::There is nothing to plant a fault in: no code that this covers is "
               "in these files."))
        self.write("src/shop.py", SHOP.replace("return 4", "return 5"))
        self.assertEqual(last(), (
            1, "::error title=Planted faults::Stopped: the tests fail on the unchanged code. "
               "No faults were planted, because every one would look caught."))
        code, line = last("--base", "nowhere")
        self.assertEqual(code, 2)
        self.assertTrue(line.startswith("::error title=Planted faults::Stopped: git merge-base failed"), line)

    def test_an_annotation_is_one_line(self):
        self.assertEqual(plant_faults.annotation(2, "## Planted faults\n\n**Stopped:** 5%\r\nof `a`\n"),
                         "::error title=Planted faults::Stopped: 5%25%0D%0Aof a")
        # All of a problem, but only the result of a report.
        text = "## Planted faults\n\n**Stopped:** git failed\n\nhint: fetch it\n"
        self.assertEqual(plant_faults.annotation(2, text),
                         "::error title=Planted faults::Stopped: git failed%0A%0Ahint: fetch it")
        self.assertEqual(plant_faults.annotation(0, text), "::notice title=Planted faults::Stopped: git failed")

    def test_unchanged_code_that_takes_too_long_is_not_a_pass(self):
        self.write("tests/test_shop.py", TESTS + "\n    def test_slow(self):\n        import time\n        time.sleep(60)\n")
        for option, problem in (("--timeout", "take longer than 1 seconds"),
                                ("--budget", "take longer than the budget of 1 seconds")):
            with self.subTest(option):
                code, text = self.run_tool(option, "1", "--annotate")
                self.assertEqual(code, 1)
                self.assertIn(f"**Stopped: the tests {problem} on the unchanged code.**", text)
                self.assertIn(f"\n::error title=Planted faults::Stopped: the tests {problem}", text)
                self.assertNotIn("missed", text)

    @unittest.skipUnless(sys.platform == "linux", "reads its peak of memory in /proc/self/status")
    def test_many_threads_fit_in_the_memory_limit(self):
        # Like the connections of the receiver's tests, which once stopped every run.
        self.write("tests/test_shop.py", TESTS + """
    def test_threads(self):
        import threading
        go, ready = threading.Event(), threading.Barrier(41, timeout=10)

        def work():
            [bytes(2000) for _ in range(50)]
            ready.wait()
            go.wait()

        threads = [threading.Thread(target=work, daemon=True) for _ in range(40)]
        for thread in threads:
            thread.start()
        ready.wait()
        go.set()
        for thread in threads:
            thread.join()
        with open("/proc/self/status") as status:
            peak = next(int(line.split()[1]) for line in status if line.startswith("VmPeak"))
        self.assertLess(peak, 1 << 20)
""")
        self.assertEqual(self.run_tool("--max-faults", "1")[0], 0, self.progress.getvalue())

    def test_a_project_without_tests_is_not_a_pass(self):
        self.write("tests/test_shop.py", "")
        self.assertEqual(self.run_tool()[0], 1)

    def test_a_project_that_skips_every_test_is_not_a_pass(self):
        self.write("tests/test_shop.py", TESTS.replace("class", "@unittest.skip('made up')\nclass"))
        self.assertEqual(self.run_tool()[0], 1)

    def test_only_whole_tests_count_as_skipped(self):
        skip = "raise unittest.SkipTest('made up')"
        skipped_class = f"""
class Skipped(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        {skip}

    def test_skipped(self):
        pass
"""
        skipped_module = f"import unittest\n\ndef setUpModule():\n    {skip}\n" + skipped_class
        subtest = f"""
class Partly(unittest.TestCase):
    def test_partly(self):
        with self.subTest():
            {skip}
"""
        for name, text, code in (
            ("only a skipped class", "import unittest\n" + skipped_class, 1),
            ("only a skipped module", skipped_module, 1),
            ("a skipped class and a test", TESTS + skipped_class, 0),
            ("a skipped subtest", "import unittest\n" + subtest, 0),
        ):
            with self.subTest(name):
                self.write("tests/test_shop.py", text)
                self.assertEqual(self.run_tool("--max-faults", "1")[0], code, self.progress.getvalue())
        # A skipped module beside a test.
        self.write("tests/test_shop.py", TESTS)
        self.write("tests/test_skipped.py", skipped_module)
        self.assertEqual(self.run_tool("--max-faults", "1")[0], 0)

    def test_a_fault_that_breaks_an_import_is_caught(self):
        self.write("src/shop.py", "READY = True\nif not READY:\n    raise ImportError('made up')\n")
        self.write("tests/test_shop.py", "import unittest\nimport shop\n\nclass Shop(unittest.TestCase):\n"
                                         "    def test_shop(self):\n        pass\n")
        code, text = self.run_tool()
        self.assertEqual(code, 0)
        self.assertIn("Caught: 2, timed out: 0, crashed: 0", text)

    def test_the_tests_run_as_with_unittest_but_with_limits(self):
        self.write("helper.py", "")
        self.write("tests/test_shop.py", f"""\
import os, resource, unittest

class Run(unittest.TestCase):
    def test_run(self):
        os.chdir("/")
        import helper
        if {sys.platform != "darwin"}:
            self.assertEqual(resource.getrlimit(resource.RLIMIT_AS)[0], {plant_faults.MAX_MEMORY})
        self.assertEqual(resource.getrlimit(resource.RLIMIT_FSIZE)[0], {plant_faults.MAX_FILE})
""")
        self.assertEqual(self.run_tool("--max-faults", "1")[0], 0, self.progress.getvalue())

    def test_a_socket_fits_in_the_temporary_folder_of_macos(self):
        """Its name is long there, and the path of a socket has little room."""
        self.write("tests/test_shop.py", """\
import os, tempfile, unittest

class Run(unittest.TestCase):
    def test_run(self):
        with tempfile.TemporaryDirectory(prefix="stintd-tests-") as temp:
            self.assertLessEqual(len(os.path.join(os.path.realpath(temp), "stintd.sock")), 103)
""")
        usual = self.root.parent / ("x" * 50)
        usual.mkdir()
        with mock.patch.object(tempfile, "tempdir", str(usual)), mock.patch.object(plant_faults.sys, "platform", "darwin"):
            self.assertEqual(self.run_tool("--max-faults", "1")[0], 0, self.progress.getvalue())

    def test_a_fault_that_only_skips_tests_is_missed(self):
        # Nobody would notice: the tests still pass.
        self.write("src/shop.py", "READY = True\n")
        self.write("tests/test_shop.py", """\
import unittest
import shop

class Shop(unittest.TestCase):
    def test_always(self):
        pass

    @unittest.skipUnless(shop.READY, "not ready")
    def test_ready(self):
        pass
""")
        self.assertIn("missed **1 of 1**", self.run_tool()[1])

    def test_the_faults_run_in_a_copy_with_an_empty_home(self):
        self.write("tests/test_where.py", f"""\
import os, unittest
from pathlib import Path
import shop

class Where(unittest.TestCase):
    def test_where(self):
        copy = Path.cwd()
        self.assertNotIn(Path({str(self.root)!r}), [copy, *copy.parents])
        self.assertEqual(Path(shop.__file__), copy / "src" / "shop.py")
        self.assertEqual(list(Path.home().iterdir()), [])
        self.assertNotIn("SECRET_TOKEN", os.environ)
        self.assertFalse(Path("tests/test_plant_faults.py").exists())
""")
        self.write("tests/test_plant_faults.py", "raise SystemExit(3)\n")
        with mock.patch.dict("os.environ", SECRET_TOKEN="made-up"):
            code, text = self.run_tool("--max-faults", "1")
        self.assertEqual(code, 0, self.progress.getvalue())

    def test_the_same_seed_gives_the_same_report(self):
        first = self.run_tool("--max-faults", "3", "--seed", "4", "--jobs", "2")
        self.assertEqual(self.run_tool("--max-faults", "3", "--seed", "4"), first)
        self.assertIn("Seed 4 picked 3 of the 7 faults", first[1])

    def test_a_harmless_fault_is_listed_apart_and_not_run(self):
        first, second = self.ids(11)
        self.write("src/other.py", "")
        self.write(plant_faults.HARMLESS, json.dumps({
            first: {"file": "src/shop.py", "reason": "nothing calls it"},
            "0000000000": {"file": "src/shop.py", "reason": "the line is gone"},
            "1111111111": {"file": "src/other.py", "reason": "not looked at"}}))
        code, text = self.run_tool("--max-faults", "50")
        self.assertEqual(code, 0)
        self.assertIn("missed **1 of 6**", text)
        self.assertIn("marked harmless: 1.", text)
        self.assertIn("picked 6 of the 6 faults that are not marked", text)
        self.assertIn(f"- `{first}` src/shop.py:11: nothing calls it", text)
        self.assertNotIn(first, self.progress.getvalue())
        self.assertIn(f"`{second}` src/shop.py:11\n\n```diff", text)
        self.assertIn("match no fault any more: `0000000000`\n", text)

    def test_a_harmless_mark_needs_a_reason(self):
        for mark in ({"file": "src/shop.py"}, {"file": "src/shop.py", "reason": " "}, "fine"):
            with self.subTest(mark=mark):
                self.write(plant_faults.HARMLESS, json.dumps({"0000000000": mark}))
                code, text = self.run_tool()
                self.assertEqual(code, 2)
                self.assertIn("needs a file and a reason", text)

    def test_one_fault_can_be_tried_again(self):
        code, text = self.run_tool("--fault", self.ids(11)[0])
        self.assertEqual(code, 0)
        self.assertIn("missed **1 of 1**", text)
        self.assertNotIn("Seed", text)
        self.assertEqual(self.run_tool("--fault", "0000000000")[0], 2)

    def test_a_hang_and_a_crash_are_not_caught_or_missed(self):
        self.write("src/shop.py", "HANG = False\nCRASH = False\n")
        self.write("tests/test_shop.py", """\
import os, time, unittest
import shop

class Shop(unittest.TestCase):
    def test_shop(self):
        if shop.HANG:
            time.sleep(60)
        if shop.CRASH:
            print("Ran 1 test in 0.001s\\n\\nOK", flush=True)
            os._exit(0)
""")
        code, text = self.run_tool("--timeout", "3", "--jobs", "2")
        self.assertEqual(code, 0)
        self.assertIn("missed **0 of 2**", text)
        self.assertIn("Caught: 0, timed out: 1, crashed: 1", text)
        self.assertRegex(text, r"(?s)### Timed out.*\+HANG = True.*### Crashed.*\+CRASH = True")

    def test_a_harmless_mark_must_name_the_right_file(self):
        self.write("src/other.py", "")
        self.write(plant_faults.HARMLESS, json.dumps({
            self.ids(11)[0]: {"file": "src/other.py", "reason": "nothing calls it"}}))
        code, text = self.run_tool()
        self.assertEqual(code, 2)
        self.assertIn("is a fault in src/shop.py, not src/other.py", text)

    def test_a_damaged_harmless_file_is_refused(self):
        for content, problem in (("{", "not valid JSON"), ("[]", "must be an object")):
            with self.subTest(content=content):
                self.write(plant_faults.HARMLESS, content)
                code, text = self.run_tool()
                self.assertEqual(code, 2)
                self.assertIn(problem, text)

    def test_nothing_runs_when_every_fault_is_harmless(self):
        self.write("src/shop.py", "SIZE = 1\n")
        self.write(plant_faults.HARMLESS, json.dumps({
            self.ids(1)[0]: {"file": "src/shop.py", "reason": "made up"}}))
        code, text = self.run_tool()
        self.assertEqual((code, self.progress.getvalue()), (0, ""))
        self.assertIn("marked harmless: 1.", text)
        self.assertIn("src/shop.py:1: made up", text)

    def test_unfinished_code_is_refused(self):
        for source in ("x = (1\n", "x = 1 +\n", 'x = """\n'):
            with self.subTest(source=source):
                self.write("src/shop.py", source)
                code, text = self.run_tool()
                self.assertEqual(code, 2)
                self.assertIn("src/shop.py cannot be parsed", text)

    def test_files_that_cannot_be_used_are_refused(self):
        self.write("../outside.py", "A = 1\n")
        self.write("notes.txt", "A = 1\n")
        self.write(".gitignore", "ignored.py\n")
        self.write("ignored.py", "A = 1\n")
        self.write(plant_faults.OWN_TESTS, "A = 1\n")
        for file, problem in (("../outside.py", "not a Python file"), ("notes.txt", "not a Python file"),
                              ("missing.py", "not a Python file"), ("ignored.py", "git ignores"),
                              (plant_faults.OWN_TESTS, "left out of the copy")):
            with self.subTest(file=file):
                code, text = self.run_tool(files=(file,))
                self.assertEqual(code, 2)
                self.assertIn(problem, text)

    def test_a_linked_file_is_not_written_through(self):
        real = self.root / "real.py"
        self.write("real.py", "LIMIT = 5\n")
        # Without this file, Python would prefer an installed stintd, as on GitHub.
        self.write("src/stintd/__init__.py", "")
        (self.root / "src/stintd/mask.py").symlink_to(real)
        self.write("tests/test_shop.py", """\
import unittest
from stintd.mask import LIMIT

class Mask(unittest.TestCase):
    def test_limit(self):
        self.assertEqual(LIMIT, 5)
""")
        # The fault is where the tests import it from, by default and when the link is named.
        for files in ((), ("src/stintd/mask.py",)):
            with self.subTest(files=files):
                code, text = self.run_tool(files=files)
                self.assertEqual(code, 0)
                self.assertIn("Caught: 1,", text)
                self.assertIn("src/stintd/mask.py:1", self.progress.getvalue())
                self.assertEqual(real.read_text(encoding="utf-8"), "LIMIT = 5\n")

    def test_a_linked_folder_is_refused(self):
        self.write("../elsewhere/mask.py", "LIMIT = 5\n")
        (self.root / "src/stintd").symlink_to(self.root.parent / "elsewhere")
        code, text = self.run_tool(files=())
        self.assertEqual(code, 2)
        self.assertIn("linked folder", text)

    def test_only_the_end_of_long_output_is_kept(self):
        self.write("tests/test_shop.py", "print('x' * 100_000, flush=True)\nraise ValueError('the end')\n")
        self.assertEqual(self.run_tool()[0], 1)
        self.assertIn("the end", self.progress.getvalue())
        self.assertLess(len(self.progress.getvalue()), 5000)

    def test_faults_past_the_budget_are_counted_as_not_tried(self):
        with self.out_of_time_after(1):
            code, text = self.run_tool("--max-faults", "3", "--annotate")
        self.assertEqual(code, 0)
        self.assertRegex(text, r"missed \*\*[01] of 1\*\*")
        self.assertIn("**2 were not tried**", text)
        self.assertRegex(text, r"\n::notice .*, marked harmless: 0, not tried: 2\.\n")

    def test_a_budget_without_any_fault_is_not_a_pass(self):
        with self.out_of_time_after(0):
            code, text = self.run_tool("--max-faults", "3", "--annotate")
        self.assertEqual(code, 1)
        self.assertIn("**Stopped: the budget of 600 seconds ran out before any fault was planted.**", text)
        self.assertIn("\n::error title=Planted faults::Stopped: the budget", text)
        self.assertNotIn("missed", text)

    @contextlib.contextmanager
    def out_of_time_after(self, count):
        """Let only this many faults run."""
        run, planted = plant_faults.Runner.run, []

        def late(runner, fault=None):
            if fault:
                if len(planted) == count:
                    runner.deadline = 0
                planted.append(fault)
            return run(runner, fault)

        with mock.patch.object(plant_faults.Runner, "run", late):
            yield


class ChangedLines(Project):
    def setUp(self):
        super().setUp()
        self.git("switch", "-q", "-c", "feature")

    def test_only_changed_lines_get_faults(self):
        # main moves on too, which is not this branch's change.
        self.git("switch", "-q", "main")
        self.write("src/shop.py", SHOP.replace("FREE_FROM = 50", "FREE_FROM = 50  # euro"))
        self.commit()
        self.git("switch", "-q", "feature")
        self.write("src/shop.py", SHOP.replace("total == 7", "total == 9"))
        self.write("README.md", "++ b/src/shop.py\n")
        self.commit()
        code, text = self.run_tool("--base", "main", files=())
        self.assertEqual(code, 0)
        # The made-up project has none of stintd's modules.
        self.assertIn("no code that this covers is in the lines changed since `main`", text)
        code, text = self.run_tool("--base", "main")
        self.assertIn("missed **2 of 2**", text)
        self.assertEqual(set(re.findall(r"src/shop\.py:(\d+)", text)), {"11"})

    def test_default_files_are_the_target_modules(self):
        self.write("src/stintd/mask.py", "LIMIT = 5\n")
        self.write("src/stintd/cli.py", "WIDTH = 5\n")
        code, text = self.run_tool("--base", "main", files=())
        self.assertIn("missed **1 of 1**", text)
        self.assertIn("src/stintd/mask.py:1", text)

    def test_no_changed_lines_means_no_test_runs(self):
        with mock.patch.object(plant_faults, "snapshot") as snapshot:
            code, text = self.run_tool("--base", "main")
        snapshot.assert_not_called()
        self.assertEqual((code, self.progress.getvalue()), (0, ""))
        self.assertIn("nothing to plant", text)

    def test_lines_are_found_whatever_they_look_like(self):
        self.write("src/shop.py", SHOP.replace("    return 4\n", "    return (4\n++ 1\n-- 1)\n"))
        self.git("mv", "tests/test_shop.py", "tests/test_renamed.py")
        self.write("src/new.py", "A = 1\nB = 2\n")
        # Not asked for, so not read.
        (self.root / "src/broken.py").symlink_to("nowhere")
        changed = plant_faults.changed_lines(self.root, "main", ["src/new.py"])
        self.assertEqual(changed["src/shop.py"], {7, 8, 9})
        self.assertLessEqual({1, 2}, changed["src/new.py"])
        self.assertNotIn("tests/test_renamed.py", changed)
        self.assertNotIn("src/broken.py", changed)

    def test_merging_main_adds_none_of_its_lines(self):
        self.write("src/shop.py", SHOP.replace("total == 7", "total == 9"))
        self.commit()
        self.git("switch", "-q", "main")
        self.write("src/shop.py", SHOP.replace("FREE_FROM = 50", "FREE_FROM = 60"))
        self.commit()
        self.git("switch", "-q", "feature")
        self.git("merge", "-q", "--no-edit", "main")
        self.assertEqual(plant_faults.changed_lines(self.root, "main", []), {"src/shop.py": {11}})

    def test_deleted_lines_have_no_faults_but_show_stale_marks(self):
        self.write("src/gone.py", "A = 1\n")
        self.commit()
        self.write(plant_faults.HARMLESS, json.dumps({
            "0000000000": {"file": "src/shop.py", "reason": "the line is gone"},
            "1111111111": {"file": "src/gone.py", "reason": "the file is gone"}}))
        self.git("branch", "-f", "base")
        self.write("src/shop.py", SHOP.partition("\n\ndef unused")[0] + "\n")
        (self.root / "src/gone.py").unlink()
        self.assertEqual(plant_faults.changed_lines(self.root, "base", [])["src/shop.py"], set())
        code, text = self.run_tool("--base", "base")
        self.assertEqual((code, self.progress.getvalue()), (0, ""))
        self.assertIn("nothing to plant", text)
        self.assertIn("match no fault any more: `0000000000`, `1111111111`", text)

    def test_an_unknown_base_is_refused(self):
        code, text = self.run_tool("--base", "nowhere")
        self.assertEqual(code, 2)
        self.assertIn("merge-base failed", text)


class Faults(unittest.TestCase):
    def test_each_kind_of_fault(self):
        for source, expected in {
            "a < b": {"a <= b"},
            "a >= b": {"a > b"},
            "a is not b": {"a is b"},
            "a not in b": {"a in b"},
            "(a) < b == c": {"(a) <= b == c", "(a) < b != c"},
            "a and b or c": {"a or b or c", "a and b and c"},
            "not (a)": {"(a)"},
            "x = True": {"x = False"},
            "x = 0.5": {"x = 1.5"},
            "x = (1e20, 1e+20, 1e309)": set(),
            f"x = {2 ** 1024}": {f"x = {2 ** 1024 + 1}"},
            "a // b": {"a * b"},
            "a += b": {"a -= b"},
            "é + b": {"é - b"},
            "x if a else b": {"x if not (a) else b"},
            "[x for x in a if x]": {"[x for x in a if not (x)]"},
            # Text, and an f-string's insides, stay as they are.
            "x = '1 < 2'": set(),
            "x = f'{a + 1}'": set(),
            "x: int | None = None": set(),
        }.items():
            with self.subTest(source=source):
                self.assertEqual(changes(source), expected)

    def test_a_condition_is_negated_once(self):
        self.assertEqual(changes("if a:\n    pass"), {"if not (a):"})
        self.assertEqual(changes("if not a:\n    pass"), {"if a:"})
        self.assertEqual(changes("if a == b:\n    pass"), {"if a != b:"})
        self.assertEqual(changes("for a in b:\n    continue"), {"break"})

    def test_every_fault_in_a_real_module_is_one_line_and_still_python(self):
        source = (ROOT / "src/stintd/wire.py").read_text(encoding="utf-8")
        lines, found = source.split("\n"), faults(source)
        self.assertGreater(len(found), 20)
        for fault in found:
            with self.subTest(fault=fault):
                self.assertEqual(fault.before, lines[fault.line - 1])
                self.assertNotEqual(fault.before, fault.after)
                ast.parse("\n".join([*lines[:fault.line - 1], fault.after, *lines[fault.line:]]))

    def test_ids_are_unique_and_survive_a_change_elsewhere(self):
        source = "def f(a):\n    x = 1\n    x = 1\n\n\ndef g(a):\n    x = 1\n"
        ids = [f.id for f in faults(source)]
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual([f.id for f in faults("import os\n\n" + source)], ids)
        self.assertNotEqual([f.id for f in faults(source, "other.py")], ids)

    def test_the_seed_chooses(self):
        found = faults("\n".join(f"x{n} = {n}" for n in range(50)))
        chosen = plant_faults.pick(found, 1, 5)
        self.assertEqual(plant_faults.pick(found[::-1], 1, 5), chosen)
        self.assertNotEqual(plant_faults.pick(found, 2, 5), chosen)


class Settings(unittest.TestCase):
    def test_every_target_exists_and_every_parser_is_one(self):
        for file in plant_faults.TARGET_FILES:
            self.assertTrue((ROOT / file).is_file(), file)
        source = (ROOT / "src/stintd/sources.py").read_text(encoding="utf-8")
        read_with = set(re.findall(r"^from stintd\.(\w+) import", source, re.M)) - {"settings"}
        self.assertLessEqual(read_with, set(plant_faults.TARGETS["parsers"]))

    def test_github_shows_a_run_that_planted_nothing_as_failed(self):
        workflow = (ROOT / ".github/workflows/faults.yml").read_text(encoding="utf-8")
        self.assertIn(" --annotate ", workflow)
        # On the job, the check turns red and the workflow run stays green. On a step, both would stay green.
        # Neither blocks a pull request, because the ruleset does not require this check.
        self.assertEqual(re.findall(r"^( *)continue-on-error: true$", workflow, re.M), ["    "])

    def test_the_checked_in_harmless_file_is_valid(self):
        marks = plant_faults.load_harmless(ROOT)
        known = {file: {fault.id for fault in faults((ROOT / file).read_text(encoding="utf-8"), file)}
                 for file in {mark["file"] for mark in marks.values()}}
        stale = {name: mark["file"] for name, mark in marks.items() if name not in known[mark["file"]]}
        self.assertEqual(stale, {}, "no such fault in these files")


if __name__ == "__main__":
    unittest.main()
