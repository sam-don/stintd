#!/usr/bin/env python3
"""Plant small faults in a copy of the code, and report the ones the tests miss.

    python3 tools/plant_faults.py src/stintd/pricing.py    # anywhere in one file
    python3 tools/plant_faults.py --base origin/main       # only on lines this branch changed
    python3 tools/plant_faults.py --fault 1a2b3c4d5e       # one fault again, after adding a test

The working tree is only read. Every test run gets a fresh copy of it, with an empty
home folder. The unchanged code is tested first, and nothing is planted if that fails,
because then every fault would look caught.

Missed faults never change the exit code. It is 1 when there were faults to plant but none
was tried, because the unchanged code fails its tests or the time ran out. It is 2 for a
mistake in the options or in tools/harmless_faults.json.
"""

import argparse
import ast
import hashlib
import io
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tokenize
from bisect import bisect_left
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# {fault id: {"file": ..., "reason": ...}}
HARMLESS = "tools/harmless_faults.json"
# The tests of this script say nothing about stintd, so they are left out of the copy.
OWN_TESTS = "tests/test_plant_faults.py"

# Where a silent mistake means wrong, lost, or leaked data. A test checks that every
# module sources.py reads agents with is listed.
TARGETS = {
    # From saved events to a backend: the queue, its totals, both encodings, and the requests.
    "delivery": ("otlp", "otlp_proto", "sender", "store", "sync"),
    # Also which content an event may keep, and how its tokens add up.
    "masking": ("mask", "events"),
    "pricing": ("pricing",),
    # Every module that reads an agent's files, and the helpers they share.
    "parsers": (
        "antigravity", "claude_state", "claude_transcript", "codex", "copilot", "gemini_cli", "gemini_outfile", "grok",
        "grok_app", "grok_sdk", "opencode", "transcript", "wire", "orchestrator", "herdr", "processes", "t3code", "source", "registry", "guard",
        # What the operating system says about their processes and locks. Most tests of platforms/macos need a Mac, and
        # this runs on Linux, so nearly every fault there would be missed.
        "platforms/__init__", "platforms/linux",
        # What other programs send, from its bytes to events.
        "otlp_in", "otlp_rows", "otlp_source",
    ),
    "receiver": ("inputs", "receiver", "gemini_telemetry"),
    "hooks": ("hook",),
    # Which folders the installed service reads. Its own are in platforms/linux.
    "service": ("installing", "systemd"),
}
TARGET_FILES = tuple(f"src/stintd/{name}.py" for names in TARGETS.values() for name in names)

SWAPS = {
    "<": "<=", "<=": "<", ">": ">=", ">=": ">", "==": "!=", "!=": "==",
    "is": "is not", "is not": "is", "in": "not in", "not in": "in",
    "and": "or", "or": "and",
    "+": "-", "-": "+", "*": "/", "/": "*", "//": "*", "+=": "-=", "-=": "+=",
}
# Swapping these already negates the comparison.
EQUALITY = (ast.Eq, ast.NotEq, ast.Is, ast.IsNot, ast.In, ast.NotIn)
# Before Python 3.12, positions inside an f-string are wrong.
FORMATTED = tuple(getattr(ast, name) for name in ("JoinedStr", "TemplateStr") if hasattr(ast, name))

# For a fault that loops: how much memory it may reserve, and how large a file it may write.
# This counts memory that is reserved but not used. The tests reserve about 0.4 GiB.
MAX_MEMORY = 2 << 30
# By default, glibc reserves another 64 MiB for each thread that allocates, up to 8 times per
# processor. The 32 connections of the receiver's tests then reserve over 2 GiB, and use 40 MiB.
MALLOC_ARENAS = 1
MAX_FILE = 64 << 20
# How much of a test run's output to keep, from its end.
MAX_OUTPUT = 4000

# Runs the tests like `python -m unittest`, and saves the result, so that nothing has to be
# read from output that the code under test can also write to.
RUN_TESTS = """\
import json, os, resource, sys, unittest

class Result(unittest.TextTestResult):
    current, skips = None, 0

    def startTest(self, test):
        super().startTest(test)
        self.current = test

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        # Not for a subtest, or a class or module that was never started.
        if test is self.current:
            self.current = None
            self.skips += 1

class Runner(unittest.TextTestRunner):
    resultclass = Result

path, *limits = sys.argv[1:]
for kind, most in zip((resource.RLIMIT_AS, resource.RLIMIT_FSIZE), map(int, limits)):
    most = min([most, *(limit for limit in resource.getrlimit(kind) if limit != resource.RLIM_INFINITY)])
    # macOS refuses a limit of memory below what it reserves for every program, which is more than any test needs.
    if kind != resource.RLIMIT_AS or sys.platform != "darwin":
        resource.setrlimit(kind, (most, most))
sys.argv = ["python -m unittest", "discover", "-s", "tests", "--failfast"]
# As with -m, so that imports still work after a test changes folder.
sys.path[0] = os.getcwd()
result = unittest.main(module=None, testRunner=Runner, exit=False).result
with open(path, "w") as file:
    json.dump({"ok": result.wasSuccessful(), "ran": result.testsRun - result.skips}, file)
sys.exit(not result.wasSuccessful())
"""


