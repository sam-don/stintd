#!/usr/bin/env python3
"""Plant small faults in a copy of the code, and report the ones the tests miss.

    python3 tools/plant_faults.py src/stintd/pricing.py    # anywhere in one file
    python3 tools/plant_faults.py --base origin/main       # only on lines this branch changed
    python3 tools/plant_faults.py --fault 1a2b3c4d5e       # one fault again, after adding a test

The working tree is only read. Every test run gets a fresh copy of it, with an empty
home folder. The unchanged code is tested first, and nothing is planted if that fails,
because then every fault would look caught.

Missed faults never change the exit code. It is 1 when the unchanged code fails its
tests, and 2 for a mistake in the options or in tools/harmless_faults.json.
"""

import argparse
import ast
import hashlib
import io
import json
import os
import re
import resource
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
    "masking": ("mask",),
    "pricing": ("pricing",),
    # Every module that reads an agent's files, and the helpers they share.
    "parsers": (
        "antigravity", "claude_state", "claude_transcript", "grok", "grok_app", "opencode", "transcript", "wire",
    ),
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
MAX_MEMORY = 8 << 30
MAX_FILE = 256 << 20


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
            elif isinstance(node.value, (int, float)):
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

    visit(ast.parse(source), ())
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
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if result.returncode:
        raise Problem(f"git {args[0]} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout.decode("utf-8", "surrogateescape")


def changed_lines(root, base):
    """{file: line numbers} added or changed since the branch left base, saved in git or not."""
    fork = git(root, "merge-base", "--end-of-options", base, "HEAD").strip()
    diff = git(root, "-c", "core.quotePath=false", "diff", "--unified=0", "--inter-hunk-context=0", "--no-color",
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
                changed.setdefault(file, set()).add(line)
                line, new = line + 1, new - 1
        elif hunk:
            old, line, new = int(hunk[1] or 1), int(hunk[2]), int(hunk[3] or 1)
        elif text.startswith("+++ "):
            file = text[4:].rstrip("\t").removeprefix("b/")
    for file in git(root, "ls-files", "-z", "--others", "--exclude-standard").split("\0"):
        if file.endswith(".py"):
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
                path.write_text("\n".join(lines), encoding="utf-8")
            for name in ("home", "tmp"):
                (folder / name).mkdir()
            # Nothing else from the environment: a fault must not reach real settings or accounts.
            env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "TZ") if key in os.environ} | {
                "HOME": str(folder / "home"), "TMPDIR": str(folder / "tmp"), "PYTHONPATH": str(copy / "src"),
                # Cached bytecode could hide a fault of the same size and time.
                "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0",
            }
            with open(folder / "output", "w+b") as output:
                process = subprocess.Popen(
                    [sys.executable, "-m", "unittest", "discover", "-s", "tests", "--failfast"],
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
                output.seek(0)
                text = output.read().decode("utf-8", "replace")
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        if code is None:
            return ("late" if limit == self.deadline else "timeout"), text
        ran = re.search(r"^Ran (\d+) tests? in ", text, re.M)
        if code == 0 and ran and int(ran[1]):
            return "passed", text
        if code == 1 and ran and re.search(r"^FAILED \(", text, re.M):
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


def report(where, seed, found, results, harmless, marks, stale):
    if not found:
        return f"## Planted faults\n\nThere is nothing to plant a fault in: no code that this covers is in {where}.\n"
    by = {name: [f for f, outcome in results if outcome == name]
          for name in ("passed", "failed", "timeout", "error", "late")}
    tried = len(results) - len(by["late"])
    parts = [
        "## Planted faults\n",
        f"The tests missed **{len(by['passed'])} of {tried}** faults planted in {where}. "
        f"Caught: {len(by['failed'])}, timed out: {len(by['timeout'])}, crashed: {len(by['error'])}, "
        f"marked harmless: {len(harmless)}.\n",
        f"Seed {seed} picked {len(results)} of {found} possible faults.\n",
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
    if stale:
        parts += [f"These ids in `{HARMLESS}` match no fault any more: " + ", ".join(f"`{s}`" for s in stale) + "\n"]
    return "\n".join(parts)


def positive(text):
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def parse(argv):
    parser = argparse.ArgumentParser(description="Plant small faults in a copy of the code, and report the ones "
                                                 "the tests miss.")
    parser.add_argument("files", nargs="*", help="files to plant faults in (default: delivery, masking, pricing, "
                                                 "and the parsers)")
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
    return parser.parse_args(argv)


def check(args, root, work):
    """Return (exit code, report)."""
    marks = load_harmless(root)
    files = [Path(os.path.relpath(Path(f).resolve(), root)).as_posix() for f in args.files]
    for given, file in zip(args.files, files):
        if file.startswith("../") or not file.endswith(".py") or not (root / file).is_file():
            raise Problem(f"{given} is not a Python file in {root}")
    files = sorted(set(files or (f for f in TARGET_FILES if (root / f).is_file())))
    where = "these files"
    changed = None
    if args.base:
        where = f"the lines changed since `{args.base}`"
        changed = changed_lines(root, args.base)
        files = [file for file in files if file in changed]

    runner = Runner(work, args.timeout, time.monotonic() + args.budget)
    runner.original.mkdir()
    snapshot(root, runner.original)
    faults = []
    for file in files:
        path = runner.original / file
        if not path.is_file():
            raise Problem(f"git ignores {file}")
        try:
            faults += find_faults(file, path.read_text(encoding="utf-8"))
        except (SyntaxError, ValueError) as error:
            raise Problem(f"{file} cannot be parsed: {error}") from None
    known = {f.id for f in faults}
    stale = sorted(name for name, mark in marks.items() if mark["file"] in files and name not in known)
    if changed is not None:
        faults = [f for f in faults if f.line in changed[f.file]]
    if args.fault:
        missing = set(args.fault) - {f.id for f in faults}
        if missing:
            raise Problem(f"no such fault here: {', '.join(sorted(missing))}")
        harmless, chosen = [], [f for f in faults if f.id in args.fault]
    else:
        harmless = [f for f in faults if f.id in marks]
        chosen = pick([f for f in faults if f.id not in marks], args.seed, args.max_faults)
    if not chosen:
        return 0, report(where, args.seed, len(faults), [], harmless, marks, stale)

    print("Testing the unchanged code first...", file=sys.stderr, flush=True)
    outcome, output = runner.run()
    if outcome != "passed":
        why = {"failed": "fail", "error": "do not run", "timeout": f"take longer than {args.timeout} seconds",
               "late": f"take longer than the budget of {args.budget} seconds"}[outcome]
        print(output[-4000:], file=sys.stderr)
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
    return 0, report(where, args.seed, len(faults), results, harmless, marks, stale)


def main(argv=None, root=ROOT):
    args = parse(argv)
    # Resolved, because the tests compare paths.
    with tempfile.TemporaryDirectory(prefix="faults-", ignore_cleanup_errors=True) as work:
        try:
            code, text = check(args, Path(root).resolve(), Path(work).resolve())
        except Problem as problem:
            code, text = 2, f"## Planted faults\n\n**Stopped:** {problem}\n"
    print(text)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as summary:
            summary.write(text + "\n")
    return code


if __name__ == "__main__":
    # The tests inherit these.
    os.nice(10)
    for kind, most in ((resource.RLIMIT_AS, MAX_MEMORY), (resource.RLIMIT_FSIZE, MAX_FILE)):
        hard = resource.getrlimit(kind)[1]
        most = most if hard == resource.RLIM_INFINITY else min(most, hard)
        resource.setrlimit(kind, (most, most))
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
