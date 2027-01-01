"""OpenAI Codex, with the made-up sessions of make_fixtures.py."""

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from make_fixtures import (
    APP, BRANCH, CODE, CODEX, CONTINUED, DEMO, DESKTOP, EARLIER, EPOCH_SECONDS, HELPER, IMPORTED, REVIEW, UNLISTED, Rollout, at, codex_events,
    codex_goes_on, codex_import, codex_imports, codex_thread, codex_usage, make_codex)
from stintd import cli, codex, doctor, inputs, live, orchestrator
from stintd.codex import Codex
from stintd.events import Tokens
from stintd.guard import Guarded
from stintd.otlp import span
from stintd.pricing import cost_nano_usd
from stintd.pricing import use as use_prices
from stintd.session import Session
from stintd.sources import default_directory, inner_folder_hint, source_for
from stintd.store import SECOND, Store
from stintd.sync import Collector
from stintd.transcript import parse_time
from test_live import Live

START = parse_time(at(0))
LATER = START + 3600 * SECOND


class Case(unittest.TestCase):
    def setUp(self):
        use_prices(None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.temp = Path(folder.name)
        self.source = Codex(self.temp / ".codex")

    def rollout(self, number=50, when=0, **about):
        return Rollout(self.source.directory, codex_thread(number), when, **about)

    def read(self, *rollouts, content="full"):
        for one in rollouts:
            one.write()
        found = self.source.originals([self.source.read(path, content=content) for path in self.source.find()])
        return [event for _, transcript in found for event in transcript.events()]

    def of(self, kind, *rollouts):
        return [event for event in self.read(*rollouts) if event.type == kind]


class Fixtures(Case):
    """The facts a reader would check by hand, apart from expected.jsonl."""

    def setUp(self):
        super().setUp()
        self.source = Codex(CODEX)
        self.events = self.read()
        self.turns = {e.id: e for e in self.events if e.type == "turn"}
        self.calls = {e.id: e for e in self.events if e.type == "model_call"}
        self.tools = {e.id: e for e in self.events if e.type == "tool_call"}

    def call(self, thread, response):
        return self.calls[f"{thread}:{response}"]

    def test_matches_the_expected_events(self):
        self.assertEqual(codex_events(CODEX).encode(), (CODEX / "expected.jsonl").read_bytes())
        make_codex(self.temp)
        files = lambda home: {p.relative_to(home): p.read_bytes() for p in home.rglob("*.json*") if p.name != "expected.jsonl"}
        self.assertEqual(files(self.temp), files(CODEX))

    def test_the_events_command_finds_the_source_from_the_name(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["events", "--content", *map(str, self.source.find())]), 0)
        self.assertEqual(sorted(out.getvalue().splitlines()), sorted((CODEX / "expected.jsonl").read_text("utf-8").splitlines()))

    def test_turns(self):
        self.assertEqual({i: (t.session_id, t.origin, t.outcome, t.client) for i, t in self.turns.items()}, {
            "turn-a": (DEMO, "human", "completed", "cli"), "turn-b": (DEMO, "human", "interrupted", "cli"),
            "turn-c": (DEMO, "human", "error", "cli"), "turn-d": (DEMO, "system", "completed", "cli"),
            # A fork says that it was cut off, but it goes on in the thread that it belongs to.
            "turn-e": (DEMO, "human", None, "cli"), "turn-f": (CODE, "unknown", "completed", "sdk"),
            "turn-g": (BRANCH, "human", "completed", "cli"), "turn-j": (EARLIER, "unknown", "completed", "ide"),
            "turn-k": (DESKTOP, "human", None, "app"), "turn-l": (APP, "human", "completed", "app"),
            "turn-m": (CONTINUED, "unknown", "completed", "app")})
        self.assertEqual((self.turns["turn-a"].prompt, self.turns["turn-a"].title), ("Größe prüfen ✓", "Größe"))
        self.assertEqual({t.project for t in self.turns.values()}, {"/work/demo", "/work/api", "/work/old", "/work/app", None})

    def test_tokens_never_overlap(self):
        self.assertEqual(self.call(DEMO, "resp_a1").tokens, Tokens(150, 1000, 50, 0, 40, 10))
        # More cached tokens than there were, and none at all.
        self.assertIsNone(self.calls[f"{DEMO}:resp_0#509725"].tokens)
        self.assertIsNone(self.call(DESKTOP, "resp_k1").tokens)
        self.assertEqual(sum(c.tokens.total for c in self.calls.values() if c.tokens and c.session_id == DEMO and not c.subagent_name),
                         sum((1240, 1420, 300_100, 1010, 1110, 2300, 105, 115)))

    def test_costs(self):
        # By hand, in nano-dollars: each bucket at its own price.
        self.assertEqual(self.call(DEMO, "resp_a1").cost_nano_usd, 150 * 2000 + 1000 * 100 + 50 * 2500 + 40 * 10_000)
        # Fast, for a long prompt.
        self.assertEqual(self.call(DEMO, "resp_b1").cost_nano_usd, 2 * (100_000 * 4000 + 200_000 * 200 + 100 * 15_000))
        self.assertEqual([self.call(APP, f"resp_l{n}").cost_nano_usd for n in (1, 2)],
                         [800 * 100 + 200 * 125 + 50 * 500, 300 * 100 + 1000 * 10 + 10 * 500])
        # Flex, a model without a price, a reviewer without one, and a cache write without one.
        for thread, response in ((DEMO, "resp_b2"), (DEMO, "resp_b3"), ("guardian", "resp_r1"), (CODE, "resp_f1")):
            self.assertIsNone(self.call(thread, response).cost_nano_usd)

    def test_a_summary_and_a_command_of_the_user_are_not_turns(self):
        self.assertFalse({"turn-compact", "turn-shell"} & self.turns.keys())
        self.assertEqual((self.call(DEMO, "resp_s1").turn_id, self.call(DEMO, "resp_s1").tokens.total), (None, 2300))

    def test_an_answer_without_an_id_of_its_own_still_counts(self):
        found = [c for i, c in self.calls.items() if "resp_0" in i]
        self.assertEqual([c.tokens and c.tokens.total for c in found], [105, 115, None])
        tools = [self.tools["turn-d/call_0"], self.tools["turn-d/call_0#2"]]
        self.assertEqual([(t.output, t.model_call_id) for t in tools], [("a", found[0].id), ("b", found[1].id)])

    def test_tools(self):
        first, second = self.tools["turn-a/call_1"], self.tools["turn-a/call_2"]
        self.assertEqual((first.name, first.error, first.model_call_id), ("exec_command", True, f"{DEMO}:resp_a1"))
        self.assertEqual((second.name, second.error, second.output), ("mcp__files__read", False, "one"))
        self.assertEqual((first.end_ns - first.start_ns, second.end_ns - second.start_ns), (2 * SECOND, 3 * SECOND))
        # The model wrote code. Nothing says which command belongs to it, so its failure is not known.
        self.assertEqual((self.tools["turn-f/call_x"].name, self.tools["turn-f/call_x"].error), ("exec", False))
        self.assertEqual(self.tools["turn-f/ws_1"].name, "web_search")
        # It was cut off, or still runs.
        self.assertEqual([self.tools[i].end_ns for i in ("turn-b/call_1", "turn-e/call_9")], [None, None])

    def test_a_subagent_belongs_to_the_turn_that_launched_it(self):
        call, tool = self.call(HELPER, "resp_h1"), self.tools["turn-h/call_y"]
        self.assertEqual((call.session_id, call.turn_id, call.subagent_id, call.subagent_name), (CODE, "turn-f", HELPER, "explorer"))
        self.assertEqual((tool.session_id, tool.turn_id), (CODE, "turn-f"))

    def test_a_review_counts_once(self):
        """It is in the file of the thread that asked for it, and in one of its own."""
        call = self.call("guardian", "resp_r1")
        self.assertEqual((call.session_id, call.turn_id, call.subagent_name, call.tokens.total), (DEMO, "turn-a", "guardian", 305))
        path, = (path for path in self.source.find() if REVIEW in path.name)
        alone, = self.source.read(path).model_calls
        self.assertEqual((alone.id, alone.session_id, alone.turn_id, alone.subagent_name), (call.id, DEMO, "turn-a", "guardian"))

    def test_an_older_version_only_has_a_total(self):
        calls = [c for c in self.calls.values() if c.session_id == EARLIER]
        # The same total twice, and one that only says that the window is full, are not calls.
        self.assertEqual([c.tokens for c in calls], [Tokens(400, 600, 0, 0, 50, 20), Tokens(100, 1000, 0, 0, 30, 0)])
        self.assertEqual([c.cost_nano_usd for c in calls], [400 * 2500 + 600 * 250 + 50 * 15_000, 100 * 2500 + 1000 * 250 + 30 * 15_000])
        self.assertEqual([c.output for c in calls], [None, "Noted."])

    def test_only_t3_code_has_a_hint(self):
        for path in self.source.find():
            transcript = self.source.read(path)
            hinted = CODE in path.name or HELPER in path.name
            self.assertEqual(set(transcript.hints.values()), {"t3code"} if hinted else set())
            if hinted:
                self.assertEqual(transcript.hints.keys(), {(e.type, e.id) for e in (*transcript.turns, *transcript.model_calls)})

    def test_content(self):
        for mode in ("metadata_only", "no_tool_content", "full"):
            events = repr(self.read(content=mode))
            # Instructions, encrypted reasoning, errors, summaries, and who uses it.
            self.assertNotIn("SECRET", events)
            self.assertEqual(["Größe prüfen" in events, "Two files." in events, "Suche im Netz" in events], [mode != "metadata_only"] * 3)
            self.assertEqual(["cannot open" in events, "sleep 9" in events, "made up" in events], [mode == "full"] * 3)

    def test_what_is_sent(self):
        def sent(event):
            return {a["key"]: next(iter(a["value"].values())) for a in span(event)["attributes"]}

        self.assertEqual(sent(self.call(DEMO, "resp_a1"))["gen_ai.response.id"], "resp_a1")
        repeated = next(c for i, c in self.calls.items() if "resp_0#" in i)
        self.assertEqual(sent(repeated)["gen_ai.response.id"], "resp_0")
        # Only Codex itself can give an id to a call, and older versions did not.
        self.assertNotIn("gen_ai.response.id", sent(next(c for c in self.calls.values() if c.session_id == EARLIER)))
        self.assertEqual([sent(self.tools[i])["gen_ai.tool.call.id"] for i in ("turn-a/call_1", "turn-d/call_0#2")], ["call_1", "call_0"])
        self.assertEqual((sent(repeated)["gen_ai.provider.name"], sent(self.call(DESKTOP, "resp_k1"))["gen_ai.provider.name"]),
                         ("openai", "made-up-provider"))
        # Who served a whole turn is not one answer.
        self.assertNotIn("gen_ai.provider.name", sent(self.turns["turn-a"]))

    def test_the_guard_accepts_all_of_it(self):
        source = Guarded(Codex, CODEX)
        pairs = source.originals([source.read(path) for path in source.find()])
        self.assertEqual(sorted(map(repr, self.events)), sorted(repr(e) for _, kept in pairs for e in kept.events()))
        self.assertEqual(source.problems, [])