class Problem(Exception):
    """A mistake in how the script was called."""


class Stopped(Exception):
    """The user pressed Ctrl-C."""


@dataclass(frozen=True)
class Fault:
    id: str
    file: str
    line: int
    # The whole line, before and after.
    before: str
    after: str


def find_faults(file, source):
    """Every fault that can be planted in this source, in order."""
    # First, because it refuses unfinished code with a SyntaxError.
    tree = ast.parse(source)
    lines = source.split("\n")
    tokens = [t for t in tokenize.generate_tokens(io.StringIO(source).readline)
              if t.type in (tokenize.OP, tokenize.NAME)]
    starts = [t.start for t in tokens]
    edits = []

    def place(line, column):
        # ast counts bytes, tokenize counts characters.
        return line, len(lines[line - 1].encode()[:column].decode())

    def start(node):
        return place(node.lineno, node.col_offset)

    def end(node):
        return place(node.end_lineno, node.end_col_offset)

    def edit(scope, first, last, text):
        if first[0] == last[0]:
            edits.append((first, last, text, ".".join(scope)))

    def swap(scope, left, right):
        """Swap the operator between two operands."""
        found = [t for t in tokens[bisect_left(starts, end(left)):bisect_left(starts, start(right))]
                 if t.string not in "()"]
        operator = " ".join(t.string for t in found)
        if operator in SWAPS:
            edit(scope, found[0].start, found[-1].end, SWAPS[operator])

    def visit(node, scope):
        if isinstance(node, FORMATTED):
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = (*scope, node.name)
        elif isinstance(node, ast.Constant):
            if isinstance(node.value, bool):
                edit(scope, start(node), end(node), str(not node.value))
            # Adding 1 to a very large float changes nothing.
            elif isinstance(node.value, int) or (
                    isinstance(node.value, float) and math.isfinite(node.value) and node.value + 1 != node.value):
                edit(scope, start(node), end(node), str(node.value + 1))
        elif isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            for left, right in zip(operands, operands[1:]):
                swap(scope, left, right)
        elif isinstance(node, ast.BoolOp):
            for left, right in zip(node.values, node.values[1:]):
                swap(scope, left, right)
        elif isinstance(node, ast.BinOp):
            swap(scope, node.left, node.right)
        elif isinstance(node, ast.AugAssign):
            swap(scope, node.target, node.value)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            first = start(node)
            following = starts[bisect_left(starts, first) + 1:][:1]
            operand = min([start(node.operand), *following])
            edit(scope, first, operand, "")
        elif isinstance(node, ast.Continue):
            edit(scope, start(node), end(node), "break")
        for test in [node.test] if isinstance(node, (ast.If, ast.IfExp)) else getattr(node, "ifs", ()):
            negated = isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
            equality = isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], EQUALITY)
            if not (negated or equality or isinstance(test, ast.Constant)):
                text = lines[test.lineno - 1][start(test)[1]:end(test)[1]]
                edit(scope, start(test), end(test), f"not ({text})")
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, ())
    faults, seen = [], Counter()
    for (line, first), (_, last), text, scope in sorted(set(edits)):
        before = lines[line - 1]
        after = before[:first] + text + before[last:]
        # Without the line number, so a change elsewhere in the file keeps the id.
        key = "\0".join((file, scope, before.strip(), after.strip()))
        seen[key] += 1
        name = hashlib.sha256(f"{key}\0{seen[key]}".encode()).hexdigest()[:10]
        faults.append(Fault(name, file, line, before, after))
    return faults


