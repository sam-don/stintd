"""GitHub Copilot CLI, with the made-up sessions of make_fixtures.py."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from make_fixtures import (
    COPILOT, COPILOT_DEMO, COPILOT_EMPTY, COPILOT_FORK, COPILOT_IDE, COPILOT_ROTATED, EPOCH_SECONDS, CopilotLog, at, copilot_events,
    copilot_session, copilot_usage, make_copilot)
from stintd import cli, copilot, hook, inputs, live, orchestrator
from stintd.copilot import CopilotCli, workspace
from stintd.events import Tokens, Turn
from stintd.guard import Guarded
from stintd.otlp import span
from stintd.pricing import use as use_prices
from stintd.session import Session
from stintd.settings import check_inputs
from stintd.sources import default_directory, inner_folder_hint, source_for
from stintd.store import SECOND, Store
from stintd.sync import Collector
from stintd.transcript import parse_time
from test_live import Live

START = parse_time(at(0))
LATER = START + 3600 * SECOND
SONNET = "claude-sonnet-4.6"


class Case(unittest.TestCase):
    def setUp(self):
        use_prices(None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.temp = Path(folder.name)
        self.source = CopilotCli(self.temp / ".copilot")

    def log(self, number=50, when=0, **about):
        return CopilotLog(self.source.directory, number, when, **about)

    def read(self, *logs, content="full"):
        for one in logs:
            one.write()
        found = self.source.originals([self.source.read(path, content=content) for path in self.source.find()])
        return [event for _, transcript in found for event in transcript.events()]

    def of(self, kind, *logs):
        return [event for event in self.read(*logs) if event.type == kind]


class Fixtures(Case):
    """The facts a reader would check by hand, apart from expected.jsonl."""

    def setUp(self):
        super().setUp()
        self.source = CopilotCli(COPILOT)
        self.events = self.read()
        self.turns = {e.id: e for e in self.events if e.type == "turn"}
        self.calls = {e.id: e for e in self.events if e.type == "model_call"}
        self.tools = {e.id: e for e in self.events if e.type == "tool_call"}

    def test_matches_the_expected_events(self):
        self.assertEqual(copilot_events(COPILOT).encode(), (COPILOT / "expected.jsonl").read_bytes())
        make_copilot(self.temp)
        files = lambda home: {p.relative_to(home): p.read_bytes() for p in home.rglob("*.*") if p.is_file() and p.name != "expected.jsonl"}
        self.assertEqual(files(self.temp), files(COPILOT))

    def test_the_events_command_finds_the_source_from_the_path(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["events", "--content", *map(str, self.source.find())]), 0)
        self.assertEqual(sorted(out.getvalue().splitlines()), sorted((COPILOT / "expected.jsonl").read_text("utf-8").splitlines()))

    def test_turns(self):
        self.assertEqual({i: (t.session_id, t.origin, t.outcome, t.client) for i, t in self.turns.items()}, {
            "turn-a": (COPILOT_DEMO, "human", "completed", "cli"), "turn-b": (COPILOT_DEMO, "human", "completed", "cli"),
            "turn-c": (COPILOT_DEMO, "human", "interrupted", "cli"), "turn-d": (COPILOT_DEMO, "human", "error", "cli"),
            # A fork was made while this went on, and only the other session knows how it ends.
            "turn-e": (COPILOT_DEMO, "system", "completed", "cli"), "turn-f": (COPILOT_DEMO, "human", None, "cli"),
            "turn-g": (COPILOT_FORK, "human", "completed", "cli"), "turn-h": (COPILOT_ROTATED, "human", "completed", "cli"),
            "turn-i": (COPILOT_ROTATED, "human", "interrupted", "cli"), "turn-j": (COPILOT_ROTATED, "human", "completed", "cli"),
            "turn-k": (COPILOT_IDE, "unknown", "completed", "ide"), "turn-l": (COPILOT_IDE, "agent", "interrupted", "ide")})
        self.assertEqual({t.project for t in self.turns.values()}, {"/work/demo", "/work/api", None})
        self.assertEqual([self.turns[i].title for i in ("turn-a", "turn-g", "turn-h", "turn-k")],
                         ["Größe prüfen ✓", "It's: another", 'Two: "parts"', None])

    def test_a_message_during_a_turn_belongs_to_it(self):
        turn = self.turns["turn-b"]
        self.assertEqual((turn.prompt, turn.start_ns, turn.end_ns),
                         ("Search everywhere\n\nAnd in b.txt", parse_time(at(20)), parse_time(at(28, 20))))

    def test_tokens_never_overlap(self):
        self.assertEqual(self.calls[f"{COPILOT_DEMO}:1"].tokens, Tokens(150, 1000, 50, 0, 40, 10))
        # Copilot does not always say how much of it was reasoning.
        self.assertIsNone(self.calls[f"{COPILOT_DEMO}:3"].tokens.reasoning)
        # More cached tokens than there were, and none at all.
        self.assertIsNone(self.calls[f"{COPILOT_DEMO}:6"].tokens)
        self.assertIsNone(self.calls[f"{COPILOT_IDE}:3"].tokens)

    def test_each_call_counts_once(self):
        """Also those of the split file, whose parts hold copies of each other, and those that the fork copied."""
        numbers = {session: [int(i.rpartition(":")[2]) for i, c in self.calls.items() if i.startswith(session)]
                   for session in (COPILOT_DEMO, COPILOT_FORK, COPILOT_ROTATED, COPILOT_IDE, copilot_session(99))}
        self.assertEqual(list(numbers.values()), [[1, 2, 3, 4, 5, 6, 7], [1], [1, 2, 3], [1, 2, 3], [1, 2]])
        self.assertEqual(len(self.calls), 17)
        self.assertEqual(len(self.events), len({(e.type, e.id) for e in self.events}))

    def test_costs(self):
        # By hand, in nano-dollars: each bucket at its own price.
        cost = lambda session, number: self.calls[f"{session}:{number}"].cost_nano_usd
        self.assertEqual(cost(COPILOT_DEMO, 1), 150 * 2000 + 1000 * 100 + 50 * 2500 + 40 * 10_000)
        # A long prompt.
        self.assertEqual(cost(COPILOT_DEMO, 3), 100_000 * 4000 + 200_000 * 200 + 100 * 15_000)
        self.assertEqual(cost(COPILOT_DEMO, 5), 1000 * 50 + 10 * 250)
        # GitHub has one price for cache writes.
        self.assertEqual(cost(COPILOT_ROTATED, 1), 1000 * 3000 + 1000 * 300 + 1000 * 3750 + 50 * 15_000)
        # A model without a price, and a cache write for a time that nobody gave.
        self.assertEqual((cost(COPILOT_DEMO, 4), cost(COPILOT_IDE, 1)), (None, None))
        self.assertEqual(cost(COPILOT_IDE, 2), 200 * 2000 + 400 * 100 + 10 * 10_000)

    def test_a_summary_and_a_command_of_the_user_are_not_turns(self):
        call, = (c for i, c in self.calls.items() if i.startswith("compaction:"))
        self.assertEqual((call.session_id, call.turn_id, call.calls, call.tokens.total, call.end_ns - call.start_ns),
                         (COPILOT_DEMO, None, 2, 2300, 2 * SECOND))
        self.assertFalse([t for t in self.tools if "own-1" in t])

    def test_tools(self):
        self.assertEqual({i: (t.name, t.error, t.end_ns is None, t.model_call_id[-4:], t.turn_id) for i, t in self.tools.items()}, {
            "turn-a/call_1": ("bash", True, False, "01:1", "turn-a"), "turn-a/call_2": ("files-read", False, False, "01:1", "turn-a"),
            "turn-b/call_1": ("task", False, False, "01:3", "turn-b"), "turn-b/call_1#2": ("grep", False, False, "99:1", "turn-b"),
            # The first was stopped, and the second was cut off. Copilot does not know when.
            "turn-c/call_9": ("bash", False, True, "01:5", "turn-c"), "turn-i/call_1": ("bash", False, True, "03:2", "turn-i"),
            "turn-k/call_0": ("view", False, False, "04:1", "turn-k"), "turn-k/call_0#2": ("view", False, False, "04:2", "turn-k")})
        self.assertEqual((self.tools["turn-a/call_1"].input, self.tools["turn-a/call_1"].output), ('{"command":"ls"}', "ls: cannot open"))
        self.assertEqual(self.tools["turn-b/call_1#2"].output, "a.txt")

    def test_subagents(self):
        found = {(c.session_id, c.turn_id, c.subagent_id, c.subagent_name, c.parent_tool_id) for c in self.calls.values() if c.subagent_id}
        self.assertEqual(found, {(COPILOT_DEMO, "turn-b", "helper-1", "explore", "turn-b/call_1")})

    def test_only_ids_of_copilot_are_exported(self):
        ids = lambda event, name: {a["key"]: a["value"] for a in span(event)["attributes"]}.get(name)
        self.assertEqual(ids(self.tools["turn-b/call_1#2"], "gen_ai.tool.call.id"), {"stringValue": "call_1"})
        self.assertIsNone(ids(self.calls[f"{COPILOT_DEMO}:1"], "gen_ai.response.id"))

    def test_what_is_never_kept(self):
        for content in ("metadata_only", "no_tool_content", "full"):
            events = self.read(content=content)
            self.assertEqual(len(events), len(self.events))
            self.assertNotIn("SECRET", repr(events))
            shown = [name for name in ("prompt", "title", "output", "input") for e in events
                     if (content == "metadata_only" or e.type == "tool_call") and getattr(e, name, None)]
            self.assertEqual(bool(shown), content == "full")
        self.assertNotIn("SECRET", repr(vars(self.source.follow(self.source.find()[0], "full"))))


class Reading(Case):
    def test_row_by_row_is_the_same_as_at_once(self):
        """What is saved on the way is dropped, and comes back neither changed nor twice."""
        log = CopilotLog(self.temp / "other", 1, 0)
        make_copilot(self.temp / "whole")
        for session in (COPILOT_DEMO, COPILOT_IDE):
            whole = CopilotCli(self.temp / "whole")
            path, own = whole.root / session / "events.jsonl", self.source.root / session
            own.mkdir(parents=True)
            (own / "workspace.yaml").write_bytes(path.with_name("workspace.yaml").read_bytes())
            follower, saved = self.source.follow(own / "events.jsonl", "full"), {}
            for line in path.read_bytes().splitlines(keepends=True):
                with open(own / "events.jsonl", "ab") as handle:
                    handle.write(line)
                done = [e for e in follower.update().events() if (e.end_ns if e.type == "tool_call" else getattr(e, "complete", None))]
                for event in done:
                    self.assertNotIn((event.type, event.id), saved)
                    saved[event.type, event.id] = event
                follower.forget(done)
            expected = {(e.type, e.id): e for e in whole.read(path).events()}
            self.assertEqual(saved, {key: e for key, e in expected.items() if key in saved})
            self.assertEqual(saved.keys() | {(e.type, e.id) for e in follower.update().events()}, expected.keys())
        self.assertEqual(log.id, COPILOT_DEMO)

    def test_a_reply_comes_after_what_it_used(self):
        log = self.log()
        log.asks(1, "turn-a", "Hello")
        log.used_tokens(2, copilot_usage(10, 0, 0, 5))
        call, = self.of("model_call", log)
        self.assertEqual((call.complete, call.output), (False, None))
        log.says(2, "Hi.")
        call, = self.of("model_call", log)
        self.assertEqual((call.complete, call.output), (True, "Hi."))

    def test_a_call_without_a_reply_still_counts(self):
        ends = (lambda log: log.ends(3), lambda log: log.resume(3), lambda log: log.shuts(3), lambda log: log.asks(3, "turn-b", "More"),
                lambda log: log.add(3, "abort", {}), lambda log: log.add(3, "session.error", {}),
                lambda log: log.used_tokens(3, copilot_usage(10, 0, 0, 5)))
        for number, end in enumerate(ends):
            log = self.log(number)
            log.asks(1, "turn-a", "Hello")
            log.used_tokens(2, copilot_usage(10, 0, 0, 5))
            end(log)
            log.write()
            self.assertTrue(self.source.read(log.path).model_calls[0].complete, number)

    def test_a_reply_of_another_call_changes_nothing(self):
        log = self.log()
        log.asks(1, "turn-a", "Hello")
        log.used_tokens(2, copilot_usage(10, 0, 0, 5))
        log.usage_id = "another"
        log.says(2, "Hi.", ("call_1", "bash", {}))
        call, tool = (self.of(kind, log)[0] for kind in ("model_call", "tool_call"))
        self.assertEqual((call.complete, call.output, tool.model_call_id), (False, None, None))

    def test_a_file_that_is_split_while_it_is_read(self):
        log = self.log()
        for number in range(3):
            log.asks(number * 10 + 1, f"turn-{number}", "Hello")
            log.used_tokens(number * 10 + 2, copilot_usage(10, 0, 0, 5), stop="tool_calls")
            log.says(number * 10 + 2, "", ("call_1", "bash", {}))
            log.gives(number * 10 + 3, "call_1", "ok")
        log.write()
        whole, first = log.rows, self.source.read(log.path).events()
        self.assertEqual(len(first), 9)
        rows, read = list(whole), self.source.follow(log.path)
        real = read.tail.read

        def split(restart, line):
            # Copilot moves the file after it was opened.
            def moved():
                if not log.path.with_name("events.1.jsonl").exists():
                    os.rename(log.path, log.path.with_name("events.1.jsonl"))
                    log.rows = [{**row, "checkpoint": True} for row in rows if row["type"] != "session.usage_record"]
                    log.write()
                restart()
            return real(moved, line)

        with mock.patch.object(read.tail, "read", split):
            self.assertEqual([(e.type, e.id) for e in read.update().events()], [(e.type, e.id) for e in first])

    def test_a_split_file_whose_first_part_is_gone(self):
        log = self.log(cwd="/work/api")
        log.rows = [{**row, "checkpoint": True} for row in log.rows]
        log.asks(5, "turn-a", "Hello")
        log.used_tokens(6, copilot_usage(10, 0, 0, 5))
        turn, = self.of("turn", log)
        self.assertEqual((turn.session_id, turn.project), (log.id, "/work/api"))

    def test_the_parts_of_a_split_file_are_in_order(self):
        log = self.log()
        for number in (10, 9, 2, 1):
            log.write(name=f"events.{number}.jsonl")
        log.write(name="events.old.jsonl")
        self.assertEqual([path.name for path in copilot.archives(log.path)], [f"events.{n}.jsonl" for n in (1, 2, 9, 10)])

    def test_a_turn_without_its_prompt(self):
        """Copilot can begin one itself, such as when a command in the background ends."""
        log = self.log()
        log.loops(1, "turn-a")
        log.used_tokens(2, copilot_usage(10, 0, 0, 5))
        log.says(2, "Hi.", turn="turn-a")
        log.ends(2)
        call, turn = self.read(log)
        self.assertEqual((turn.id, turn.origin, turn.outcome, turn.prompt), ("turn-a", "unknown", "completed", None))
        self.assertEqual(call.turn_id, "turn-a")

    def test_a_message_after_the_reply_goes_on_with_the_turn(self):
        log = self.log()
        log.asks(1, "turn-a", "Hello")
        log.says(2, "Hi.")
        log.ends(2)
        self.assertEqual(self.of("turn", log)[0].outcome, "completed")
        log.asks(3, "turn-a", "More", delivery="steering")
        self.assertIsNone(self.of("turn", log)[0].outcome)
        log.loops(3, number=1)
        log.says(4, "Done.")
        log.ends(4)
        turn, = self.of("turn", log)
        self.assertEqual((turn.outcome, turn.end_ns), ("completed", parse_time(at(4, 20))))

    def test_a_saved_turn_does_not_come_back(self):
        log = self.log()
        log.asks(1, "turn-a", "Hello")
        log.says(2, "Hi.")
        log.ends(2)
        log.write()
        for between in (False, True):
            read = self.source.follow(log.path)
            read.forget(read.update().turns)
            self.assertEqual(read.update().turns, [])
            if between:
                log.asks(50, "turn-b", "Other")
            log.loops(60, "turn-a", 1)
            log.write()
            self.assertEqual([t.id for t in read.update().turns], ["turn-b"] if between else [])

    def test_a_session_that_is_open_twice(self):
        log = self.log()
        log.asks(1, "turn-a", "Hello")
        log.resume(2, alreadyInUse=True)
        self.assertIsNone(self.of("turn", log)[0].outcome)
        log.resume(3)
        turn, = self.of("turn", log)
        self.assertEqual((turn.outcome, turn.end_ns), ("interrupted", parse_time(at(1))))

    def test_who_began_a_turn(self):
        for about, client, origin in (
                ({}, "github/cli", "human"), ({}, "github/autopilot", "unknown"), ({}, "made-up", "unknown"), ({}, None, "unknown"),
                ({"source": "skill-review"}, "github/cli", "unknown"), ({"source": "agent-1"}, "github/cli", "agent"),
                ({"agentAuthored": True}, "github/cli", "agent"), ({"isAutopilotContinuation": True}, "github/cli", "system")):
            with self.subTest(about=about, client=client):
                log = self.log(client=client)
                log.asks(1, "turn-a", "Hello", **about)
                self.assertEqual(self.of("turn", log)[0].origin, origin)

    def test_counts_that_say_nothing(self):
        for usage, tokens in (
                (copilot_usage(10, 0, 0, 5), Tokens(10, 0, 0, 0, 5, None)),
                ({"inputTokens": 10, "cacheReadTokens": 4, "outputTokens": 5}, Tokens(6, 4, 0, 0, 5, None)),
                # A server that the user brings may not say anything about its cache.
                ({"inputTokens": 120, "outputTokens": 15, "cacheWriteTokens": 0}, Tokens(120, 0, 0, 0, 15, None)),
                ({"inputTokens": 10, "outputTokens": 5}, Tokens(10, 0, 0, 0, 5, None)),
                (copilot_usage(10, None, 0, 5), None), (copilot_usage(10, -1, 0, 5), None), (copilot_usage(10, "1", 0, 5), None),
                (copilot_usage(10, 0.5, 0, 5), None), (copilot_usage(10, 0, None, 5), None),
                ({"inputTokens": 10}, None), ({"outputTokens": 5}, None),
                (copilot_usage(True, 0, 0, 5), None), (copilot_usage(10, 0, 0, -1), None), (copilot_usage(10, 0, 0, 5, 6), None),
                (copilot_usage(10, 0, 0, 5, "1"), None), (copilot_usage(10, 5, 5, 5, 5), Tokens(0, 5, 5, 0, 5, 5)),
                (copilot_usage(10, 0, 0, 0), Tokens(10, 0, 0, 0, 0, None)), (copilot_usage(5, 0, 0, 5), Tokens(5, 0, 0, 0, 5, None)),
                (copilot_usage(10, 5, 6, 5), None), (copilot_usage(0, 0, 0, 0), None)):
            with self.subTest(usage=usage):
                log = self.log()
                log.used_tokens(2, usage)
                call, = self.of("model_call", log)
                self.assertEqual((call.tokens, call.cost_nano_usd is None, call.turn_id), (tokens, tokens is None, None))

    def test_a_cache_write_without_a_time(self):
        """It only matters when the model has another price for each."""
        for hour, cost in ((3, 10 * 3000 + 5 * 1000), (4, None)):
            use_prices({"models": {"made-up": {"input": 1, "cache_write_5m": 3, "cache_write_1h": hour, "output": 1}}})
            self.addCleanup(use_prices, None)
            log = self.log()
            log.provider = None
            log.used_tokens(2, copilot_usage(10, 0, 10, 5), "made-up")
            self.assertEqual(self.of("model_call", log)[0].cost_nano_usd, cost)

    def test_ids_and_times_that_are_missing(self):
        log = self.log(start=False)
        log.add(1, "session.usage_record", {"usage": {"accounting": {"sourceSessionId": log.id}, **copilot_usage(1, 0, 0, 1)}})
        log.add(1, "session.compaction_complete", {"compactionTokensUsed": copilot_usage(1, 0, 0, 1)})
        log.rows = [{**row, "timestamp": None} for row in log.rows]
        calls = self.of("model_call", log)
        self.assertEqual({(c.id.partition(":")[0], c.calls, c.start_ns, c.end_ns) for c in calls}, {("row", 1, 0, 0), ("compaction", 1, 0, 0)})

    def test_the_session_is_what_the_file_says(self):
        log = self.log()
        log.asks(0, "turn-a", "Hello")
        log.shuts(1)
        log.write()
        log.folder.rename(log.folder.with_name("moved"))
        turn, = self.of("turn")
        self.assertEqual((turn.session_id, turn.outcome), (log.id, "interrupted"))

    def test_the_folder_changes(self):
        log = self.log()
        log.add(1, "session.context_changed", {"cwd": "/work/other"})
        log.write(name="events.1.jsonl")
        log.rows = [{**row, "checkpoint": True} for row in log.rows]
        log.asks(2, "turn-a", "Hello")
        self.assertEqual(self.of("turn", log)[0].project, "/work/other")

    def test_a_turn_that_another_one_cuts_off(self):
        log = self.log()
        log.asks(1, "turn-a", "Hello")
        log.asks(5, "turn-b", "Other")
        outcomes = lambda: {t.id: (t.prompt, t.outcome, (t.start_ns - START) // SECOND) for t in self.of("turn", log)}
        self.assertEqual(outcomes(), {"turn-a": ("Hello", "interrupted", 1), "turn-b": ("Other", None, 5)})
        log.asks(9, "turn-a", "Again")
        self.assertEqual(outcomes(), {"turn-a": ("Hello\n\nAgain", None, 1), "turn-b": ("Other", "interrupted", 5)})

    def test_a_subagent_that_does_not_repeat_its_turn(self):
        log = self.log()
        log.asks(1, "turn-a", "Hello")
        log.asks(1, "turn-a", "Help", "helper-1")
        log.add(1, "subagent.started", {"agentName": "explore"}, "helper-1")
        log.add(1, "assistant.turn_start", {}, "helper-1")
        log.used_tokens(2, copilot_usage(1, 0, 0, 1), agent="helper-1")
        call, = self.of("model_call", log)
        self.assertEqual((call.turn_id, call.subagent_name, call.parent_tool_id), ("turn-a", "explore", None))

    def test_the_same_tool_id_in_two_agents(self):
        """A subagent in the background, whose first tool has the id of the tool that started it."""
        about = {"toolCallId": "call_1", "agentName": "explore", "interactionId": "turn-a"}
        for first, second, ends in ((None, "helper-1", (5, 9)), ("helper-1", None, (9, 5))):
            with self.subTest(first=first):
                log = self.log()
                log.asks(1, "turn-a", "Go")
                log.says(2, "", ("call_1", "task", {"mode": "background"}))
                log.add(3, "subagent.started", about, "helper-1")
                log.asks(3, "turn-a", "Search", "helper-1")
                log.says(4, "", ("call_1", "bash", {}), agent="helper-1")
                log.gives(5, "call_1", "first", agent=first)
                log.gives(9, "call_1", "second", agent=second)
                log.used_tokens(10, copilot_usage(10, 0, 0, 5), agent="helper-1")
                events = self.read(log)
                tools = {tool.id: tool for tool in events if tool.type == "tool_call"}
                self.assertEqual({i: tool.name for i, tool in tools.items()}, {"turn-a/call_1": "task", "turn-a/call_1#2": "bash"})
                self.assertEqual([tool.end_ns for tool in tools.values()], [parse_time(at(end)) for end in ends])
                self.assertEqual([tool.output for tool in tools.values()], ["first", "second"] if first is None else ["second", "first"])
                call, = (event for event in events if event.type == "model_call")
                self.assertEqual(call.parent_tool_id, "turn-a/call_1")

    def test_rows_that_make_no_sense(self):
        log = self.log()
        log.write(tail="".join(json.dumps({"type": kind, "data": data, "timestamp": None, "agentId": agent}) + "\n"
                               for kind in (*copilot._Parser("s", "full").handlers, "made.up", None, 5)
                               for data in (None, [], {}, {"toolRequests": 5, "usage": [], "compactionTokensUsed": 1})
                               for agent in (None, "helper", 5)) + "[]\nnonsense\n\n")
        self.assertEqual(self.source.read(log.path).bad_lines, 2)

    def test_what_says_about_a_session(self):
        folder = self.temp / "session"
        self.assertEqual(workspace(folder), {})
        folder.mkdir()
        (folder / "workspace.yaml").write_bytes(
            b'id: a\nname: |-\n  two: lines\ncwd: "/work/\\u00e4"\nbroken: "a\nclient_name: \'it\'\'s\'\n'
            b'empty:\nlist:\n  - x: 1\nodd name: 1\n\xff: 1\n')
        self.assertEqual(workspace(folder), {"id": "a", "name": None, "cwd": "/work/ä", "broken": None, "client_name": "it's"})

    def test_the_folders(self):
        root, session = self.source.directory, self.source.root / "s"
        self.assertEqual(default_directory("copilot-cli", {"HOME": "/home/me"}), Path("/home/me/.copilot"))
        self.assertEqual(default_directory("copilot-cli", {"HOME": "/home/me", "COPILOT_HOME": "/else"}), Path("/else"))
        self.assertEqual(inner_folder_hint("copilot-cli", root / "session-state"), root)
        for name in ("events.jsonl", "events.12.jsonl"):
            self.assertEqual(self.source.source_of(session / name), session / "events.jsonl")
        for other in (session / "events.x.jsonl", session / "workspace.yaml", session / "files" / "events.jsonl", root / "events.jsonl",
                      self.temp / "events.jsonl"):
            self.assertIsNone(self.source.source_of(other))
        self.assertEqual([self.source.watches(parts) for parts in (("s",), ("s", "files"))], [True, False])
        found, path = source_for(session / "events.3.jsonl")
        self.assertEqual((type(found), found.directory, path), (CopilotCli, root, session / "events.jsonl"))

    def test_forks(self):
        one, two = self.log(1), self.log(2, 100, start=False)
        one.asks(1, "turn-a", "Hello")
        one.used_tokens(2, copilot_usage(10, 0, 0, 5))
        one.says(2, "Hi.")
        one.ends(2)
        two.rows = [{**one.rows[0], "data": {**one.rows[0]["data"], "sessionId": two.id}, "timestamp": at(100)}, *one.rows[1:]]
        two.resume(100)
        self.assertEqual({e.session_id for e in self.read(one, two)}, {one.id})
        self.assertEqual([self.source.read(log.path).fork for log in (one, two)], [False, True])
        # The other session is gone, so its copy is all there is.
        one.path.unlink()
        self.assertEqual([(e.session_id, e.id) for e in self.read()], [(two.id, f"{one.id}:1"), (two.id, "turn-a")])
        # The time alone does not show it when the clock was changed.
        two.rows[0]["timestamp"] = at(0)
        two.write()
        self.assertTrue(self.source.read(two.path).fork)

    def test_everything_is_saved_once(self):
        make_copilot(self.source.directory)
        self.assertFalse(self.source.follow(self.source.find()[0]).keep)
        store = Store(self.temp / "state.db", "host", 0)
        self.addCleanup(store.close)
        for source in (self.source, CopilotCli(self.source.directory), Guarded(CopilotCli, self.source.directory)):
            collector = Collector(store, [source], origins=lambda _: {})
            new, problems = collector.collect(LATER)
            self.assertEqual(problems, [])
        calls = store.db.execute("SELECT id, session_id FROM model_calls").fetchall()
        self.assertEqual(new, 0)
        self.assertEqual(len(calls), 17)
        self.assertEqual({session for call, session in calls if call.startswith(COPILOT_DEMO)}, {COPILOT_DEMO})


class Names(Case):
    """The agent has other names in its telemetry, and in hooks that someone wrote."""

    def test_settings(self):
        self.assertEqual(check_inputs({"github-copilot": "traces", "codex": "logs"}), {"copilot-cli": "traces", "codex": "logs"})
        self.assertEqual(check_inputs({"copilot-cli": "off", "copilot": "traces"}), {"copilot-cli": "off"})
        self.assertEqual(check_inputs({"copilot": "traces", "copilot-cli": "off"}), {"copilot-cli": "off"})

    def test_hooks(self):
        for name in ("copilot", "github-copilot", "copilot-cli"):
            with mock.patch.object(hook, "push") as push:
                self.assertEqual(hook.main(["--agent", name, "--session", "s", "--state", "idle"]), 0)
            self.assertEqual(push.call_args.args[0], "copilot-cli")

    def test_what_was_received_before_is_not_counted_again(self):
        store = Store(self.temp / "state.db", "host", 0)
        self.addCleanup(store.close)
        for number, name in enumerate(("codex", "github-copilot", "copilot", "copilot-cli")):
            store.record([(Path(name), (0, 0), [Turn(name, "s", f"otlp:{number}", "human", 50 - number, 60, "completed")])], 1000 * SECOND)
        self.assertEqual(inputs.received_since(store.db, "copilot-cli"), 47)
        self.assertEqual(inputs.received_since(store.db, "codex"), 50)
        periods = inputs.with_readers({}, {"copilot-cli"}, 100, lambda agent: inputs.received_since(store.db, agent))
        self.assertEqual(periods, {"copilot-cli": [[0, "files"], [47, "traces"], [100, "files"]]})
        for name, source_input, when, counts in (
                ("copilot-cli", "files", 20, True), ("copilot-cli", "files", 60, False), ("copilot-cli", "files", 200, True),
                ("github-copilot", "traces", 60, True), ("github-copilot", "traces", 200, False), ("copilot-cli", "traces", 200, False)):
            self.assertEqual(inputs.counts_from(Turn(name, "s", "t", "human", when, when + 1), source_input, periods), counts, (name, when))

    def test_a_choice_for_the_other_name_is_kept(self):
        store = Store(self.temp / "state.db", "host", 0)
        self.addCleanup(store.close)
        for saved, expected in (({"github-copilot": [[0, "traces"], [5, "off"]]}, [[0, "traces"], [5, "off"]]),
                                ({"copilot-cli": [[0, "off"]], "github-copilot": [[0, "traces"]]}, [[0, "off"]])):
            store.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (inputs.KEY, json.dumps(saved)))
            self.assertEqual(inputs.load(store.db), {"copilot-cli": expected})


class State(Live):
    def setUp(self):
        super().setUp()
        self.home = self.temp / ".copilot"
        self.proc.joinpath("stat").write_text(f"btime {EPOCH_SECONDS - 1000}\n")
        self.log = CopilotLog(self.home, 1, 0)

    def lock(self, log, pid=100):
        return log.folder / f"inuse.{pid}.hold"

    def open(self, log, pid=100, started=0):
        """A program has this session open. It started this many seconds after the made-up day began."""
        log.folder.mkdir(parents=True, exist_ok=True)
        self.hold(self.lock(log, pid), pid, comm="copilot")
        ticks = (started + 1000) * os.sysconf("SC_CLK_TCK")
        (self.proc / str(pid) / "stat").write_text(f"{pid} (copilot) S {' '.join(['1'] * 18)} {ticks} 0\n")

    def look(self, *logs):
        """The same from a source that saw every step, and from one that looks for the first time."""
        for log in logs or (self.log,):
            log.write()
        self.source = getattr(self, "source", None) or CopilotCli(self.home)
        found = [[(s.session_id[-1], s.state, s.reason, s.since_ms and (s.since_ms - START // 1_000_000) // 1000, s.pid)
                  for s in source.live(self.proc)] for source in (self.source, CopilotCli(self.home))]
        self.assertEqual(*found)
        return found[0]

    def test_a_turn(self):
        log = self.log
        self.assertEqual(self.look(), [])
        self.open(log)
        self.assertEqual(self.look(), [("1", "idle", None, None, 100)])
        log.asks(5, "turn-a", 'The words "assistant.turn_end" and "abort"')
        self.assertEqual(self.look(), [("1", "working", None, 5, 100)])
        log.says(6, "", ("call_1", "bash", {"abort": "assistant.turn_end"}))
        log.gives(7, "call_1", "ok")
        log.ends(7)
        self.assertEqual(self.look(), [("1", "working", None, 5, 100)])
        log.asks(8, "turn-a", "More", delivery="steering")
        log.loops(8, number=1)
        self.assertEqual(self.look(), [("1", "working", None, 5, 100)])
        log.says(9, "Done.")
        log.ends(9)
        log.add(9, "session.usage_checkpoint", {})
        self.assertEqual(self.look(), [("1", "idle", None, 9, 100)])
        log.asks(10, "turn-b", "Again")
        self.assertEqual(self.look(), [("1", "working", None, 10, 100)])
        log.add(11, "abort", {})
        log.ends(11)
        self.assertEqual(self.look(), [("1", "idle", None, 11, 100)])
        log.asks(12, "turn-c", "Again")
        log.ends(13)
        log.add(13, "session.error", {"message": "SECRET"})
        self.assertEqual(self.look(), [("1", "error", None, 13, 100)])
        log.shuts(14)
        self.assertEqual(self.look(), [("1", "idle", None, None, 100)])
        session, = live.copilot(self.home, self.proc)
        self.assertEqual(session, Session("copilot-cli", log.id, "idle", "native", None, None, 100, "/work/demo", client="cli"))
        self.release(self.lock(log))
        self.assertEqual(self.look(), [])

    def test_a_message_while_a_tool_runs(self):
        log = self.log
        self.open(log)
        log.asks(5, "turn-a", "Go")
        log.says(6, "", ("call_1", "bash", {}), ("call_2", "ask_user", {}))
        log.asks(7, "turn-a", "More", delivery="steering")
        self.assertEqual(self.look(), [("1", "blocked", "question", 6, 100)])
        log.gives(8, "call_1", "ok")
        log.ends(8)
        self.assertEqual(self.look(), [("1", "blocked", "question", 6, 100)])
        log.gives(9, "call_2", "Yes")
        self.assertEqual(self.look(), [("1", "working", None, 5, 100)])
        log.loops(9, number=1)
        log.says(10, "Done.")
        log.ends(10)
        self.assertEqual(self.look(), [("1", "idle", None, 10, 100)])

    def test_a_message_that_begins_a_turn(self):
        """What the turn before it still wanted does not matter."""
        log = self.log
        self.open(log)
        log.asks(5, "turn-a", "Go")
        log.says(6, "", ("call_1", "bash", {}))
        self.assertEqual(self.look(), [("1", "working", None, 5, 100)])
        log.add(7, "user.message", {"delivery": "idle", "interactionId": "turn-b"})
        log.ends(8)
        self.assertEqual(self.look(), [("1", "idle", None, 8, 100)])

    def test_a_question_of_two_agents_with_the_same_id(self):
        log = self.log
        self.open(log)
        log.asks(5, "turn-a", "Go")
        log.says(6, "", ("call_1", "ask_user", {}))
        log.says(7, "", ("call_1", "ask_user", {}), agent="helper-1")
        log.gives(8, "call_1", "Yes", agent="helper-1")
        self.assertEqual(self.look(), [("1", "blocked", "question", 6, 100)])
        log.says(9, "", ("call_1", "ask_user", {}), agent="helper-1")
        log.gives(10, "call_1", "Yes")
        self.assertEqual(self.look(), [("1", "blocked", "question", 9, 100)])

    def test_it_waits_for_the_user(self):
        log = self.log
        self.open(log)
        log.asks(5, "turn-a", "Go")
        log.says(6, "", ("call_1", "bash", {}), ("call_2", "ask_user", {"message": "SECRET"}))
        self.assertEqual(self.look(), [("1", "blocked", "question", 6, 100)])
        log.add(7, "permission.requested", {"requestId": "r1", "permissionRequest": {"toolCallId": "call_1"}})
        log.gives(8, "call_2", "Yes")
        self.assertEqual(self.look(), [("1", "blocked", "permission", 7, 100)])
        log.add(9, "permission.completed", {"requestId": "r1", "toolCallId": "call_1", "result": {"kind": "approved"}})
        self.assertEqual(self.look(), [("1", "working", None, 5, 100)])
        log.says(10, "", ("call_3", "ask_user", {}))
        log.add(11, "abort", {})
        self.assertEqual(self.look(), [("1", "idle", None, 11, 100)])

    def test_only_what_is_new_is_read(self):
        log = self.log
        log.rows.clear()
        # The first row can be the one that matters.
        log.asks(1, "turn-0", "Go", delivery="steering")
        self.open(log)
        self.assertEqual(self.look(), [("1", "working", None, 1, 100)])
        with mock.patch.object(copilot, "load") as load:
            self.source.live(self.proc)
        load.assert_not_called()
        for number in range(1, 20):
            log.asks(number, f"turn-{number}", "Go")
        log.add(20, "session.usage_checkpoint", {})
        source = CopilotCli(self.home)
        for rows, expected in ((0, 2), (0, 0), (1, 2)):
            for _ in range(rows):
                log.asks(30, "turn-30", "Go")
            log.write(tail='{"type":"abort"')
            with mock.patch.object(copilot, "load", side_effect=copilot.load) as load:
                session, = source.live(self.proc)
            self.assertEqual((session.state, load.call_count), ("working", expected))
        self.assertEqual((session.since_ms - START // 1_000_000) // 1000, 30)
        # Another file is in its place.
        log.rows = log.rows[:2]
        log.says(2, "Done.")
        log.ends(2)
        log.write(name="new.jsonl", tail=" " * 99_999 + "\n")
        os.replace(log.folder / "new.jsonl", log.path)
        self.assertEqual([s.state for s in source.live(self.proc)], ["idle"])

    def test_subagents(self):
        log = self.log
        self.open(log)
        log.asks(5, "turn-a", "Go")
        about = {"toolCallId": "call_1", "agentName": "explore", "interactionId": "turn-a"}
        log.add(6, "subagent.started", about, "helper-1")
        log.asks(6, "turn-a", "Search", "helper-1")
        log.says(7, "Found.", agent="helper-1")
        log.ends(7, "helper-1")
        self.assertEqual(self.look(), [("1", "working", None, 5, 100)])
        # It goes on in the background.
        log.says(8, "Done.")
        log.ends(8)
        self.assertEqual(self.look(), [("1", "working", None, 6, 100)])
        log.add(9, "permission.requested", {"requestId": "r1"}, "helper-1")
        self.assertEqual(self.look(), [("1", "blocked", "permission", 9, 100)])
        log.ends(10)
        self.assertEqual(self.look(), [("1", "blocked", "permission", 9, 100)])
        log.add(11, "permission.completed", {"requestId": "r1"}, "helper-1")
        log.add(12, "subagent.failed", about, "helper-1")
        self.assertEqual(self.look(), [("1", "idle", None, 10, 100)])

    def test_a_crash(self):
        """The session is opened again, and its last turn never ended."""
        self.log.asks(5, "turn-a", "Go")
        self.log.says(6, "", ("call_1", "ask_user", {}))
        self.open(self.log, 99)
        self.release(self.lock(self.log, 99))
        self.open(self.log, started=60)
        self.assertEqual(self.look(), [("1", "idle", None, None, 100)])
        self.log.resume(61)
        self.log.asks(62, "turn-b", "Go on")
        self.assertEqual(self.look(), [("1", "working", None, 62, 100)])

    def test_a_turn_that_begins_with_the_program(self):
        self.log.asks(60, "turn-a", "Go")
        self.open(self.log, started=60)
        self.assertEqual(self.look(), [("1", "working", None, 60, 100)])

    def test_nothing_before_it_was_opened_is_read(self):
        self.open(self.log)
        for resumed, expected in (({}, 1), ({"alreadyInUse": True}, 3)):
            with self.subTest(resumed=resumed):
                self.log.rows.clear()
                self.log.asks(5, "turn-a", "Go")
                self.log.resume(61, **resumed)
                self.log.write()
                with mock.patch.object(copilot, "load", side_effect=copilot.load) as load:
                    live.copilot(self.home, self.proc)
                self.assertEqual(load.call_count, expected)

    def test_a_second_program_opens_it(self):
        """The first one goes on. Copilot makes up results for its tools, as after a crash."""
        for tool, state in (("bash", ("working", None, 5)), ("ask_user", ("blocked", "question", 6))):
            # The names of the locks are not in the order in which the programs started.
            for first, second in ((100, 200), (200, 100)):
                with self.subTest(tool=tool, first=first):
                    log = self.log = CopilotLog(self.home, self.log.number + 1, 0)
                    self.open(log, first)
                    log.asks(5, "turn-a", "Go")
                    log.says(6, "", ("call_1", tool, {}))
                    number = str(log.number)
                    self.assertEqual(self.look(), [(number, *state, first)])
                    self.open(log, second, started=60)
                    log.resume(61, alreadyInUse=True)
                    log.gives(61, "call_1", error="Interrupted", turn="resume")
                    self.assertEqual(self.look(), [(number, *state, None)])
                    log.gives(70, "call_1", "ok")
                    log.loops(70)
                    log.says(71, "Done.")
                    log.ends(71)
                    self.assertEqual(self.look(), [(number, "idle", None, 71, None)])
                    for pid in (first, second):
                        self.release(self.lock(log, pid))

    def test_the_first_of_two_programs_is_killed(self):
        self.log.asks(5, "turn-a", "Go")
        self.open(self.log)
        self.open(self.log, 200, started=60)
        self.log.resume(61, alreadyInUse=True)
        # Only one of them says when it started.
        (self.proc / "200" / "stat").unlink()
        self.assertEqual(self.look(), [("1", "working", None, 5, None)])
        self.open(self.log, 200, started=60)
        self.release(self.lock(self.log))
        self.assertEqual(self.look(), [("1", "idle", None, None, 200)])

    def test_who_has_it_open(self):
        for made, last, client in (
                ("github/cli", "vscode-agent-host", "ide"), ("vscode-agent-host", "github/cli", "cli"), ("github/cli", None, "cli"),
                ("vscode-agent-host", None, "ide"), ("github/cli", "made-up", None), (None, None, None)):
            with self.subTest(made=made, last=last):
                self.log.about |= {"client_name": made, "last_client_name": last}
                self.log.write()
                self.open(self.log)
                session, = live.copilot(self.home, self.proc)
                self.assertEqual((session.client, session.pid), (client, 100 if client == "cli" else None))

    def test_a_program_that_has_just_ended(self):
        self.log.asks(5, "turn-a", "Go")
        self.open(self.log)
        (self.proc / "100" / "stat").unlink()
        self.assertEqual([row[1] for row in self.look()], ["unknown"])

    def test_a_file_that_was_split(self):
        log = self.log
        self.open(log)
        log.asks(5, "turn-a", "Go")
        self.assertEqual(self.look(), [("1", "working", None, 5, 100)])
        os.rename(log.path, log.path.with_name("events.1.jsonl"))
        log.rows = [{**row, "checkpoint": True} for row in log.rows]
        self.assertEqual(self.look(), [("1", "working", None, 5, 100)])

    def test_only_the_cli_has_a_process_for_one_session(self):
        other = CopilotLog(self.home, 2, 0, client="vscode-agent-host")
        self.open(self.log)
        self.open(other, 200)
        found = self.look(self.log, other)
        self.assertEqual([(row[0], row[4]) for row in found], [("1", 100), ("2", None)])
        session, *_ = live.copilot(self.home, self.proc)
        self.assertTrue(orchestrator.own_process(session))
        self.assertFalse(orchestrator.own_process(replace(session, pid=None)))
        # After a fork it has both open.
        third = CopilotLog(self.home, 3, 0)
        self.open(third)
        self.assertEqual([(row[0], row[4]) for row in self.look(self.log, other, third)], [("1", None), ("2", None), ("3", None)])

    def test_a_session_without_a_file_yet(self):
        self.open(self.log)
        self.assertEqual([(s.state, s.client, s.pid) for s in live.copilot(self.home, self.proc)], [("idle", None, None)])

    def test_a_file_that_cannot_be_read(self):
        other = CopilotLog(self.home, 2, 0)
        for log, pid in ((self.log, 100), (other, 200)):
            self.open(log, pid)
            log.write()
        with mock.patch.object(copilot.Look, "update", side_effect=(PermissionError, None)):
            self.assertEqual([s.state for s in live.copilot(self.home, self.proc)], ["unknown", "idle"])

    def test_the_folders_to_watch(self):
        source = CopilotCli(self.home)
        self.assertTrue(source.own_process)
        self.assertEqual(source.live_folders(), [self.home / "session-state"])
        self.open(self.log)
        (self.log.folder / "inuse.x.hold").touch()
        self.assertEqual(source.live_folders(), [self.home / "session-state", self.log.folder])


if __name__ == "__main__":
    unittest.main()