class Forks(Case):
    def test_a_copy_keeps_the_time_at_which_it_happened(self):
        """Codex gives the rows that it copies the time of the copy, which can be on another day."""
        make_codex(self.source.directory)
        original, = (path for path in self.source.find() if DEMO in path.name)
        original.unlink()
        for event in self.read():
            if event.id in ("turn-a", f"{DEMO}:resp_a1", "turn-a/call_1"):
                self.assertEqual((event.session_id, event.start_ns), (BRANCH, START + SECOND))
                self.assertEqual(event.end_ns, START + (9 if event.type == "turn" else 1) * SECOND)
        # Nobody knows how this turn ended.
        self.assertIsNone(next(e for e in self.read() if e.id == "turn-e").outcome)

    def test_the_original_wins_in_any_order(self):
        make_codex(self.source.directory)
        transcripts = [self.source.read(path) for path in self.source.find()]
        for order in (transcripts, transcripts[::-1]):
            found = [e for _, t in self.source.originals(order) for e in t.events()]
            self.assertEqual({e.session_id for e in found if e.id in ("turn-a", f"{DEMO}:resp_a1")}, {DEMO})
            self.assertEqual(len({(e.type, e.id) for e in found}), len(found))

    def test_a_subagent_of_an_older_version_starts_with_the_total_of_its_parent(self):
        helper = self.rollout(61, 20, records=False, source={"subagent": {"thread_spawn": {"parent_thread_id": codex_thread(60)}}})
        del helper.rows[0]["payload"]["session_id"]
        helper.event(20, "task_started", turn_id="turn-1", started_at=EPOCH_SECONDS + 1)
        helper.total = [5000, 0, 0, 100, 0]
        helper.counted(20, codex_usage(5000, 0, 0, 100))
        helper.total = [0] * 5
        helper.begin(21, "turn-2")
        helper.used(22, None, codex_usage(70, 0, 0, 7))
        call, = self.read(helper)
        self.assertEqual((call.session_id, call.turn_id, call.tokens.total), (codex_thread(60), None, 77))

    def test_a_file_that_goes_on_with_another_one_does_not_count_its_total(self):
        later = self.rollout(62)
        later.total = [5000, 0, 0, 100, 0]
        later.begin(1, "turn-1", "Go on")
        later.counted(1, codex_usage(5000, 0, 0, 100))
        later.used(2, "resp_1", codex_usage(70, 0, 0, 7))
        call, = self.of("model_call", later)
        self.assertEqual(call.tokens.total, 77)


