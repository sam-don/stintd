# Adding an agent

A source is the part of stintd that knows one agent. This page shows how to write one, either as
[a package of your own](#as-a-package) or [in stintd itself](#in-stintd). Both use the same class,
[`stintd.source.Source`](../src/stintd/source.py), and nothing else in stintd has to change.

The example reads a made-up agent that keeps `~/.example-agent/sessions/<session>.jsonl`, and
`~/.example-agent/running/<session>.json` while a session is open. The tests run every code block
on this page.

## The source

```python file=stintd_example.py
"""Reads the sessions of Example Agent."""

import json
import os
from dataclasses import replace
from pathlib import Path

from stintd.events import DEFAULT_CONTENT, ModelCall, Tokens, Turn, clean_project
from stintd.pricing import cost_nano_usd
from stintd.processes import PROC, process_start
from stintd.session import Session
from stintd.source import Source, home_dir
from stintd.transcript import Tail, Transcript, as_count, as_dict, as_text, clip, parse_time

AGENT = "example"


def load(text):
    """A JSON object, or {} for anything else. The format may change, so expect everything."""
    try:
        return as_dict(json.loads(text))
    except (ValueError, RecursionError):
        return {}


class Follower:
    """Reads only the new lines of a session."""

    keep = False

    def __init__(self, path, content):
        self.path = path
        self.keep_text = content != "metadata_only"
        self.tail = Tail(path)
        self.restart()

    def restart(self):
        self.turns, self.calls = {}, {}

    def update(self):
        self.tail.read(self.restart, self.line)
        return Transcript(self.path.stem, turns=list(self.turns.values()), model_calls=list(self.calls.values()))

    def line(self, text):
        row = load(text)
        kind, row_id, at_ns = row.get("kind"), as_text(row.get("id")), parse_time(row.get("time"))
        if not row_id or not at_ns:
            return
        said = clip(as_text(row.get("text"))) if self.keep_text else None
        common = {"agent": AGENT, "session_id": self.path.stem, "client": "cli"}
        if kind == "prompt":
            self.turns[row_id] = Turn(
                **common, id=row_id, origin="human", start_ns=at_ns, end_ns=at_ns,
                project=clean_project(row.get("folder")), prompt=said)
        elif kind == "reply" and (turn := self.turns.get(as_text(row.get("prompt")))):
            model, cached = as_text(row.get("model")), as_count(row.get("cached_tokens"))
            # This agent counts cached tokens as input too. The buckets of stintd never overlap.
            tokens = Tokens(input=max(0, as_count(row.get("input_tokens")) - cached), cache_read=cached,
                            output=as_count(row.get("output_tokens")), reasoning=None)
            end_ns = max(at_ns, turn.end_ns)
            self.calls[row_id] = ModelCall(
                **common, turn_id=turn.id, id=row_id, model=model, start_ns=turn.end_ns, end_ns=end_ns, complete=True,
                error=False, stop_reason=None, tokens=tokens, cost_nano_usd=cost_nano_usd(model, tokens, at_ns=at_ns),
                project=turn.project, output=said)
            self.turns[turn.id] = replace(
                turn, end_ns=end_ns, outcome="completed" if row.get("last") is True else None)

    def forget(self, events):
        for event in events:
            (self.turns if event.type == "turn" else self.calls).pop(event.id, None)


class Example(Source):
    id = "example"
    agent = AGENT
    name = "example agent"
    environment = ("EXAMPLE_AGENT_HOME",)
    inner = ("sessions", "running")
    own_process = True

    @classmethod
    def default_directory(cls, environ=os.environ):
        return Path(environ.get("EXAMPLE_AGENT_HOME") or home_dir(environ) / ".example-agent")

    def __init__(self, directory=None):
        super().__init__(directory)
        self.root = self.directory / "sessions"

    def source_of(self, path):
        return path if path.parent == self.root and path.suffix == ".jsonl" else None

    def find(self):
        return sorted(self.root.glob("*.jsonl"))

    def follow(self, path, content=DEFAULT_CONTENT):
        return Follower(path, content)

    def live(self, proc=PROC):
        states, found = {"busy": "working", "waiting": "blocked", "ready": "idle"}, []
        for path in sorted((self.directory / "running").glob("*.json")):
            try:
                about = load(path.read_bytes())
            except FileNotFoundError:
                continue
            pid = as_count(about.get("pid"))
            # A killed agent leaves its file behind.
            if pid and process_start(pid, proc) is not None:
                state = states.get(as_text(about.get("status")), "unknown")
                found.append(Session(AGENT, path.stem, state, "native", pid=pid, cwd=as_text(about.get("folder"))))
        return found

    def live_folders(self):
        return [self.directory / "running"]
```

The comments in [`source.py`](../src/stintd/source.py) describe each method. Only
`default_directory`, `source_of`, `find`, and `follow` are required.

| Part | What it covers |
|---|---|
| `id`, `agent`, `name`, `environment`, `inner` | Settings, `stintd doctor`, and the installed service |
| `default_directory`, `directory`, `root` | Where the agent keeps its data |
| `watches`, `source_of` | Which folders to watch, and which session a changed file belongs to |
| `find`, `stat` | Finding sessions, and noticing that one changed |
| `follow`, `read`, `originals`, `many_sessions` | Reading transcripts, and leaving out what one copied from another |
| `live`, `live_folders`, `own_process` | What running sessions do |

`proc` stands for what the operating system says about processes. Pass it on to the functions of `stintd.processes`, and
do not look into it: it is a folder on Linux only ([decision 22](decisions/0022-one-platform-layer.md)).

## Rules

- [docs/events.md](events.md) says what each field of a turn, model call, and tool call means.
- **Unknown stays unknown.** Use `None` when the agent does not say, never zero or a guess. A state
  you do not recognise is `unknown`. Leave `orchestrator` as `None`.
- **Content is off by default.** Keep prompts, replies, and tool data only when `content` allows it:
  `metadata_only` has none, `no_tool_content` has titles, prompts, and replies, and `full` has
  everything.
- **An id never changes** and is unique for its agent and type. stintd counts each one once. It cannot
  start with `otlp:`, which is for what the [receiver](receiver.md) saved.
- If the agent also sends telemetry to stintd, its files count and the telemetry does not, unless the
  user [chooses otherwise](receiver.md#one-input-per-agent).
- **One path is one session.** Every event has the `session_id` of its `Transcript`. If a path holds
  many sessions, like a database, set `many_sessions = True` on the class.
- If a session can begin with a copy of another one, give its `Transcript` `fork=True`. What both have
  then counts for the original.
- `follow` must not lose anything when a file is half written, replaced, or cut off. `Tail` does
  this for files that only grow. For SQLite use `read_only`, which leaves no files beside it.
- Never write to the agent's files, print, or use the network.
- To tell the user why something cannot be read, raise `stintd.source.SourceError` with a text that
  does not quote the session. For any other error, stintd shows only its type and the line.

## Synthetic fixtures

**Never use a real session.** Write a made-up one with the same shape in a script, so everyone can
see that nothing in it is real. The script also writes what the parser makes of it. Read the
difference in `expected.jsonl` before you commit it.

Include what goes wrong in practice: a last line that is still being written, a line that is not
an object, a turn without an answer, a model without a known price, and text that is not ASCII.

```python file=tests/make_fixtures.py
"""Write the made-up sessions in tests/fixtures, and expected.jsonl beside them."""

import json
import shutil
from pathlib import Path

from stintd.events import to_json
from stintd.pricing import use as use_prices
from stintd_example import Example

HOME = Path(__file__).parent / "fixtures" / "example"

ROWS = [
    {"kind": "prompt", "id": "t1", "time": "2026-01-02T03:00:00Z", "folder": "/work/demo", "text": "Größe prüfen ✓"},
    {"kind": "reply", "id": "m1", "prompt": "t1", "time": "2026-01-02T03:00:04Z", "model": "claude-opus-5-6",
     "input_tokens": 1100, "cached_tokens": 1000, "output_tokens": 50, "text": "Looking."},
    {"kind": "reply", "id": "m2", "prompt": "t1", "time": "2026-01-02T03:00:09Z", "model": "made-up-model",
     "input_tokens": 1200, "cached_tokens": 1100, "output_tokens": 5, "text": "Done.", "last": True},
    [],
    {"kind": "prompt", "id": "t2", "time": "2026-01-02T03:01:00Z", "folder": "/work/demo", "text": "And now?"},
]


def events(home):
    source = Example(home)
    transcripts = [source.read(path) for path in source.find()]
    return "".join(to_json(event) + "\n" for _, kept in source.originals(transcripts) for event in kept.events())


def main():
    # Never read a developer's prices.json.
    use_prices(None)
    shutil.rmtree(HOME, ignore_errors=True)
    path = HOME / "sessions" / "session-main.jsonl"
    path.parent.mkdir(parents=True)
    # The last line is still being written.
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in ROWS) + '{"kind":"rep', encoding="utf-8")
    (HOME / "expected.jsonl").write_text(events(HOME), encoding="utf-8")


if __name__ == "__main__":
    main()
```

```python file=tests/test_example.py
import tempfile
import unittest
from pathlib import Path

from make_fixtures import HOME, ROWS, events
from stintd.guard import Guarded
from stintd.registry import check_type
from stintd_example import Example


class ExampleAgent(unittest.TestCase):
    def test_the_contract(self):
        check_type(Example, "example")

    def test_the_fixture(self):
        self.assertEqual(events(HOME), (HOME / "expected.jsonl").read_text(encoding="utf-8"))

    def test_stintd_accepts_what_it_returns(self):
        # stintd puts every package in a Guarded, which refuses values that it could not save.
        source = Guarded(Example, HOME)
        for path in source.find():
            transcript = source.read(path, content="metadata_only")
            self.assertEqual([turn.outcome for turn in transcript.turns], ["completed", None])
            self.assertEqual(source.originals([transcript]), [(transcript, transcript)])
            self.assertNotIn(ROWS[0]["text"], repr(transcript))
        self.assertEqual(source.live(), [])
        self.assertEqual(source.problems, [])

    def test_an_agent_that_is_not_installed(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Guarded(Example, Path(folder) / "none")
            self.assertEqual((source.find(), source.live()), ([], []))


if __name__ == "__main__":
    unittest.main()
```

## A canary

Made-up files cannot show that the agent changed its format. A canary runs the real program, in an
empty home folder and against a fake model, and checks what stintd reads. Run it every day.

```python file=canary.py
"""Run the real agent, and check that stintd still understands it."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

COMMAND = "example-agent"
PROMPT = "Run the canary command, then say how it went."


def main():
    binary = shutil.which(COMMAND)
    if not binary:
        sys.exit(f"{COMMAND} is not on PATH")
    with tempfile.TemporaryDirectory(prefix="stintd-canary-") as home:
        # Nothing else from the caller, so no real account or session can be used by accident. Give the
        # agent the address of a fake model here. canary/fake_model.py in stintd has one.
        environment = {"PATH": os.environ["PATH"], "HOME": home}
        environment |= {name: os.environ[name] for name in ("PYTHONPATH",) if name in os.environ}
        subprocess.run([binary, PROMPT], env=environment, cwd=home, check=True, timeout=120, stdin=subprocess.DEVNULL)

        def stintd(*arguments):
            done = subprocess.run([sys.executable, "-m", "stintd", *arguments], env=environment, capture_output=True, text=True)
            return done.stdout

        checks = [c for c in json.loads(stintd("doctor", "--json"))["checks"] if c["name"] == "example agent"]
        files = [str(path) for path in Path(home, ".example-agent", "sessions").glob("*.jsonl")]
        events = [json.loads(line) for line in stintd("events", "--content", *files).splitlines()]

    turns = [e for e in events if e["type"] == "turn"]
    calls = [e for e in events if e["type"] == "model_call"]
    problems = [f"doctor says: {c['message']}" for c in checks if c["status"] != "ok"]
    if len(checks) != 1:
        problems.append("doctor does not list the agent once")
    if [turn["outcome"] for turn in turns] != ["completed"] or turns[0]["prompt"] != PROMPT:
        problems.append("expected one completed turn with the prompt")
    if not calls or not all(call["model"] and call["tokens"] and call["tokens"]["output"] for call in calls):
        problems.append("a model call has no model or tokens")
    print("\n".join(problems) or "ok")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
```

## As a package

Name the class in the entry points of your `pyproject.toml`. The name of the entry point is the `id`
of the source:

```toml file=pyproject.toml
[build-system]
requires = ["setuptools>=77"]
build-backend = "setuptools.build_meta"

[project]
name = "stintd-example"
version = "1.0"
dependencies = ["stintd"]

[tool.setuptools]
py-modules = ["stintd_example"]

[project.entry-points."stintd.sources"]
example = "stintd_example:Example"
```

Install it in the same environment as stintd, and restart the service with `stintd service install`,
which also passes on the variables in `environment`. Then `stintd doctor` lists it, and
`stintd config source` can turn it off or change its folders, like any other.

- A package runs with the same rights as stintd and can read everything you can. Install only
  packages that you trust.
- If it fails, only its own sessions are missing. `stintd doctor` and the log of the service say why.
  Code that never returns does hold up stintd, so do not wait for anything without a time limit.
- A source that is turned off is not loaded at all.
- The `id`, `agent`, and `name` of a built-in source are taken, and so are the folders that another
  source reads. To read more of a built-in agent, change it [in stintd](#in-stintd).
- `stintd events FILE` uses your source for files in its folders only.
- Use only `stintd.source`, `stintd.events`, `stintd.transcript`, `stintd.session`,
  `stintd.processes`, and `stintd.pricing`. Anything else can change at any time.
  `stintd.guard` and `stintd.registry` are for tests.

## In stintd

Open an issue first. Then:

1. Put the class in `src/stintd/<agent>.py`, and add a line to `BUILT_IN` in
   [`registry.py`](../src/stintd/registry.py). That is the only list.
2. Add a `write_<agent>()` to [`tests/make_fixtures.py`](../tests/make_fixtures.py), next to
   `write_acp()`, and compare with its `expected.jsonl` in a test. A test module starts with
   `import isolated`.
3. Add the program to `AGENTS` in [`canary/agents.py`](../canary/agents.py), and to
   [`canary.yml`](../.github/workflows/canary.yml).
4. Add the module to `TARGETS` in [`tools/plant_faults.py`](../tools/plant_faults.py).
5. Describe what the agent records in [events.md](events.md), and when a session is open, working,
   or blocked in [design.md](design.md#live-state).