def pick(faults, seed, limit):
    """Choose by hash, so a fault keeps its place when others come or go."""
    order = sorted(faults, key=lambda f: hashlib.sha256(f"{seed}:{f.id}".encode()).digest())
    return order[:limit]


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), "-c", "core.quotePath=false", *args], capture_output=True)
    if result.returncode:
        raise Problem(f"git {args[0]} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout.decode("utf-8", "surrogateescape")


def changed_lines(root, base, files):
    """{file: line numbers} added or changed since the branch left base, saved in git or not.

    A file that only lost lines has no line numbers. New files are read only if they are in files.
    """
    fork = git(root, "merge-base", "--end-of-options", base, "HEAD").strip()
    diff = git(root, "diff", "--unified=0", "--inter-hunk-context=0", "--no-color",
               "--no-ext-diff", "--no-textconv", "--no-relative", "--find-renames", "--src-prefix=a/",
               "--dst-prefix=b/", fork)
    changed, file, old, new = {}, None, 0, 0
    for text in diff.split("\n"):
        hunk = re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", text)
        if old or new:
            # Inside a hunk, where a line of code may look like a header.
            if text.startswith("-"):
                old -= 1
            elif text.startswith("+"):
                changed[file].add(line)
                line, new = line + 1, new - 1
        elif hunk:
            old, line, new = int(hunk[1] or 1), int(hunk[2]), int(hunk[3] or 1)
        elif text.startswith("+++ "):
            file = text[4:].rstrip("\t").removeprefix("b/")
            changed.setdefault(file, set())
    for file in git(root, "ls-files", "-z", "--others", "--exclude-standard").split("\0"):
        if file in files:
            changed[file] = set(range(1, (root / file).read_bytes().count(b"\n") + 2))
    return changed


def load_harmless(root):
    path = root / HARMLESS
    if not path.exists():
        return {}
    try:
        marks = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise Problem(f"{HARMLESS} is not valid JSON: {error}") from None
    if not isinstance(marks, dict):
        raise Problem(f"{HARMLESS} must be an object")
    for name, mark in marks.items():
        fields = [mark.get(key) for key in ("file", "reason")] if isinstance(mark, dict) else [None]
        if not all(isinstance(value, str) and value.strip() for value in fields):
            raise Problem(f"{HARMLESS}: {name} needs a file and a reason")
    return marks


def snapshot(root, target):
    """Copy every file git knows or would add, so no build output, cache, or .git."""
    for name in git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0"):
        source = root / name
        if name and name != OWN_TESTS and (source.is_symlink() or source.is_file()):
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target / name, follow_symlinks=False)