class Reading(Case):
    def test_following_gives_the_same_as_reading(self):
        """Line by line, with everything that is saved forgotten, as the service does."""
        for path in Codex(CODEX).find():
            lines, grown = path.read_bytes().splitlines(keepends=True), self.source.root / "sessions" / path.name
            grown.parent.mkdir(parents=True, exist_ok=True)
            grown.write_bytes(b"")
            follower, saved = self.source.follow(grown, "full"), {}
            for line in lines:
                with grown.open("ab") as handle:
                    handle.write(line)
                ready = [e for e in follower.update().events() if (e.outcome if e.type == "turn" else e.end_ns)]
                for event in ready:
                    self.assertEqual(saved.setdefault((event.type, event.id), event), event)
                follower.forget(ready)
            whole = [e for e in self.source.read(grown).events() if (e.outcome if e.type == "turn" else e.end_ns)]
            self.assertEqual(sorted(map(repr, saved.values())), sorted(map(repr, whole)))
            self.assertEqual(follower.update().model_calls, [])

    def test_the_service_counts_each_call_once(self):
        make_codex(self.source.directory)
        store = Store(self.temp / "state.db", "host", START - SECOND)
        self.addCleanup(store.close)
        for _ in range(2):
            new, problems = Collector(store, [self.source], origins=lambda _: {}).collect(LATER)
            self.assertEqual(problems, [])
        self.assertEqual(new, 0)
        totals = {}
        for counter in store.counters():
            if counter.name == "stintd.tokens" and counter.labels["type"] != "reasoning":
                totals[counter.labels["client"]] = totals.get(counter.labels["client"], 0) + counter.value
        expected = {}
        for event in self.read():
            if event.type == "model_call" and event.tokens:
                expected[event.client] = expected.get(event.client, 0) + event.tokens.total
        self.assertEqual(totals, expected)
        # Codex moves a file when its thread is archived.
        path = self.source.find()[-1]
        moved = self.source.root / "archived_sessions" / path.name
        path.rename(moved)
        self.assertEqual(Collector(store, [self.source], origins=lambda _: {}).collect(LATER + SECOND), (0, []))

    def test_a_late_result_finds_its_tool(self):
        rollout = self.rollout()
        rollout.begin(1, "turn-1", "Go")
        rollout.calls(2, "call_1")
        rollout.write()
        follower = self.source.follow(rollout.path)
        # Not saved before it is known which call asked for it, because that cannot be added.
        rollout.gives(3, "call_1", "ok")
        rollout.write()
        tool, = follower.update().tool_calls
        self.assertEqual((tool.end_ns, tool.model_call_id), (None, None))
        rollout.used(4, "resp_1", codex_usage(10, 0, 0, 1))
        rollout.write()
        transcript = follower.update()
        tool, = transcript.tool_calls
        self.assertEqual((tool.end_ns, tool.model_call_id), (START + 3 * SECOND, transcript.model_calls[0].id))

    def test_a_turn_that_never_ended(self):
        rollout = self.rollout()
        rollout.begin(1, "turn-1", "Go")
        rollout.calls(2, "call_1")
        rollout.begin(10, "turn-2", "Again")
        rollout.end(11)
        # The same turn goes on after Codex was started again.
        rollout.begin(20, "turn-2", trigger="daemon_recovery")
        first, second = self.of("turn", rollout)
        self.assertEqual((first.outcome, first.end_ns), ("interrupted", START + 2 * SECOND))
        self.assertEqual((second.outcome, second.start_ns), (None, START + 10 * SECOND))

    def test_only_the_tools_of_a_turn_that_was_cut_off_are_ready(self):
        """Nothing will say which call asked for them any more. A tool of another turn still waits for that."""
        rollout = self.rollout()
        rollout.calls(1, "call_0")
        rollout.gives(2, "call_0", "ok")
        rollout.begin(3, "turn-1", "Go")
        rollout.calls(4, "call_1")
        rollout.gives(5, "call_1", "ok")
        rollout.abort(6)
        tools = {tool.id: tool.end_ns for tool in self.of("tool_call", rollout)}
        self.assertEqual(tools, {f"{rollout.thread}/call_0": None, "turn-1/call_1": START + 5 * SECOND})

    def test_a_file_with_another_name_and_a_damaged_line(self):
        """`stintd events` reads a copy too. Ids come from what the file says, not from its name."""
        rollout = self.rollout()
        rollout.begin(1, "turn-1", "Go")
        rollout.used(2, "resp_1", codex_usage(10, 0, 0, 1))
        del rollout.rows[-2]["payload"]["thread_id"]
        rollout.write()
        copy = rollout.path.with_name("copy.jsonl")
        copy.write_bytes(rollout.path.read_bytes() + b"{damaged\n")
        transcript = self.source.read(copy)
        self.assertEqual((transcript.bad_lines, transcript.session_id), (1, rollout.thread))
        self.assertEqual([call.id for call in transcript.model_calls], [f"{rollout.thread}:resp_1"])

    def test_who_began_a_turn(self):
        rollout, wanted = self.rollout(), {}
        for number, (trigger, more, origin) in enumerate((
            ("user", {}, "human"), ("exec", {}, "human"), ("goal", {}, "system"), ("memory_consolidation", {}, "system"),
            ("made-up", {}, "unknown"), (["a list"], {}, "unknown"), (None, {"initiating_agent_path": "/root/a"}, "agent"),
            (None, {"parent_turn_id": "turn-0"}, "agent"), (None, {"root_turn_id": "x"}, "unknown"),
        )):
            turn = f"turn-{number}"
            rollout.event(number, "task_started", turn_id=turn, turn_attribution={"turn_id": turn, "turn_trigger": trigger, **more})
            rollout.event(number, "task_complete", turn_id=turn)
            wanted[turn] = origin
        self.assertEqual({t.id: t.origin for t in self.of("turn", rollout)}, wanted)

    def test_the_program(self):
        names = {"codex-tui": "cli", "codex_cli_rs": "cli", "codex_exec": "cli", "Codex Desktop": "app", "codex_vscode": "ide",
                 "codex_sdk_ts": "sdk", "T3 Code": "sdk", "someone's tool": None, "": None}
        # The desktop app says "vscode" too, so `source` means nothing.
        cases = [(originator, client, source) for originator, client in names.items() for source in ("cli", "exec", "vscode")]
        for number, (originator, client, source) in enumerate(cases):
            rollout = self.rollout(number, originator=originator, source=source)
            rollout.begin(1, "turn-1", "Go")
            rollout.write()
            turn, = self.source.read(rollout.path).turns
            self.assertEqual(turn.client, client)

    def test_a_review_that_the_user_asked_for_is_a_turn(self):
        rollout = self.rollout()
        rollout.begin(1, "turn-1", trigger=None)
        rollout.done(1, "EnteredReviewMode", id="r")
        rollout.end(2)
        self.assertEqual([t.outcome for t in self.of("turn", rollout)], ["completed"])

    def test_failures_in_both_kinds_of_history(self):
        rollout = self.rollout(records=False)
        rollout.begin(1, "turn-1", "Go")
        for call_id in ("bad-mcp", "good-mcp", "bad-patch", "good-patch", "declined"):
            rollout.calls(2, call_id)
        rollout.used(2, None, codex_usage(10, 0, 0, 1))
        rollout.event(3, "mcp_tool_call_end", call_id="bad-mcp", result={"Err": "no"})
        rollout.event(3, "mcp_tool_call_end", call_id="good-mcp", result={"Ok": {}})
        rollout.event(3, "patch_apply_end", call_id="bad-patch", success=False)
        rollout.event(3, "patch_apply_end", call_id="good-patch", success=True)
        rollout.done(3, "FileChange", id="declined", status="declined")
        self.assertEqual({t.id.partition("/")[2] for t in self.of("tool_call", rollout) if t.error}, {"bad-mcp", "bad-patch", "declined"})

    def test_the_folder_can_change(self):
        rollout = self.rollout()
        rollout.begin(1, "turn-1", "Go")
        rollout.used(2, "resp_1", codex_usage(10, 0, 0, 1))
        rollout.end(3)
        rollout.cwd = "/work/other"
        rollout.begin(4, "turn-2", "Go")
        rollout.used(5, "resp_2", codex_usage(10, 0, 0, 1))
        self.assertEqual([e.project for e in self.read(rollout)], ["/work/demo"] * 2 + ["/work/other"] * 2)

    def test_only_the_text_of_a_result_is_kept(self):
        image, sound = {"type": "input_image", "image_url": "data:SECRET"}, {"type": "input_audio", "audio_url": "data:SECRET"}
        hidden, text = {"type": "encrypted_content", "encrypted_content": "SECRET"}, {"type": "input_text", "text": "one"}
        results = ([image], [image, sound, hidden], [image, text], "two", {"a": 1}, [{"b": 2}], [])
        rollout = self.rollout()
        rollout.begin(1, "turn-1", "Go")
        for number, result in enumerate(results):
            rollout.calls(2, f"call_{number}")
            rollout.gives(3, f"call_{number}", result)
        rollout.end(4)
        tools = self.of("tool_call", rollout)
        self.assertEqual([tool.output for tool in tools], [None, None, "one", "two", '{"a":1}', '[{"b":2}]', "[]"])
        self.assertTrue(all(tool.end_ns for tool in tools))

    def test_each_kind_of_result_ends_its_tool(self):
        kinds = {"function_call": "function_call_output", "custom_tool_call": "custom_tool_call_output",
                 "tool_search_call": "tool_search_output", "local_shell_call": "local_shell_call_output"}
        rollout = self.rollout()
        rollout.begin(1, "turn-1", "Go")
        for asks, answers in kinds.items():
            rollout.calls(2, f"call_{asks}", kind=asks)
            rollout.gives(3, f"call_{asks}", "ok", answers)
        rollout.end(4)
        self.assertEqual([tool.end_ns for tool in self.of("tool_call", rollout)], [START + 3 * SECOND] * 4)

    def test_an_answer_without_an_id_exports_none(self):
        rollout = self.rollout()
        rollout.begin(1, "turn-1", "Go")
        rollout.used(2, None, codex_usage(10, 0, 0, 1))
        rollout.used(3, None, codex_usage(20, 0, 0, 2))
        rollout.end(4)
        review = self.rollout(51, source={"subagent": {"other": "guardian"}}, thread_source="guardian_review")
        review.begin(2, "turn-2", trigger="guardian_review", root="turn-1")
        review.used(3, None, codex_usage(10, 0, 0, 1))
        calls = self.of("model_call", rollout, review)
        self.assertEqual(sorted(call.tokens.total for call in calls), [11, 11, 22])
        for call in calls:
            sent = span(call)
            self.assertNotIn("gen_ai.response.id", {a["key"] for a in sent["attributes"]})
            self.assertNotIn("None", repr(call.id))

    def test_what_a_review_costs_is_only_known_with_its_tier(self):
        """Its own file, and that of the thread that asked for it, can each say something about it."""
        price = 100 * 2000 + 10 * 10_000
        # {(tier of the thread, tier in the file of the reviewer): cost}
        cases = {("priority", "unknown"): None, ("priority", None): price, (None, "unknown"): price, (None, None): price,
                 (None, "flex"): price, ("flex", "flex"): None}
        for (tier, own), expected in cases.items():
            shutil.rmtree(self.source.directory, ignore_errors=True)
            usage = codex_usage(100, 0, 0, 10)
            asks = self.rollout()
            asks.settings(0, tier)
            asks.begin(1, "turn-1", "Go")
            asks.event(3, "raw_response_completed", response_id="resp_r", token_usage=usage,
                       guardian={"parent_turn_id": "turn-1", "model": "gpt-6.2-sol"})
            asks.end(4)
            review = self.rollout(51, 2, session_id=asks.thread, source={"subagent": {"other": "guardian"}}, thread_source="guardian_review")
            if own != "unknown":
                review.settings(2, own)
            review.begin(2, "turn-2", trigger="guardian_review", root="turn-1")
            # A little later than in the other file.
            review.used(3, "resp_r", usage)
            review.end(4)
            for rollout in (asks, review):
                rollout.write()
            with self.subTest(tier=tier, own=own), tempfile.TemporaryDirectory() as folder:
                store = Store(Path(folder) / "state.db", "host", START - SECOND)
                self.addCleanup(store.close)
                Collector(store, [self.source], origins=lambda _: {}).collect(LATER)
                cost = sum(c.value for c in store.counters() if c.name == "stintd.cost.usd")
                self.assertEqual(cost or None, expected)

    def test_a_file_outside_of_codex_does_not_use_the_folder_of_the_user(self):
        """Its titles and imports say nothing about a file that is somewhere else."""
        make_codex(self.source.directory)
        lone = self.temp / "elsewhere" / f"rollout-2026-01-02T03-00-00-{DEMO}.jsonl"
        lone.parent.mkdir()
        shutil.copy(next(path for path in self.source.find() if DEMO in path.name), lone)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.source.directory)}):
            source, path = source_for(lone)
            self.assertEqual((source.directory, path), (lone.parent, lone))
            self.assertEqual({turn.title for turn in source.read(path, content="full").turns}, {None})

    def test_strange_rows_are_skipped(self):
        rollout = self.rollout()
        rollout.begin(1, "turn-1", "Go")
        good = self.read(rollout)
        values = (None, 7, "text", [], {}, {"type": []}, {"id": {}, "type": "function_call", "name": 5, "call_id": [], "arguments": 9})
        for kind in ("session_meta", "turn_context", "token_usage_record", "response_item", "event_msg", "new_kind", None, {}):
            for value in values:
                rollout.add(1, kind, value)
        for kind in ("task_started", "task_complete", "turn_aborted", "token_count", "thread_settings_applied", "user_message",
                     "raw_response_completed", "mcp_tool_call_end", "patch_apply_end", "item_completed"):
            for value in ({}, {"info": 5, "item": [], "guardian": {}, "result": 1, "message": 1, "thread_settings": "x"}):
                rollout.event(1, kind, **value)
        found = self.read(rollout)
        self.assertEqual([t.id for t in found if t.type == "turn"][0], good[0].id)
        for event in found:
            self.assertIsNone(getattr(event, "tokens", None))
        source = Guarded(Codex, self.source.directory)
        source.read(source.find()[0])

    def test_numbers_that_are_not_counts(self):
        good = codex_usage(100, 10, 5, 20, 3)
        without = lambda *names: {name: count for name, count in good.items() if name not in names}
        cases = [({**good, **change}, None) for change in (
            {"input_tokens": None}, {"cached_input_tokens": -1}, {"output_tokens": "20"}, {"input_tokens": True},
            {"cached_input_tokens": 96}, {"reasoning_output_tokens": 21})]
        cases += [(good, Tokens(85, 10, 5, 0, 20, 3)), (without("cache_write_input_tokens"), Tokens(90, 10, 0, 0, 20, 3)),
                  (without("cached_input_tokens"), None)]
        rollout = self.rollout()
        rollout.begin(1, "turn-1", "Go")
        for number, (usage, _) in enumerate(cases):
            rollout.used(2, f"resp_{number}", good)
            rollout.rows[-2]["payload"]["usage"] = usage
        self.assertEqual([call.tokens for call in self.of("model_call", rollout)], [expected for _, expected in cases])

    def test_the_folders(self):
        make_codex(self.source.directory)
        found = self.source.find()
        self.assertEqual(len(found), 11)
        for path in found:
            self.assertEqual(self.source.source_of(path), path)
        sessions = self.source.root / "sessions"
        for path in (sessions, sessions / "notes.jsonl", self.source.root / found[0].name, self.source.root / "session_index.jsonl",
                     Path("/elsewhere") / found[0].name):
            self.assertIsNone(self.source.source_of(path))
        self.assertEqual([self.source.watches(parts) for parts in (("sessions",), ("sessions", "2026"), ("archived_sessions",), ("log",))],
                         [True, True, True, False])
        for path in found:
            source, read = source_for(path)
            self.assertEqual((source.id, source.directory, read), ("codex", self.source.directory, path))
        self.assertEqual(default_directory("codex", {"HOME": "/h", "CODEX_HOME": "/c"}), Path("/c"))
        self.assertEqual(inner_folder_hint("codex", sessions), self.source.root)
        # Going back to an earlier point makes another file for the same thread.
        self.assertEqual(codex.thread_of(f"rollout-2026-01-02T03-00-00-{DEMO}_{CODE}.jsonl"), DEMO)
        self.assertEqual(Codex(self.temp / "none").find(), [])

    def test_a_new_title_is_noticed(self):
        make_codex(self.source.directory)
        self.assertEqual(self.source.title(DEMO), "Größe")
        with (self.source.root / "session_index.jsonl").open("a") as handle:
            handle.write(f'5\n{json.dumps({"id": DEMO, "thread_name": "New"})}\n')
        self.assertEqual((self.source.title(DEMO), self.source.title(HELPER)), ("New", None))
        (self.source.root / "session_index.jsonl").unlink()
        self.assertIsNone(self.source.title(DEMO))

    def test_doctor_reports_what_cannot_be_read(self):
        make_codex(self.source.directory)
        check = lambda: doctor.check_agent(self.source, LATER)
        self.assertEqual(check().status, "ok")
        for number in range(1, 3):
            (self.source.root / "sessions" / f"rollout-{number}.jsonl.zst").touch()
            self.assertEqual(check().status, "warn")
            self.assertIn(f"{number} compressed session{'s' if number > 1 else ''} cannot", check().message)

    def test_files_count_and_the_logs_do_not(self):
        self.assertEqual(inputs.default_input("codex"), "files")


class Imports(Case):
    """The desktop app copies sessions of other agents, which stintd reads where they came from."""

    def copy(self, number=51, **about):
        rollout = codex_import(self.source.directory, codex_thread(number), 0, **about)
        rollout.write()
        return rollout

    def index(self):
        return self.source.root / "external_agent_session_imports.json"

    def ids(self, transcript):
        return [event.id for event in transcript.events()]

    def test_only_what_codex_did_itself_counts(self):
        source, found = Codex(CODEX), {}
        for thread in (IMPORTED, UNLISTED, CONTINUED):
            path, = (path for path in source.find() if thread in path.name)
            found[thread] = source.read(path, content="full")
        self.assertEqual((found[IMPORTED].events(), found[UNLISTED].events()), ([], []))
        (turn,), (call,) = found[CONTINUED].turns, found[CONTINUED].model_calls
        self.assertEqual((turn.id, turn.session_id, turn.client, turn.prompt, turn.outcome), ("turn-m", CONTINUED, "app", "Go on", "completed"))
        self.assertEqual((turn.start_ns, turn.end_ns), (START + 700 * SECOND, START + 703 * SECOND))
        self.assertEqual((call.turn_id, call.tokens, call.output), ("turn-m", Tokens(1500, 500, 0, 0, 30, 5), "Went on."))
        self.assertEqual(call.cost_nano_usd, 1500 * 100 + 500 * 10 + 30 * 500)
        self.assertEqual(sorted(source.copies().values()), [(2, False), (2, False), (2, True)])

    def test_the_total_goes_on_from_that_of_the_copy(self):
        """When calls are not written down one by one, the total includes what the other agent used."""
        for listed in (False, True):
            copy = self.copy(51 + listed)
            guess = codex_usage(7000, 0, 0, 700)
            copy.rows[-2]["payload"]["info"] = {"total_token_usage": guess, "last_token_usage": guess}
            copy.total = [7000, 0, 0, 700, 0]
            codex_goes_on(copy, 10, records=False)
            codex_goes_on(copy, 20, "turn-2", codex_usage(30, 20, 0, 3), records=False)
            copy.write()
            if listed:
                codex_imports(self.source.root, copy.thread)
            calls = self.source.read(copy.path).model_calls
            self.assertEqual([(call.turn_id, call.tokens) for call in calls],
                             [("turn-own", Tokens(10, 0, 0, 0, 1, 0)), ("turn-2", Tokens(10, 20, 0, 0, 3, 0))])

    def test_a_turn_from_before_the_import_is_part_of_it(self):
        """Codex's source has seconds in its list, and real ones had milliseconds. All of that second belongs to it."""
        for unit in (1, 1000):
            copy = self.copy()
            codex_goes_on(copy, 10, "turn-1")
            codex_goes_on(copy, 20, "turn-2")
            copy.write()
            codex_imports(self.source.root, copy.thread, when=10, unit=unit)
            self.source = Codex(self.source.directory)
            self.assertEqual(self.ids(self.source.read(copy.path)), ["turn-2", f"{copy.thread}:resp_turn-2"])
        copy.rows = [{**row, "timestamp": row["timestamp"].replace(".000Z", ".900Z")} for row in copy.rows]
        copy.write()
        codex_imports(self.source.root, copy.thread, when=10, unit=1)
        self.assertEqual(self.ids(self.source.read(copy.path)), ["turn-2", f"{copy.thread}:resp_turn-2"])

    def test_the_list_can_be_late_damaged_or_gone(self):
        """The app writes it last, and not in one step."""
        listed, later = self.copy(51), self.copy(52)
        own = self.rollout()
        own.begin(1, "turn-1", "Go")
        own.end(2)
        for write in (lambda: None, lambda: codex_imports(self.source.root, listed.thread), lambda: self.index().write_text('{"records": [{"impor'),
                      lambda: self.index().write_text('{"records": 5}'), lambda: self.index().write_text("[]"),
                      lambda: self.index().write_text('{"records": [null, {"imported_thread_id": 5}, {"imported_thread_id": "x"}]}'),
                      self.index().unlink):
            write()
            self.assertEqual([turn.id for turn in self.of("turn", own)], ["turn-1"])
            self.assertEqual({path.name: about for path, about in self.source.copies().items()},
                             {listed.path.name: (2, False), later.path.name: (2, False)})

    def test_the_list_is_read_again_and_not_forgotten(self):
        """Something that only the list says: when a thread was copied last."""
        copy = self.copy()
        codex_goes_on(copy, 10)
        copy.write()
        mine = ["turn-own", f"{copy.thread}:resp_turn-own"]
        codex_imports(self.source.root, codex_thread(99))
        self.assertEqual(self.ids(self.source.read(copy.path)), mine)
        codex_imports(self.source.root, codex_thread(99), copy.thread, when=10)
        self.assertEqual(self.ids(self.source.read(copy.path)), [])
        for text in ("{", "{}"):
            self.index().write_text(text)
            self.assertEqual(self.ids(self.source.read(copy.path)), [])
        # Codex never copies into a thread again with an earlier time, so this is an old record, and the other says nothing.
        codex_imports(self.source.root, copy.thread, when=5)
        self.assertEqual(self.ids(self.source.read(copy.path)), [])
        for when in (None, 0, "soon"):
            self.index().write_text(json.dumps({"records": [{"imported_thread_id": copy.thread, "imported_at": when}]}))
            self.assertEqual(self.ids(self.source.read(copy.path)), [])
            # Without any time, the signs in the file are enough.
            self.assertEqual(self.ids(Codex(self.source.directory).read(copy.path)), mine)

    def test_codex_can_store_a_copy_in_its_newer_way(self):
        """Then only the list tells."""
        copy = self.copy(history_mode="paginated")
        codex_goes_on(copy, 10)
        copy.write()
        codex_imports(self.source.root, copy.thread)
        self.assertEqual(self.ids(self.source.read(copy.path)), ["turn-own", f"{copy.thread}:resp_turn-own"])
        self.assertEqual(self.source.copies(), {copy.path: (2, True)})

    def test_an_open_file(self):
        """It is read as it grows: the app adds to the copy and lists that later, and then the user goes on with it."""
        copy = self.copy()
        codex_imports(self.source.root, copy.thread)
        follower = self.source.follow(copy.path, "full")
        self.assertEqual(follower.update().events(), [])
        copy.rows += codex_import(self.temp, copy.thread, 20, turns=3).rows[1:]
        copy.write()
        self.assertEqual(follower.update().events(), [])
        codex_imports(self.source.root, copy.thread, when=21)
        codex_goes_on(copy, 30)
        # Nothing says yet whose turn it is.
        rows, copy.rows = copy.rows, copy.rows[:-10]
        copy.write()
        self.assertEqual(follower.update().events(), [])
        copy.rows = rows
        copy.write()
        self.assertEqual(self.ids(follower.update()), ["turn-own", f"{copy.thread}:resp_turn-own"])
        self.assertNotIn("SECRET", repr(follower.update()))
        self.assertEqual(repr(follower.update()), repr(self.source.read(copy.path, content="full")))

    def turn(self, rollout, when, turn, *rows, **about):
        """A turn of Codex as it is when nothing changed since the one before: without its settings."""
        rollout.begin(when, turn, **about)
        del rollout.rows[-1]
        for row in rows:
            row()
        rollout.end(when + 3)

    def test_each_turn_is_looked_at_by_itself(self):
        """Another copied one can follow. Codex does not repeat its settings, and that turn is not a copy for it."""
        copy = self.copy()
        codex_goes_on(copy, 10)
        copy.rows += codex_import(self.temp, copy.thread, 20, turns=3).rows[1:]
        self.turn(copy, 30, "turn-2", lambda: copy.used(32, "resp_2", codex_usage(20, 0, 0, 2)), trigger=None)
        self.turn(copy, 40, "turn-3")
        self.turn(copy, 50, "turn-4", lambda: copy.event(51, "entered_review_mode"), trigger=None)
        mine = {"turn-own", "turn-3", "turn-4", f"{copy.thread}:resp_turn-own", f"{copy.thread}:resp_2"}
        for listed in (False, True):
            if listed:
                codex_imports(self.source.root, copy.thread)
            events = self.read(copy)
            # Nobody asked for turn-2, as far as the file says.
            self.assertEqual({event.id for event in events}, mine)
            self.assertNotIn("SECRET", repr(events))
            self.assertEqual(self.source.copies(), {copy.path: (5, True)})

    def test_an_older_version_that_says_little_still_counts(self):
        """After its first turn, only the running total says that a model was used."""
        rollout = self.rollout(records=False, history_mode="legacy")
        rollout.begin(1, "turn-1", "Go")
        rollout.used(2, None, codex_usage(10, 0, 0, 1))
        rollout.end(3)
        self.turn(rollout, 10, "turn-2", lambda: rollout.event(10, "user_message", message="Again"),
                  lambda: rollout.used(11, None, codex_usage(20, 0, 0, 2)))
        calls = self.of("model_call", rollout)
        self.assertEqual([(call.turn_id, call.tokens.total) for call in calls], [("turn-1", 11), ("turn-2", 22)])
        self.assertEqual(self.source.copies(), {})

    def test_a_call_outside_of_a_turn(self):
        """Rows of the copy can come before it, with the time of the import."""
        copy = self.copy()
        guess = codex_usage(7000, 0, 0, 700)
        copy.event(0, "token_count", info={"total_token_usage": guess, "last_token_usage": guess})
        copy.says(0, "SECRET")
        copy.turn = copy.root = "summary"
        copy.used(10, "resp_s", codex_usage(10, 0, 0, 1))
        for listed in (False, True):
            if listed:
                codex_imports(self.source.root, copy.thread)
            event, = self.read(copy)
            self.assertEqual((event.id, event.tokens.total, event.output), (f"{copy.thread}:resp_s", 11, None))

    def test_a_copied_turn_that_never_ended(self):
        copy = self.copy()
        del copy.rows[-1]
        codex_goes_on(copy, 10)
        events = self.read(copy)
        self.assertEqual([event.id for event in events], ["turn-own", f"{copy.thread}:resp_turn-own"])
        self.assertNotIn("SECRET", repr(events))
        self.assertEqual(self.source.copies(), {copy.path: (2, True)})

    def test_only_a_request_counts_as_a_copied_turn(self):
        """Older versions begin a turn to summarise, without saying more about it."""
        copy = self.copy()
        self.turn(copy, 10, "turn-summary", trigger=None)
        self.assertEqual(self.read(copy), [])
        self.assertEqual(self.source.copies(), {copy.path: (2, False)})

    def test_a_row_without_a_time(self):
        copy = self.copy()
        codex_goes_on(copy, 10)
        began = next(row for row in copy.rows if row["payload"].get("turn_id") == "turn-own")
        began["timestamp"] = "?"
        mine = ["turn-own", f"{copy.thread}:resp_turn-own"]
        self.assertEqual([event.id for event in self.read(copy)], mine)
        # The next row has one.
        codex_imports(self.source.root, copy.thread)
        self.assertEqual([event.id for event in self.read(copy)], mine)

    def test_settings_from_before_the_first_turn_count(self):
        """Fast is twice the price."""
        costs = []
        for tier in (None, "priority"):
            copy = self.copy()
            copy.settings(5, tier)
            copy.begin(10, "turn-own", "Go on")
            copy.used(11, "resp_own", codex_usage(10, 0, 0, 1))
            copy.end(12)
            costs += [call.cost_nano_usd for call in self.of("model_call", copy)]
        self.assertEqual(costs, [30_000, 60_000])

    def test_a_summary_before_the_first_turn(self):
        """It has tokens, but no settings of its own."""
        copy = self.copy()
        copy.begin(10, "turn-compact", trigger=None)
        del copy.rows[-1]
        copy.used(11, "resp_s", codex_usage(10, 0, 0, 1))
        copy.end(12)
        event, = self.read(copy)
        self.assertEqual((event.type, event.turn_id, event.tokens.total), ("model_call", None, 11))

    def test_a_fork_of_a_copy(self):
        fork = self.copy(53, forked_from_id=codex_thread(51))
        codex_goes_on(fork, 10)
        codex_imports(self.source.root, codex_thread(51))
        self.assertEqual([event.id for event in self.read(fork)], ["turn-own", f"{fork.thread}:resp_turn-own"])

    def test_the_service_saves_each_event_once(self):
        store = Store(self.temp / "state.db", "host", START - SECOND)
        self.addCleanup(store.close)
        copy = self.copy()
        collect = lambda seconds: Collector(store, [self.source], origins=lambda _: {}).collect(LATER + seconds * SECOND)
        self.assertEqual(collect(0), (0, []))
        codex_goes_on(copy, 10)
        copy.write()
        self.assertEqual(collect(1), (2, []))
        codex_imports(self.source.root, copy.thread)
        self.assertEqual(collect(2), (0, []))
        codex_goes_on(copy, 20, "turn-2")
        copy.write()
        self.assertEqual(collect(3), (2, []))
        self.assertEqual(sum(c.value for c in store.counters() if c.name == "stintd.tokens" and c.labels["type"] != "reasoning"), 22)

    def test_doctor_only_gives_numbers(self):
        check = lambda: doctor.check_agent(self.source, LATER)
        copies = [self.copy(number) for number in range(51, 57)]
        self.assertEqual((check().status, check().message), ("off", "no sessions yet, not counting 12 turns copied from other agents in 6 sessions"))
        own = self.rollout()
        own.begin(1, "turn-1", "Go")
        own.end(2)
        own.write()
        # The newest files are all copies, and say nothing about the format.
        os.utime(own.path, (1, 1))
        codex_imports(self.source.root, *(copy.thread for copy in copies))
        self.assertEqual(check().status, "ok")
        codex_goes_on(copies[0], 10)
        copies[0].write()
        self.assertEqual(check().status, "ok")
        self.assertTrue(check().message.endswith(", not counting 12 turns copied from other agents in 6 sessions"), check().message)
        self.assertNotIn("SECRET", repr(check()))
        # One that cannot be read says nothing about the others.
        real, broken = codex.first_row, copies[3].path
        with mock.patch.object(codex, "first_row", lambda path: real(path) if path != broken else open(self.temp)):
            self.assertEqual((check().status, len(self.source.copies())), ("ok", 5))
        for copy in copies:
            copy.path.unlink()
        self.copy(turns=1)
        self.assertTrue(check().message.endswith(", not counting 1 turn copied from other agents in 1 session"), check().message)