class Runner:
    """Runs the tests on copies of one snapshot."""

    def __init__(self, work, timeout, deadline):
        self.work, self.timeout, self.deadline = work, timeout, deadline
        self.original = work / "original"
        self.stopping = threading.Event()

    def run(self, fault=None):
        """Return (outcome, output). The outcome is passed, failed, timeout, error, or late."""
        limit = min(self.deadline, time.monotonic() + self.timeout)
        if time.monotonic() >= self.deadline:
            return "late", ""
        folder = Path(tempfile.mkdtemp(dir=self.work))
        try:
            copy = folder / "code"
            shutil.copytree(self.original, copy, symlinks=True)
            if fault:
                path = copy / fault.file
                lines = path.read_text(encoding="utf-8").split("\n")
                lines[fault.line - 1] = fault.after
                # A link could lead back to the working tree.
                path.unlink()
                path.write_text("\n".join(lines), encoding="utf-8")
            for name in ("home", "tmp"):
                (folder / name).mkdir()
            # Nothing else from the environment: a fault must not reach real settings or accounts.
            env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "TZ") if key in os.environ} | {
                "HOME": str(folder / "home"), "TMPDIR": str(folder / "tmp"), "PYTHONPATH": str(copy / "src"),
                # Cached bytecode could hide a fault of the same size and time.
                "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0",
                "MALLOC_ARENA_MAX": str(MALLOC_ARENAS),
            }
            with open(folder / "output", "w+b") as output:
                process = subprocess.Popen(
                    [sys.executable, "-c", RUN_TESTS, str(folder / "result"), str(MAX_MEMORY), str(MAX_FILE)],
                    cwd=copy, env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True)
                try:
                    code = self._wait(process, limit)
                finally:
                    # Also whatever the tests left running.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                output.seek(max(0, output.seek(0, os.SEEK_END) - MAX_OUTPUT))
                text = output.read().decode("utf-8", "replace")
            try:
                result = json.loads((folder / "result").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                result = None
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        if code is None:
            return ("late" if limit == self.deadline else "timeout"), text
        # No result means that the run ended early, whatever its exit code.
        if result and code == 0 and result["ok"] and result["ran"] > 0:
            return "passed", text
        if result and code == 1 and not result["ok"]:
            return "failed", text
        return "error", text

    def _wait(self, process, limit):
        while time.monotonic() < limit:
            if self.stopping.is_set():
                raise Stopped
            try:
                return process.wait(0.2)
            except subprocess.TimeoutExpired:
                pass
        return None


def show(faults):
    """The faults as Markdown that is also readable in a terminal."""
    parts = []
    for fault in sorted(faults, key=lambda f: (f.file, f.line, f.after)):
        fence = "`" * max(3, 1 + max(map(len, re.findall("`+", fault.before + fault.after)), default=0))
        parts.append(f"`{fault.id}` {fault.file}:{fault.line}\n\n"
                     f"{fence}diff\n-{fault.before}\n+{fault.after}\n{fence}\n")
    return parts


def show_stale(stale):
    if not stale:
        return []
    return [f"These ids in `{HARMLESS}` match no fault any more: " + ", ".join(f"`{s}`" for s in stale) + "\n"]


def report(where, choice, results, harmless, marks, stale):
    if not results and not harmless:
        return "\n".join(["## Planted faults\n", "There is nothing to plant a fault in: no code that this covers is "
                          f"in {where}.\n", *show_stale(stale)])
    by = {name: [f for f, outcome in results if outcome == name]
          for name in ("passed", "failed", "timeout", "error", "late")}
    tried = len(results) - len(by["late"])
    late = f", not tried: {len(by['late'])}" if by["late"] else ""
    parts = [
        "## Planted faults\n",
        f"The tests missed **{len(by['passed'])} of {tried}** faults planted in {where}. "
        f"Caught: {len(by['failed'])}, timed out: {len(by['timeout'])}, crashed: {len(by['error'])}, "
        f"marked harmless: {len(harmless)}{late}.\n",
        f"{choice}\n",
    ]
    if by["late"]:
        parts.append(f"**{len(by['late'])} were not tried**, because the time ran out.\n")
    if by["passed"]:
        parts += ["### Missed\n", "Add a test that fails with the changed line, or mark the fault as harmless in "
                  f"`{HARMLESS}`.\n", *show(by["passed"])]
    if by["timeout"]:
        parts += ["### Timed out\n", "The tests did not finish. Not counted as caught or missed.\n",
                  *show(by["timeout"])]
    if by["error"]:
        parts += ["### Crashed\n", "The test run ended without a result. Not counted as caught or missed.\n",
                  *show(by["error"])]
    if harmless:
        parts.append("### Harmless\n")
        parts += [f"- `{f.id}` {f.file}:{f.line}: {marks[f.id]['reason']}" for f in harmless]
        parts.append("")
    return "\n".join(parts + show_stale(stale))


def annotation(code, text):
    """The result in a report, as a GitHub Actions command that shows it on the pull request."""
    _, first, *rest = text.split("\n\n")
    # A problem can have several paragraphs, such as an error from git.
    line = re.sub("[*`]", "", "\n\n".join([first, *rest] if code == 2 else [first])).strip()
    for character, escaped in (("%", "%25"), ("\r", "%0D"), ("\n", "%0A")):
        line = line.replace(character, escaped)
    return f"::{'error' if code else 'notice'} title=Planted faults::{line}"


def positive(text):
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def parse(argv):
    parser = argparse.ArgumentParser(description="Plant small faults in a copy of the code, and report the ones "
                                                 "the tests miss.")
    parser.add_argument("files", nargs="*", help="files to plant faults in (default: delivery, masking, pricing, "
                                                 "the parsers, the receiver, and hooks)")
    parser.add_argument("--base", help="only change lines that differ from where the branch left this git ref")
    parser.add_argument("--seed", type=int, default=1, help="chooses the faults (default: %(default)s)")
    parser.add_argument("--max-faults", type=positive, default=10, metavar="N", help="default: %(default)s")
    parser.add_argument("--fault", action="append", metavar="ID", help="try this fault only; can be repeated")
    parser.add_argument("--timeout", type=positive, default=120, metavar="SECONDS",
                        help="for each test run (default: %(default)s)")
    parser.add_argument("--budget", type=positive, default=600, metavar="SECONDS",
                        help="for everything; faults not reached are counted (default: %(default)s)")
    parser.add_argument("--jobs", type=positive, default=1, metavar="N",
                        help="test runs at the same time (default: %(default)s)")
    parser.add_argument("--summary", metavar="FILE", help="also add the report to the end of this file")
    parser.add_argument("--annotate", action="store_true",
                        help="also print the result as a GitHub Actions annotation")
    return parser.parse_args(argv)


def check(args, root, work):
    """Return (exit code, report)."""
    marks = load_harmless(root)
    # A link keeps its own name, because that is the file Python imports.
    files = [Path(os.path.relpath(Path(f).parent.resolve() / Path(f).name, root)).as_posix() for f in args.files]
    for given, file in zip(args.files, files):
        if file.startswith("../") or not file.endswith(".py") or not (root / file).is_file():
            raise Problem(f"{given} is not a Python file in {root}")
        if file == OWN_TESTS:
            raise Problem(f"{given} is left out of the copy, because it only tests this script")
    files = sorted(set(files or (f for f in TARGET_FILES if (root / f).is_file())))
    where = "these files"
    changed = None
    if args.base:
        where = f"the lines changed since `{args.base}`"
        changed = changed_lines(root, args.base, files)
        files = [file for file in files if file in changed]

    runner = Runner(work, args.timeout, time.monotonic() + args.budget)
    runner.original.mkdir()
    if files:
        snapshot(root, runner.original)
    faults = []
    for file in files:
        path = runner.original / file
        if not path.is_file():
            raise Problem(f"git ignores {file}")
        if not path.parent.resolve().is_relative_to(runner.original):
            raise Problem(f"{file} is in a linked folder outside the copy")
        try:
            faults += find_faults(file, path.read_text(encoding="utf-8"))
        except (SyntaxError, ValueError) as error:
            raise Problem(f"{file} cannot be parsed: {error}") from None
    known = {f.id: f.file for f in faults}
    for name, file in known.items():
        if name in marks and marks[name]["file"] != file:
            raise Problem(f"{HARMLESS}: {name} is a fault in {file}, not {marks[name]['file']}")
    stale = sorted(name for name, mark in marks.items() if name not in known
                   and (mark["file"] in files or not (root / mark["file"]).is_file()))
    if changed is not None:
        faults = [f for f in faults if f.line in changed[f.file]]
    if args.fault:
        missing = set(args.fault) - {f.id for f in faults}
        if missing:
            raise Problem(f"no such fault here: {', '.join(sorted(missing))}")
        harmless, chosen = [], [f for f in faults if f.id in args.fault]
        choice = "Chosen with `--fault`."
    else:
        harmless = [f for f in faults if f.id in marks]
        others = [f for f in faults if f.id not in marks]
        chosen = pick(others, args.seed, args.max_faults)
        choice = f"Seed {args.seed} picked {len(chosen)} of the {len(others)} faults that are not marked harmless."
    if not chosen:
        return 0, report(where, choice, [], harmless, marks, stale)

    print("Testing the unchanged code first...", file=sys.stderr, flush=True)
    outcome, output = runner.run()
    if outcome != "passed":
        why = {"failed": "fail", "error": "do not run", "timeout": f"take longer than {args.timeout} seconds",
               "late": f"take longer than the budget of {args.budget} seconds"}[outcome]
        print(output, file=sys.stderr)
        return 1, (f"## Planted faults\n\n**Stopped: the tests {why} on the unchanged code.** "
                   "No faults were planted, because every one would look caught.\n")

    def attempt(fault):
        outcome, _ = runner.run(fault)
        word = {"passed": "missed", "failed": "caught", "late": "not tried"}.get(outcome, outcome)
        print(f"{word}: {fault.id} {fault.file}:{fault.line}", file=sys.stderr, flush=True)
        return fault, outcome

    with ThreadPoolExecutor(args.jobs) as pool:
        waiting = [pool.submit(attempt, fault) for fault in chosen]
        try:
            results = [future.result() for future in waiting]
        except BaseException:
            runner.stopping.set()
            pool.shutdown(cancel_futures=True)
            raise
    if all(outcome == "late" for _, outcome in results):
        return 1, (f"## Planted faults\n\n**Stopped: the budget of {args.budget} seconds ran out before any fault "
                   f"was planted.** This says nothing about the tests. {choice}\n")
    return 0, report(where, choice, results, harmless, marks, stale)


def main(argv=None, root=ROOT):
    args = parse(argv)
    # Resolved, because the tests compare paths.
    # The usual folder has a long name on macOS, and the tests make sockets below it. Their paths can have 103 bytes there.
    short = "/tmp" if sys.platform == "darwin" else None
    with tempfile.TemporaryDirectory(prefix="faults-", dir=short, ignore_cleanup_errors=True) as work:
        try:
            code, text = check(args, Path(root).resolve(), Path(work).resolve())
        except Problem as problem:
            code, text = 2, f"## Planted faults\n\n**Stopped:** {problem}\n"
    print(text)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as summary:
            summary.write(text + "\n")
    if args.annotate:
        print(annotation(code, text))
    return code


if __name__ == "__main__":
    # The tests inherit this.
    os.nice(10)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