class Prices(unittest.TestCase):
    def setUp(self):
        use_prices(None)

    def test_a_fast_call_with_a_long_prompt(self):
        """OpenAI publishes a price for it only for newer models."""
        short, long = Tokens(input=272_000, output=10), Tokens(input=272_001, output=10)
        for model, fast, both in (("gpt-6.2-sol", 2, 2), ("gpt-5.5", 2.5, None), ("gpt-5.4", 2, None), ("gpt-5.5-pro", None, None)):
            with self.subTest(model=model):
                self.assertEqual(cost_nano_usd(model, short, fast=True), fast and cost_nano_usd(model, short) * fast)
                self.assertEqual(cost_nano_usd(model, long, fast=True), both and cost_nano_usd(model, long) * both)
                self.assertGreater(cost_nano_usd(model, long), cost_nano_usd(model, short) * 1.5)

    def test_names(self):
        tokens = Tokens(input=10)
        for name in ("openai/gpt-5.5", "openrouter/openai/gpt-5.5"):
            self.assertEqual(cost_nano_usd(name, tokens), 50_000)
        for name in ("openai/o9", "azure/gpt-5.5", "codex-auto-review"):
            self.assertIsNone(cost_nano_usd(name, tokens))


class State(Live):
    def setUp(self):
        super().setUp()
        self.home = self.temp / ".codex"
        self.proc.joinpath("stat").write_text(f"btime {EPOCH_SECONDS - 1000}\n")
        self.rollout = self.thread(1)

    def thread(self, number, **about):
        return Rollout(self.home, codex_thread(number), 0, **about)

    def lock(self, rollout):
        return self.home / "thread-writer-locks" / f"{rollout.thread}.lock"

    def open(self, rollout, pid=100, started=0, arguments=("codex",)):
        """A program has this thread open. It started this many seconds after the made-up day began."""
        self.hold(self.lock(rollout), pid, comm="codex")
        ticks = (started + 1000) * os.sysconf("SC_CLK_TCK")
        (self.proc / str(pid) / "stat").write_text(f"{pid} (codex) S {' '.join(['1'] * 18)} {ticks} 0\n")
        (self.proc / str(pid) / "cmdline").write_bytes(b"\0".join(map(str.encode, arguments)) + b"\0")

    def look(self, *rollouts):
        for rollout in rollouts or (self.rollout,):
            rollout.write()
        return [(s.session_id[-1], s.state, s.since_ms and (s.since_ms - START // 1_000_000) // 1000, s.pid)
                for s in live.codex(self.home, self.proc)]

    def test_a_turn(self):
        self.assertEqual(self.look(), [])
        self.open(self.rollout)
        self.assertEqual(self.look(), [("1", "idle", None, 100)])
        self.rollout.begin(5, "turn-1", 'The word "task_complete" and \\"task_complete\\"')
        self.rollout.calls(6, "call_1", arguments='{"type":"task_complete"}')
        self.assertEqual(self.look(), [("1", "working", 5, 100)])
        self.rollout.end(9)
        self.rollout.settings(9)
        self.assertEqual(self.look(), [("1", "idle", 9, 100)])
        self.rollout.begin(10, "turn-2")
        self.rollout.abort(11)
        self.assertEqual(self.look(), [("1", "idle", 11, 100)])
        self.rollout.begin(12, "turn-3")
        self.rollout.end(13, error={"message": "SECRET"})
        self.assertEqual(self.look(), [("1", "error", 13, 100)])
        session, = live.codex(self.home, self.proc)
        self.assertEqual(session, Session("codex", self.rollout.thread, "error", "native", None, session.since_ms, 100, "/work/demo", client="cli"))
        self.release(self.lock(self.rollout))
        self.assertEqual(self.look(), [])

    def test_an_imported_session_only_shows_when_it_goes_on(self):
        copy = codex_import(self.home, codex_thread(2), 0)
        self.open(copy)
        self.assertEqual(self.look(copy), [])
        codex_imports(self.home, copy.thread)
        self.assertEqual(self.look(copy), [])
        copy.begin(5, "turn-own", "Go on")
        self.assertEqual(self.look(copy), [("2", "working", 5, 100)])

    def test_a_crash(self):
        """The thread is opened again, and its last turn never ended."""
        self.rollout.begin(5, "turn-1")
        self.open(self.rollout, started=60)
        self.assertEqual(self.look(), [("1", "idle", None, 100)])
        self.rollout.begin(60, "turn-2")
        self.assertEqual(self.look(), [("1", "working", 60, 100)])

    def test_subagents(self):
        helper = self.thread(2, session_id=codex_thread(1), parent_thread_id=codex_thread(1), source={"subagent": "review"})
        self.open(self.rollout)
        self.open(helper)
        self.assertEqual(self.look(self.rollout, helper), [("1", "idle", None, 100)])
        helper.begin(7, "turn-2", trigger=None)
        self.assertEqual(self.look(self.rollout, helper), [("1", "working", 7, 100)])
        self.rollout.begin(5, "turn-1")
        self.assertEqual(self.look(self.rollout, helper), [("1", "working", 5, 100)])
        helper.path.unlink()
        # Its file is not there yet.
        self.assertEqual(self.look(), [("1", "working", 5, 100)])

    def test_a_thread_without_a_file_yet(self):
        self.open(self.rollout)
        self.hold(self.home / "thread-writer-locks" / ".coordination.lock", 100, comm="codex")
        self.assertEqual([(s.session_id, s.state, s.client) for s in live.codex(self.home, self.proc)], [(self.rollout.thread, "idle", None)])

    def test_a_server_says_nothing_about_who_started_a_session(self):
        other = self.thread(3, originator="T3 Code")
        self.open(self.rollout)
        self.open(other)
        self.assertEqual(self.look(self.rollout, other), [("1", "idle", None, None), ("3", "idle", None, None)])
        self.release(self.lock(self.rollout))
        self.assertEqual(self.look(other), [("3", "idle", None, 100)])
        self.open(other, arguments=("/opt/codex", "app-server", "--listen", "stdio://"))
        self.assertEqual(self.look(other), [("3", "idle", None, None)])

    def test_an_editor_or_terminal_owns_its_process(self):
        self.open(self.rollout)
        self.rollout.begin(1, "turn-1", "Go")
        self.rollout.end(2)
        self.rollout.write()
        session, = live.codex(self.home, self.proc)
        self.assertTrue(orchestrator.own_process(session))
        self.assertFalse(orchestrator.own_process(replace(session, pid=None)))

    def test_a_file_that_cannot_be_read(self):
        self.open(self.rollout)
        self.rollout.write()
        with mock.patch.object(codex, "first_row", side_effect=PermissionError):
            self.assertEqual([s.state for s in live.codex(self.home, self.proc)], ["unknown"])

    def test_the_newest_file_of_a_thread(self):
        self.open(self.rollout)
        self.rollout.begin(5, "turn-1")
        self.rollout.write()
        later = self.thread(1, name=f"rollout-2026-01-03T03-00-00-{self.rollout.thread}_{CODE}.jsonl")
        later.write()
        os.utime(self.rollout.path, (1, 1))
        self.assertEqual([s.state for s in live.codex(self.home, self.proc)], ["idle"])

    def test_the_folders_to_watch(self):
        source, locks = Codex(self.home), self.home / "thread-writer-locks"
        self.assertEqual(source.live_folders(), [locks])
        self.open(self.rollout)
        self.rollout.write()
        self.assertEqual(source.live_folders(), [locks, self.rollout.path.parent])

    def test_a_file_is_read_from_its_end(self):
        """However its lines lie in the blocks that are read, and when its last line is only half there."""
        rollout = self.rollout
        self.open(rollout)
        rollout.begin(5, "turn-1")
        rollout.rows[-1]["payload"]["cwd"] = "/work/moved"
        for number in range(12):
            rollout.gives(6, "call", "x" * 97 * number)
        half = '{"type":"event_msg","payload":{"type":"task_complete"'
        for block in (1, 7, 100, 1024, 1 << 20):
            for tail in ("", half):
                rollout.write(tail=tail)
                with self.subTest(block=block, tail=tail), mock.patch.object(codex, "BLOCK", block):
                    session, = live.codex(self.home, self.proc)
                    self.assertEqual((session.state, session.cwd), ("working", "/work/moved"))
        for text, sessions in (("", 1), (half, 1), ("\n\n", 1)):
            rollout.path.write_text(text)
            self.assertEqual([s.state for s in live.codex(self.home, self.proc)], ["idle"] * sessions)

    def test_a_very_long_file_is_not_read_to_its_start(self):
        rollout = self.rollout
        self.open(rollout)
        rollout.begin(5, "turn-1")
        rollout.gives(6, "call", "x" * 9000)
        with mock.patch.object(codex, "FAR_ENOUGH", 5000):
            self.assertEqual([s[1] for s in self.look()], ["idle"])
        self.assertEqual([s[1] for s in self.look()], ["working"])

    def test_the_folder_of_a_turn_that_ended(self):
        """A later turn does not repeat it."""
        source = Codex(self.home)
        self.open(self.rollout)
        self.rollout.begin(5, "turn-1", "Go")
        self.rollout.rows[2]["payload"]["cwd"] = "/work/moved"
        self.rollout.end(6)
        for now in (1, 2):
            self.look()
            session, = source.live(self.proc)
            self.assertEqual((session.state, session.cwd), ("idle", "/work/moved"))
            self.rollout.begin(7, "turn-2")
            del self.rollout.rows[-1]
            self.rollout.end(8)

    def test_only_what_is_new_is_read(self):
        """The view looks several times each second, at sessions that can be large."""
        source, sessions, spent = Codex(self.home), self.home / "sessions", {"bytes": 0, "folders": 0}
        # Where the newest turn begins is far from the end, or there is none of Codex at all.
        self.rollout.begin(5, "turn-1", "Go")
        for number in range(300):
            self.rollout.gives(6, f"call_{number}", "x" * 1000)
        copy = codex_import(self.home, codex_thread(2), 0, turns=300)
        for rollout in (self.rollout, copy):
            self.open(rollout)
            rollout.write()
        for folder in sessions.glob("**/"):
            os.utime(folder, (1, 1))

        class Counted(io.BufferedReader):
            def read(self, size=-1):
                data = super().read(size)
                spent["bytes"] += len(data)
                return data

            def readline(self, size=-1):
                data = super().readline(size)
                spent["bytes"] += len(data)
                return data

        real = os.scandir

        def scandir(path="."):
            # Only some versions of Python also come here to look for the locks.
            spent["folders"] += Path(path).is_relative_to(sessions)
            return real(path)

        def look():
            spent.update(bytes=0, folders=0)
            with mock.patch.object(codex, "open", lambda path, mode: Counted(io.FileIO(path)), create=True), \
                    mock.patch.object(os, "scandir", scandir):
                return [s.state for s in source.live(self.proc)]

        size = self.rollout.path.stat().st_size
        self.assertEqual(look(), ["working"])
        self.assertGreater(spent["bytes"], 0.9 * (size + copy.path.stat().st_size))
        self.assertGreater(spent["folders"], 0)
        self.assertEqual((look(), spent), (["working"], {"bytes": 0, "folders": 0}))
        self.rollout.end(7)
        self.rollout.write()
        added = self.rollout.path.stat().st_size - size
        self.assertEqual(look(), ["idle"])
        # Once to find where the last line ends, and once for the lines.
        self.assertTrue(added <= spent["bytes"] <= 2 * added < size // 100, (spent, added, size))
        self.assertEqual(spent["folders"], 0)

    def test_a_file_that_changes_in_another_way_than_growing(self):
        source, path = Codex(self.home), self.rollout.path
        self.open(self.rollout)
        look = lambda: [(s.state, s.client) for s in source.live(self.proc)]
        path.parent.mkdir(parents=True, exist_ok=True)
        # Codex has made it, and not written anything yet.
        path.touch()
        self.assertEqual(look(), [("idle", None)])
        self.rollout.begin(5, "turn-1", "Go")
        self.rollout.write()
        self.assertEqual(look(), [("working", "cli")])
        # It gets shorter in place.
        rows = list(self.rollout.rows)
        del self.rollout.rows[1:]
        self.rollout.write()
        self.assertEqual(look(), [("idle", "cli")])
        # Another one that is longer takes its place.
        self.rollout.rows = rows
        self.rollout.end(6)
        self.rollout.begin(7, "turn-2", "Go " * 99)
        self.rollout.write()
        self.assertEqual(look(), [("working", "cli")])
        self.rollout.rows = [rows[0]]
        self.rollout.gives(6, "call", "x" * 9000)
        self.rollout.path = self.temp / "other"
        self.rollout.write()
        self.rollout.path.replace(path)
        self.assertEqual(look(), [("idle", "cli")])

    def test_two_files_in_one_tick_of_the_clock(self):
        """A folder that changed just now can change again without another time."""
        source, other = Codex(self.home), self.thread(2)
        for rollout in (self.rollout, other):
            self.open(rollout)
        self.rollout.write()
        folder = self.rollout.path.parent
        changed = folder.stat().st_mtime_ns
        self.assertEqual(len(source.live(self.proc)), 1)
        other.write()
        os.utime(folder, ns=(changed, changed))
        self.assertEqual(len(source.live(self.proc)), 2)

    def test_what_is_left_out_hides_no_other_session(self):
        """Whichever comes first: a thread with copied turns only, one without a file, and one of Codex."""
        for copied, missing, mine in ((1, 2, 3), (2, 1, 3), (3, 2, 1)):
            with self.subTest(copied=copied, missing=missing, mine=mine):
                copy, mine = codex_import(self.home, codex_thread(copied), 0), self.thread(mine)
                rollouts = copy, mine, self.thread(missing)
                for rollout in rollouts:
                    self.open(rollout)
                copy.write()
                mine.write()
                self.assertEqual([s.session_id for s in live.codex(self.home, self.proc)], [mine.thread])
                for rollout in rollouts:
                    self.release(self.lock(rollout))
                copy.path.unlink()
                mine.path.unlink()

    def test_an_imported_session_that_is_stored_in_the_newer_way(self):
        copy = codex_import(self.home, codex_thread(2), 0, history_mode="paginated")
        self.open(copy)
        self.assertEqual(len(self.look(copy)), 1)
        codex_imports(self.home, copy.thread)
        self.assertEqual(self.look(copy), [])
        # Its first turn is a long time ago.
        codex_goes_on(copy, 5)
        for number in range(40):
            copy.begin(6 + number, f"turn-{number}")
            del copy.rows[-1]
            copy.end(6 + number)
        with mock.patch.object(codex, "FAR_ENOUGH", 100):
            self.assertEqual(self.look(copy), [("2", "idle", 45, 100)])

    def test_a_program_that_has_just_ended(self):
        """Nothing says any more whether the turn is from before it started."""
        self.open(self.rollout)
        self.rollout.begin(5, "turn-1")
        (self.proc / "100" / "stat").unlink()
        self.assertEqual(self.look(), [("1", "unknown", None, 100)])

    def test_a_command_line_without_its_last_separator(self):
        self.open(self.rollout)
        for line in (b"codex\0app-server", b"codex\0app-server\0", b"codex\0app-server\0\0\0"):
            (self.proc / "100" / "cmdline").write_bytes(line)
            self.assertEqual([s[3] for s in self.look()], [None])
        (self.proc / "100" / "cmdline").write_bytes(b"")
        self.assertEqual([s[3] for s in self.look()], [100])


if __name__ == "__main__":
    unittest.main()
