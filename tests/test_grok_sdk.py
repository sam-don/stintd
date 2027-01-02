"""Local agents of Grok Build's SDK, with the made-up sessions of make_fixtures.py."""

import contextlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from make_fixtures import (
    GROK_SDK, NOTES, SIZES, THIRD, SdkAgent, sdk_events, sdk_ms, sdk_time, sdk_usage, make_sdk, proto)
from stintd import cli, live, t3code
from stintd.events import Tokens
from stintd.grok import Grok
from stintd.grok_app import GrokApp
from stintd.grok_sdk import GrokSdk
from stintd.guard import Guarded
from stintd.orchestrator import Look
from stintd.otlp import span
from stintd.pricing import use as use_prices
from stintd.sources import default_directory, inner_folder_hint, open_sources, source_for
from stintd.store import SECOND, Store
from stintd.sync import Collector
from stintd.transcript import parse_time, read_only
from stintd.watcher import Watcher
from test_live import Live

DAY = parse_time(sdk_time(0))


class Case(unittest.TestCase):
    def setUp(self):
        use_prices(None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.temp = Path(folder.name)
        self.source = GrokSdk(self.temp / ".cursor")

    def agent(self, agent_id=SIZES, **about):
        return SdkAgent(self.source.directory, agent_id, **about)

    def read(self, content="full"):
        found = [self.source.read(path, content=content) for path in self.source.find()]
        return [e for transcript in found for e in transcript.events()]

    def edit(self, agent, sql, *values):
        with closing(sqlite3.connect(agent.index)) as db, db:
            db.execute(sql, values)


class Fixtures(Case):
    """The facts a reader would check by hand, apart from expected.jsonl."""

    def setUp(self):
        super().setUp()
        make_sdk(self.source.directory)
        self.events = self.read()
        self.turns = {e.id: e for e in self.events if e.type == "turn"}
        self.calls = {e.id: e for e in self.events if e.type == "model_call"}
        self.tools = {e.id: e for e in self.events if e.type == "tool_call"}

    def test_matches_the_expected_events(self):
        self.assertEqual(sdk_events(self.source.directory).encode(), (GROK_SDK / "expected.jsonl").read_bytes())

    def test_the_events_command_finds_the_source_from_the_name(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["events", "--content", *map(str, self.source.find())]), 0)
        self.assertEqual(out.getvalue(), (GROK_SDK / "expected.jsonl").read_text(encoding="utf-8"))

    def test_sessions_and_outcomes(self):
        self.assertEqual({e.agent for e in self.events}, {"grok"})
        self.assertEqual({e.session_id for e in self.events}, {SIZES, NOTES, THIRD})
        self.assertEqual({i: (t.outcome, t.origin) for i, t in self.turns.items()}, {
            "run-1-q1": ("completed", "human"), "run-1-q2": ("completed", "human"), "run-1-q3": ("interrupted", "human"),
            "run-1-q4": ("error", "unknown"), "run-1-q5": (None, "unknown"), "run-2-n1": ("completed", "unknown"),
            "run-3-t1": ("completed", "agent"), "run-3-t2": ("interrupted", "system")})
        self.assertEqual({t.client for t in self.turns.values()}, {"sdk"})
        self.assertEqual({t.project for t in self.turns.values()}, {"/work/demo", "/work/api"})

    def test_tokens_and_cost(self):
        self.assertEqual(self.calls["run-1-q1"].tokens,
                         Tokens(input=100, cache_read=1000, cache_write_5m=50, output=30, reasoning=10))
        self.assertEqual({i: (c.model, c.calls) for i, c in self.calls.items()}, {
            "run-1-q1": ("grok-4.7", 2), "run-1-q2": ("claude-opus-5-6", 2), "run-1-q3": ("grok-4.7", 1),
            "run-2-n1": ("made-up-model", 1), "run-3-t1": ("grok-4.7", 2), "run-3-t2": (None, 1)})
        # Grok has no price for writing to a cache. An average prompt over 200,000 tokens costs more.
        self.assertIsNone(self.calls["run-1-q1"].cost_nano_usd)
        self.assertEqual(self.calls["run-3-t1"].cost_nano_usd, 1000 * 4000 + 500_000 * 1000 + 100 * 12_000)
        # Not recorded, which is not zero.
        self.assertIsNone(self.calls["run-1-q2"].tokens.reasoning)
        self.assertEqual(self.calls["run-3-t1"].tokens.reasoning, 0)
        for run in ("run-1-q3", "run-3-t2"):
            self.assertEqual((self.calls[run].tokens, self.calls[run].cost_nano_usd), (None, None))
        self.assertIsNone(self.calls["run-2-n1"].cost_nano_usd)

    def test_fast_costs_what_the_price_list_says(self):
        agent = self.agent("agent-f", folder="/work/fast")
        for number, (model, fast) in enumerate((("claude-opus-5-6", "false"), ("claude-opus-5-6", "true"), ("grok-4.7", "true"))):
            agent.run(f"f{number}", "FINISHED", 0, 1, sdk_usage(1_000_000), model=model, fast=fast, checkpoint=False)
        slow, quick, unknown = (e.cost_nano_usd for e in self.read() if e.type == "model_call" and e.session_id == "agent-f")
        self.assertGreater(quick, slow)
        self.assertIsNone(unknown)

    def test_tools(self):
        self.assertEqual({i: (t.name, t.error, t.output) for i, t in self.tools.items()}, {
            "run-1-q1/call-1\nfc-1": ("Read", True, "no such file"), "run-1-q1/call-2": ("Shell", False, "12 b.txt"),
            # The same id as in the run before.
            "run-1-q2/call-1\nfc-1": ("Grep", False, "b.txt"),
            "run-1-q3/call-3": ("unknown", False, None), "run-3-t1/#0": ("unknown", False, None)})
        self.assertEqual({t.turn_id for t in self.tools.values()}, {"run-1-q1", "run-1-q2", "run-1-q3", "run-3-t1"})
        self.assertEqual((self.tools["run-1-q1/call-2"].start_ns - DAY, self.tools["run-1-q1/call-2"].end_ns - DAY),
                         (2 * SECOND, 5 * SECOND))

    def test_a_run_whose_process_was_killed_ends_with_its_last_step(self):
        # The SDK wrote the end 49 minutes later.
        self.assertEqual(self.turns["run-1-q3"].end_ns - DAY, 45 * SECOND)
        self.assertEqual(self.tools["run-1-q3/call-3"].end_ns - DAY, 45 * SECOND)

    def test_the_name_from_t3_code_is_not_a_title(self):
        self.assertEqual({t.title for t in self.turns.values()}, {"Sizes", None})
        self.assertNotIn("0000000000ff", repr(self.events))

    def test_content_modes(self):
        everything = repr(self.events)
        for text in ("Größe prüfen ✓", "I will look.", "Sizes", "no such file", "b.txt"):
            self.assertIn(text, everything)
        some = repr(self.read("no_tool_content"))
        self.assertIn("Größe prüfen ✓", some)
        for text in ("no such file", "b.txt"):
            self.assertNotIn(text, some)
        nothing = self.read("metadata_only")
        self.assertEqual({getattr(e, name, None) for e in nothing for name in ("title", "prompt", "output", "input")}, {None})
        # The error text and the thoughts are not read in any mode.
        self.assertNotIn("made-up secret error", everything)
        self.assertNotIn("'hm'", everything)


class Usage(Case):
    def test_it_says_what_is_missing(self):
        agent = SdkAgent(self.temp / ".cursor", SIZES)
        agent.ask("q1", 0, "Hello")
        agent.reply(1, 2, "Wor")
        agent.run("q1", "CANCELLED", 0, 3)
        nowhere = dict.fromkeys(("CLAUDE_CONFIG_DIR", "GROK_HOME", "CODEX_HOME", "COPILOT_HOME", "GEMINI_CLI_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME"), "/nonexistent")
        with mock.patch.dict(os.environ, nowhere | {"HOME": str(self.temp)}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["usage"]), 0)
        self.assertIn("1 turns that were cut off in Grok Build's SDK are not included", err.getvalue())


class Reading(Case):
    def collector(self):
        store = Store(self.temp / "state.db", "host", DAY - SECOND)
        self.addCleanup(store.close)
        return store, Collector(store, [self.source], origins=lambda _: {})

    def saved(self, store):
        return store.db.execute("SELECT id, input, output, calls FROM model_calls ORDER BY id").fetchall()

    def test_a_run_is_saved_once_when_it_has_ended(self):
        store, collector = self.collector()
        agent = self.agent()
        agent.ask("q1", 0, "Hello")
        agent.reply(1, 2, "Working.", [("call-1", "Shell", 2, None, "", False)])
        agent.run("q1", "RUNNING", 0)
        # A tool can take longer than stintd waits for a call to end.
        self.assertEqual(collector.collect(DAY + 7200 * SECOND), (0, []))
        agent.reply(3000, 3001, "Done.")
        agent.run("q1", "FINISHED", 0, 3002, sdk_usage(5, 0, 0, 2))
        self.assertEqual(collector.collect(DAY + 7300 * SECOND), (3, []))
        self.assertEqual(self.saved(store), [("run-1-q1", 5, 2, 2)])
        agent.ask("q2", 3100, "Again")
        agent.reply(3101, 3102, "Yes.")
        agent.run("q2", "FINISHED", 3100, 3103, sdk_usage(7, 0, 0, 1))
        self.assertEqual(collector.collect(DAY + 7400 * SECOND), (2, []))
        self.assertEqual(collector.collect(DAY + 7500 * SECOND), (0, []))
        self.assertEqual(len(self.saved(store)), 2)

    def test_a_write_that_changes_neither_the_size_nor_the_time(self):
        """The time of a file moves in steps, and SQLite writes a page again in its place."""
        _, collector = self.collector()
        agent = self.agent()
        agent.run("q1", "RUNNING", 0, checkpoint=False)
        before = self.source.stat(agent.index)

        def look(at, later_ns):
            with mock.patch("stintd.sync.time.time_ns", return_value=before[1] + later_ns), \
                    mock.patch.object(GrokSdk, "follow", autospec=True, side_effect=GrokSdk.follow) as opened:
                collector.followers.clear()
                return collector.collect(DAY + at * SECOND), opened.call_count

        self.assertEqual(look(3600, 1), ((0, []), 1))
        agent.run("q1", "FINISHED", 0, 3, sdk_usage(5), checkpoint=False)
        os.utime(agent.index, ns=(before[1], before[1]))
        self.assertEqual(self.source.stat(agent.index), before)
        self.assertEqual(look(3700, 2), ((2, []), 1))
        # After a while nothing can be missed any more, so it is read once more and then left alone.
        self.assertEqual(look(3800, 3 * SECOND), ((0, []), 1))
        self.assertEqual(look(3900, 4 * SECOND), ((0, []), 0))

    def test_tokens_that_come_after_the_end(self):
        store, collector = self.collector()
        agent = self.agent()
        agent.ask("q1", 0, "Hello")
        agent.reply(1, 2, "Wor")
        agent.run("q1", "CANCELLED", 0, 3)
        self.assertEqual(collector.collect(DAY + 4 * SECOND), (0, []))
        agent.run("q1", "CANCELLED", 0, 3, sdk_usage(5, 0, 0, 2))
        self.assertEqual(collector.collect(DAY + 60 * SECOND), (2, []))
        self.assertEqual(self.saved(store), [("run-1-q1", 5, 2, 1)])

    def test_saved_runs_are_not_read_again(self):
        agent = self.agent()
        agent.ask("q1", 0, "Hello")
        agent.reply(1, 2, "Hi.")
        agent.run("q1", "FINISHED", 0, 3, sdk_usage(5, 0, 0, 2))
        follower = self.source.follow(agent.index)
        events = follower.update().events()
        follower.forget(events[:1])
        self.assertEqual(follower.update().events(), events)
        follower.forget(events)
        self.assertEqual(follower.update().events(), [])
        agent.run("q2", "ERROR", 10, 11, checkpoint=False)
        self.assertEqual([e.id for e in follower.update().events()], ["run-1-q2"])

    def test_zero_tokens_after_an_answer_are_unknown(self):
        agent = self.agent()
        agent.ask("q1", 0, "Hello")
        agent.reply(1, 2, "Hi.")
        agent.run("q1", "FINISHED", 0, 3, sdk_usage())
        # Without an answer, no model was used.
        agent.run("q2", "ERROR", 10, 11, sdk_usage(), checkpoint=False)
        self.assertEqual([(e.id, e.tokens) for e in self.read() if e.type == "model_call"], [("run-1-q1", None)])

    def test_usage_in_another_form_is_unknown(self):
        agent = self.agent()
        agent.ask("q1", 0, "Hello")
        agent.reply(1, 2, "Hi.")
        for usage in ("[]", "{", '{"inputTokens": "5", "outputTokens": 2}', '{"inputTokens": 5}'):
            agent.run("q1", "FINISHED", 0, 3, usage_json=usage)
            self.assertEqual([e.tokens for e in self.read() if e.type == "model_call"], [None])

    def test_a_status_it_does_not_know(self):
        self.agent().run("q1", "LEVITATING", 0, 3)
        self.assertEqual([(e.type, e.outcome) for e in self.read()], [("turn", None)])

    def test_a_run_without_a_request_id(self):
        agent = self.agent()
        agent.ask("q1", 0, "Hello")
        agent.reply(1, 2, "Hi.")
        agent.run("q1", "FINISHED", 0, 3, sdk_usage(5, 0, 0, 2), request_id=None)
        turn, call = self.read()
        self.assertEqual((turn.origin, turn.prompt, call.tokens.input, call.output), ("unknown", None, 5, None))

    def test_a_step_that_is_missing(self):
        agent = self.agent()
        agent.ask("q1", 0, "Hello")
        agent.turns[-1][2].append(b"\0" * 32)
        agent.reply(1, 2, "Hi.")
        agent.run("q1", "FINISHED", 0, 3, sdk_usage(5, 0, 0, 2))
        self.assertEqual([e.output for e in self.read() if e.type == "model_call"], ["Hi."])

    def test_the_log_is_part_of_the_size_and_time(self):
        """Otherwise a run that is only in the log is not noticed."""
        index = self.agent().index
        log = index.with_name("index.db-wal")
        self.assertEqual(self.source.stat(index), (index.stat().st_size, index.stat().st_mtime_ns))
        log.write_bytes(b"x" * 100)
        os.utime(log, ns=(1, 2 * 10**18))
        self.assertEqual(self.source.stat(index), (index.stat().st_size + 100, max(2 * 10**18, index.stat().st_mtime_ns)))

    def test_damaged_data_is_reported_and_read_later(self):
        store, collector = self.collector()
        agent = self.agent()
        agent.ask("q1", 0, "Hello")
        agent.reply(1, 2, "Hi.")
        agent.run("q1", "FINISHED", 0, 3, sdk_usage(5, 0, 0, 2))
        kept = agent.store.read_bytes()
        agent.store.write_bytes(b"x" * 5000)
        new, problems = collector.collect(DAY + 60 * SECOND)
        self.assertEqual((new, len(problems)), (0, 1))
        self.assertIn("cannot read", problems[0])
        agent.store.write_bytes(kept)
        self.assertEqual(collector.collect(DAY + 600 * SECOND), (2, []))

    def test_damaged_messages_are_named(self):
        """Also when SQLite can read them, and only what is in them is damaged."""
        agent = self.agent()
        agent.ask("q1", 0, "Hello")
        agent.turns[-1][1] = agent.blob(b"\x0a\x7fsecret")
        agent.run("q1", "FINISHED", 0, 3, sdk_usage(5, 0, 0, 2))
        with self.assertRaises(ValueError) as caught:
            self.read()
        self.assertEqual(str(caught.exception), f"cannot read {agent.store}: damaged protobuf data")

    def test_messages_are_only_opened_for_a_run_that_ended(self):
        agent = self.agent()
        agent.run("q1", "RUNNING", 0, checkpoint=False)
        with mock.patch("stintd.grok_sdk.read_only", wraps=read_only) as opened:
            self.assertEqual(len(self.read()), 1)
            self.assertEqual([call.args[0] for call in opened.call_args_list], [agent.index])
            agent.run("q1", "ERROR", 0, 1, checkpoint=False)
            opened.reset_mock()
            follower = self.source.follow(agent.index)
            follower.forget(follower.update().events())
            agent.run("q2", "RUNNING", 2, checkpoint=False)
            follower.update()
            self.assertEqual([call.args[0] for call in opened.call_args_list], [agent.index, agent.store, agent.index])

    def test_a_tool_that_only_has_an_end(self):
        """It can be before the run started. A source may not say that a tool ends before it starts."""
        agent = self.agent()
        agent.ask("q1", 10, "Hello")
        agent.turns[-1][2].append(agent.blob(proto(f2=proto(f57=b"call-1", f60=sdk_ms(5)))))
        agent.run("q1", "FINISHED", 10, 12, sdk_usage(5, 0, 0, 2))
        found = Guarded(GrokSdk, self.source.directory).read(agent.index)
        self.assertEqual([(t.start_ns - DAY, t.end_ns - DAY) for t in found.tool_calls], [(10 * SECOND, 10 * SECOND)])

    def test_a_tool_id_that_is_used_again_in_a_run(self):
        agent = self.agent()
        agent.ask("q1", 0, "Hello")
        agent.reply(1, 2, None, [("c", "Read", 2, 3, "one", True), ("c", "Glob", 2, 4, "two", False)])
        agent.reply(5, 6, None, [("c", "Shell", 6, None, "", False)])
        agent.reply(7, 8, None, [("c", "Grep", 8, 9, "three", False), ("c#2", "Write", 8, 9, "four", False)])
        # The same words with the same id, so the SDK keeps them once and names them twice.
        for start in (10, 20):
            agent.reply(start, start + 1, None, [("d", "Edit", start, start + 1, "five", True)])
        agent.run("q1", "FINISHED", 0, 30, sdk_usage(5, 0, 0, 2))
        events = self.read()
        self.assertCountEqual([(t.id, t.name, t.error, t.output) for t in events if t.type == "tool_call"], [
            ("run-1-q1/c", "Read", True, "one"), ("run-1-q1/c#2", "Glob", False, "two"),
            ("run-1-q1/c#3", "Shell", False, None), ("run-1-q1/c#4", "Grep", False, "three"),
            ("run-1-q1/c#2#2", "Write", False, "four"),
            ("run-1-q1/d", "Edit", True, "five"), ("run-1-q1/d#2", "Edit", True, "five")])
        self.assertEqual([c.calls for c in events if c.type == "model_call"], [5])
        store, collector = self.collector()
        self.assertEqual(collector.collect(DAY + 60 * SECOND), (9, []))

    def test_results_without_a_call_of_their_own(self):
        """A second result of one call, and the result of a call that is not in the messages."""
        agent = self.agent()
        agent.ask("q1", 0, "Hello")
        agent.reply(1, 2, None, [("c", "Read", 2, 3, "one", False)])
        result = lambda tool_id, words: agent.say("tool", [
            {"type": "tool-result", "toolCallId": tool_id, "toolName": "Late", "result": words}])
        agent.messages.append(result("c", "again"))
        agent.reply(4, 5, None, [("d", "Shell", 5, 6, "", False)], known=False)
        agent.messages.append(result("d", "two"))
        agent.run("q1", "FINISHED", 0, 30, sdk_usage(5, 0, 0, 2))
        self.assertEqual([(t.id, t.name, t.output) for t in self.read() if t.type == "tool_call"],
                         [("run-1-q1/c", "Read", "one"), ("run-1-q1/d", "Late", "two")])

    def test_a_tool_without_an_id_is_not_mixed_up_with_another(self):
        agent = self.agent()
        agent.ask("q1", 0, "Hello")
        agent.reply(1, 2, None, [("", "Read", 2, 3, "one", False), ("0", "Glob", 2, 3, "two", False), ("", "Read", 2, 3, "one", False)])
        agent.run("q1", "FINISHED", 0, 30, sdk_usage(5, 0, 0, 2))
        self.assertCountEqual([(t.id, t.name) for t in self.read() if t.type == "tool_call"],
                              [("run-1-q1/#0", "unknown"), ("run-1-q1/0", "Glob"), ("run-1-q1/#2", "unknown")])

    def test_an_upgrade_does_not_count_older_usage_as_new(self):
        """Versions 1 and 2 of stintd's database were made before this source."""
        home, upgraded = self.temp / "home", DAY + 900 * SECOND
        self.source = GrokSdk(home / ".cursor")
        agent = self.agent()
        agent.run("q1", "FINISHED", 0, 3, sdk_usage(5), checkpoint=False)
        for version in (1, 2):
            state = self.temp / f"{version}.db"
            Store(state, "host", DAY - SECOND).close()
            with closing(sqlite3.connect(state)) as db, db:
                for table in ("roots", "days")[:3 - version]:
                    db.execute(f"DROP TABLE {table}")
                db.execute("DELETE FROM meta WHERE key IN ('identity', 'roots_ready')")
                db.execute(f"PRAGMA user_version = {version}")
            with mock.patch.dict(os.environ, {"HOME": str(home)}):
                store = Store(state, "host", upgraded, [self.source])
            self.addCleanup(store.close)
            store.ensure_roots([self.source], upgraded)
            self.assertEqual(Collector(store, [self.source], origins=lambda _: {}).collect(upgraded), (2, []))
            self.assertEqual(store.counters(), [], version)

    def test_an_update_from_0_1_0_counts_nothing_twice(self):
        """Its database has the same version as now, and sessions of the CLI and the app as agent grok."""
        from test_agents import BASE, GrokHome
        from test_apps import GrokBuild

        # Every older session is from between the two.
        installed, updated = DAY - SECOND, BASE + 3600 * SECOND
        command_line, app = GrokHome(self.temp / ".grok"), GrokBuild("run")
        command_line.save("s1", [("t1", 1000, [("a", 2000, 3000)])], usage=[("t1", 10, 3, 1000, 900, 50)])
        app.setUp()
        self.addCleanup(app.doCleanups)
        app.ask("a", "q", 1000)
        app.message("a", "end", 5000, turnDurationMs=5500)
        app.about("a")
        agent = self.agent()
        agent.run("q1", "FINISHED", 0, 3, sdk_usage(5), checkpoint=False)
        before, state = [command_line.source, app.source], self.temp / "state.db"

        def opened(sources, now):
            store = Store(state, "host", now, sources)
            self.addCleanup(store.close)
            store.ensure_roots(sources, now)
            return store, Collector(store, sources, origins=lambda _: {})

        rows = lambda store: {name: store.db.execute(f"SELECT * FROM {name} WHERE id NOT LIKE 'run-%' ORDER BY id").fetchall()
                              for name in ("turns", "model_calls", "tool_calls")}
        amounts = lambda store: {(c.name, *c.labels.items()): c.value for c in store.counters()}
        store, collector = opened(before, installed)
        self.assertEqual(collector.collect(updated - SECOND), (5, []))
        saved, counted = rows(store), amounts(store)
        self.assertEqual(set(store.db.execute("SELECT agent, client FROM turns")), {("grok", "cli"), ("grok", "app")})
        self.assertEqual(sum(value for key, value in counted.items() if key[0] == "stintd.turns"), 2)
        self.assertEqual(store.db.execute("SELECT value FROM meta WHERE key = 'roots_ready'").fetchone(), (1,))
        store.close()

        store, collector = opened([*before, self.source], updated)
        self.assertEqual(collector.collect(updated), (2, []))
        self.assertEqual((rows(store), amounts(store)), (saved, counted))
        # A second start reads the same files again.
        store.db.execute("DELETE FROM files")
        store.close()
        store, collector = opened([*before, self.source], updated + SECOND)
        self.assertEqual(collector.collect(updated + SECOND), (0, []))
        self.assertEqual((rows(store), amounts(store)), (saved, counted))
        # What happens from now on does count, apart from the rest.
        later = dict.fromkeys(("created_at", "started_at", "updated_at", "finished_at"), "2026-12-20T12:00:00.000Z")
        agent.run("q2", "FINISHED", 910, 913, sdk_usage(7), checkpoint=False, **later)
        self.assertEqual(collector.collect(updated + 7200 * SECOND), (2, []))
        new = {key: value for key, value in amounts(store).items() if key not in counted}
        self.assertEqual({key: value for key, value in amounts(store).items() if key in counted}, counted)
        self.assertEqual([value for key, value in new.items() if key[0] == "stintd.turns"], [1])
        self.assertEqual({dict(key[1:])["client"] for key in new if "client" in dict(key[1:])}, {"sdk"})

    def test_an_index_in_another_form(self):
        path = self.source.root / "w" / "sdk-agent-store" / "h" / "index.db"
        path.parent.mkdir(parents=True)
        path.touch()
        self.assertEqual((self.read(), self.source.live()), ([], []))
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE other (x)")
        with self.assertRaisesRegex(ValueError, "cannot read"):
            self.read()

    def test_looking_changes_no_file(self):
        """Also when a killed process left its log behind, which is usual in T3 Code."""
        agent = self.agent()
        db = sqlite3.connect(agent.index)
        db.execute("SELECT * FROM runs").fetchall()
        agent.ask("q1", 0, "Hello")
        agent.reply(1, 2, "Hi.")
        agent.run("q1", "FINISHED", 0, 3, sdk_usage(5, 0, 0, 2))
        copy = GrokSdk(self.temp / "copy")
        shutil.copytree(self.source.directory, copy.directory)
        db.close()
        facts = lambda: {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in copy.directory.rglob("*") if p.is_file()}
        before = facts()
        self.assertGreater(len([p for p in before if p.name == "index.db-wal" and p.stat().st_size]), 0)
        watcher = Watcher()
        self.addCleanup(watcher.close)
        for folder in copy.live_folders():
            watcher.add(folder)
        self.assertEqual(len(copy.read(copy.find()[0]).events()), 2)
        self.assertEqual(copy.live(), [])
        self.assertEqual(facts(), before)
        self.assertEqual(watcher.read(), (set(), False), "or the live view would look again for ever")

    def files(self, path):
        return {p.name.removeprefix(path.name): p.stat().st_size for p in path.parent.iterdir() if p.is_file()}

    def test_an_empty_log_without_its_index(self):
        """SQLite can leave one behind. Nothing is in it, and nothing may be added beside it."""
        agent = self.agent()
        agent.run("q1", "ERROR", 0, 1, checkpoint=False)
        agent.index.with_name("index.db-wal").touch()
        before = self.files(agent.index)
        self.assertEqual(before["-wal"], 0)
        for keep_index in (True, False):
            with read_only(agent.index, keep_index) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM runs").fetchone(), (1,))
            self.assertEqual(self.files(agent.index), before)
        self.assertEqual([e.id for e in self.read()], ["run-1-q1"])

    def test_the_sdk_closes_just_before_the_database_is_opened(self):
        """That look fails, and the next one works."""
        agent = self.agent()
        writer, connect = sqlite3.connect(agent.index), sqlite3.connect
        writer.execute("SELECT * FROM runs").fetchall()
        agent.run("q1", "ERROR", 0, 1, checkpoint=False)
        self.assertGreater(self.files(agent.index)["-wal"], 0)

        def closes(*args, **kwargs):
            writer.close()
            return connect(*args, **kwargs)

        with mock.patch("stintd.transcript.sqlite3.connect", closes), self.assertRaisesRegex(ValueError, "cannot read"):
            self.read()
        self.assertNotIn("-shm", self.files(agent.index))
        for _ in range(2):
            self.assertEqual([e.id for e in self.read()], ["run-1-q1"])

    def test_the_sdk_closes_after_the_database_is_opened(self):
        """The first read comes before anything else, so the SDK keeps its log until the last one."""
        agent = self.agent()
        writer = sqlite3.connect(agent.index)
        writer.execute("SELECT * FROM runs").fetchall()
        agent.run("q1", "ERROR", 0, 1, checkpoint=False)
        before = self.files(agent.index)
        with read_only(agent.index, keep_index=True) as db:
            writer.close()
            self.assertEqual(db.execute("SELECT count(*) FROM runs").fetchone(), (1,))
        self.assertEqual(self.files(agent.index), before)

    def test_the_sdk_opens_the_database_while_it_is_read(self):
        for empty_log in (False, True):
            agent = self.agent(f"agent-{empty_log}")
            if empty_log:
                agent.index.with_name("index.db-wal").touch()
            with self.assertRaisesRegex(sqlite3.OperationalError, "was opened"), read_only(agent.index, keep_index=True):
                writer = sqlite3.connect(agent.index)
                self.addCleanup(writer.close)
                writer.execute("UPDATE agents SET name = 'x'")
                writer.commit()
            writer.close()

    def test_reading_while_the_sdk_writes(self):
        agent = self.agent()
        db = sqlite3.connect(agent.index)
        self.addCleanup(db.close)
        db.execute("SELECT * FROM runs").fetchall()
        for number in range(3):
            agent.run(f"q{number}", "ERROR", number, number + 1, checkpoint=False)
            self.assertEqual(len(self.read()), number + 1)


class Folders(Case):
    def test_paths(self):
        self.assertEqual(default_directory("grok-sdk", {"HOME": "/h"}), Path("/h/.cursor"))
        self.assertEqual(inner_folder_hint("grok-sdk", "/h/.cursor/projects"), Path("/h/.cursor"))
        root = Path("/h/.cursor/projects")
        source, index = GrokSdk("/h/.cursor"), root / "w" / "sdk-agent-store" / "hash" / "index.db"
        self.assertEqual(source.source_of(index), index)
        self.assertEqual(source.source_of(index.with_name("index.db-wal")), index)
        for other in (index.with_name("index.db-shm"), index.parent / "agents" / "a" / "store.db", root / "index.db",
                      root / "w" / "other" / "hash" / "index.db", Path("/else/w/sdk-agent-store/hash/index.db")):
            self.assertIsNone(source.source_of(other), other)
        for parts, wanted in ((("w",), True), (("w", "sdk-agent-store"), True), (("w", "sdk-agent-store", "h"), True),
                              (("w", "sdk-agent-store", "h", "agents"), False), (("w", "agent-transcripts"), False)):
            self.assertIs(source.watches(parts), wanted, parts)
        found, path = source_for(index)
        self.assertEqual((found.id, found.directory, path), ("grok-sdk", Path("/h/.cursor"), index))

    def test_a_store_near_the_top(self):
        for index in ("/sdk-agent-store/hash/index.db", "/w/sdk-agent-store/hash/index.db"):
            found, path = source_for(index)
            self.assertEqual((found.id, path), ("grok-sdk", Path(index)))

    def test_it_shares_no_folder_with_the_rest_of_grok_build(self):
        roots = {source.id: source.root for source in open_sources()}
        for other in ("grok", "grok-app"):
            self.assertFalse(roots["grok-sdk"].is_relative_to(roots[other]) or roots[other].is_relative_to(roots["grok-sdk"]))
        agent = self.agent()
        agent.run("q1", "FINISHED", 0, 1, sdk_usage(5))
        for other in (Grok(self.source.directory), GrokApp(self.source.directory)):
            self.assertEqual((other.find(), other.source_of(agent.index)), ([], None))

    def test_not_installed(self):
        self.assertEqual((self.source.find(), self.source.live(), self.source.live_folders()), ([], [], [self.source.root]))


class State(Live):
    """A process is open when it holds the agent's own database, as SQLite locks it."""

    def setUp(self):
        super().setUp()
        self.source = GrokSdk(self.temp / ".cursor")
        self.agent = SdkAgent(self.source.directory, SIZES)
        self.process(42)

    def process(self, pid, start=700):
        (self.proc / str(pid)).mkdir(exist_ok=True)
        (self.proc / str(pid) / "stat").write_text(f"{pid} (node) S {' '.join(['1'] + ['0'] * 17)} {start} 0\n")

    def run_it(self, status, request="q1", pid=42, start=700, began=0, ended=None, **columns):
        owner = {"runId": f"run-1-{request}", "pid": pid, "startTimeTicks": start}
        self.agent.run(request, status, began, ended, checkpoint=False, resume=json.dumps({"kind": "turn", "owner": owner}), **columns)
        # The SDK removes it from the agent when the run ends.
        about = {"localRunOwner": owner} if status == "RUNNING" else {}
        with closing(sqlite3.connect(self.agent.index)) as db, db:
            db.execute("UPDATE agents SET metadata_json = ?", (json.dumps(about),))

    def open(self, pid=42):
        self.hold(Path(f"{self.agent.store}-shm"), pid, "POSIX", "128")

    def look(self):
        return [(s.state, None if s.since_ms is None else s.since_ms - DAY // 1_000_000) for s in self.source.live(self.proc)]

    def test_working_and_then_open(self):
        self.run_it("RUNNING", began=10)
        session, = self.source.live(self.proc)
        self.assertEqual((session.agent, session.session_id, session.state, session.state_source, session.pid, session.cwd, session.client),
                         ("grok", SIZES, "working", "native", 42, "/work/demo", "sdk"))
        self.assertEqual(self.look(), [("working", 10_050)])
        self.run_it("FINISHED", began=10, ended=20)
        self.assertEqual(self.look(), [], "the agent was closed")
        self.open()
        self.assertEqual(self.look(), [("idle", 20_000)])
        for status, state in (("LEVITATING", "unknown"), ("CANCELLED", "idle"), ("EXPIRED", "idle"), ("ERROR", "error")):
            self.run_it(status, began=10, ended=20)
            self.assertEqual(self.look(), [(state, 20_000)])

    def test_only_the_last_run_that_started_counts(self):
        self.open()
        self.run_it("ERROR", ended=5)
        self.run_it("FINISHED", "q2", began=10, ended=20)
        self.agent.run("q3", "QUEUED", 30, checkpoint=False)
        self.assertEqual(self.look(), [("idle", 20_000)])

    def test_a_process_that_is_gone(self):
        self.run_it("RUNNING")
        self.process(42, start=701)
        self.assertEqual(self.look(), [], "another program has its number")
        self.run_it("RUNNING", pid=43)
        self.assertEqual(self.look(), [])
        self.run_it("RUNNING", start=701)
        self.assertEqual(len(self.look()), 1)

    def test_one_process_with_many_agents(self):
        """Those that are closed do not hide those after them."""
        empty = self.source.root / "a" / "sdk-agent-store" / "h" / "index.db"
        empty.parent.mkdir(parents=True)
        empty.touch()
        self.run_it("RUNNING", pid=43)
        for number, status in ((7, "FINISHED"), (8, "RUNNING")):
            agent = SdkAgent(self.source.directory, f"agent-zz-{number}")
            owner = {"runId": f"run-{number}-q1", "pid": 42, "startTimeTicks": 700}
            agent.run("q1", status, 0, 1, checkpoint=False, resume=json.dumps({"owner": owner}))
        self.assertEqual([(s.session_id, s.state) for s in self.source.live(self.proc)], [("agent-zz-8", "working")])

    def test_a_store_that_cannot_be_read_does_not_hide_the_others(self):
        self.run_it("RUNNING")
        damaged = self.source.root / "a" / "sdk-agent-store" / "h" / "index.db"
        damaged.parent.mkdir(parents=True)
        damaged.write_bytes(b"x" * 5000)
        self.assertEqual(self.look(), [("working", 50)])
        # Deleted after it was found.
        gone = damaged.with_name("gone.db")
        with mock.patch.object(GrokSdk, "find", return_value=[gone, self.agent.index]):
            self.assertEqual(self.look(), [("working", 50)])

    def test_another_process_that_reads_the_messages(self):
        self.run_it("FINISHED", ended=5)
        self.open(pid=99)
        self.assertEqual(self.look(), [])

    def test_a_start_time_in_another_form(self):
        self.process(42, start=1)
        for start, found in ((1, 1), (None, 1), (True, 0), (1.0, 0), ("1", 0)):
            self.run_it("RUNNING", start=start)
            self.assertEqual(len(self.look()), found, repr(start))

    def test_an_older_index_without_the_column(self):
        self.run_it("RUNNING")
        with closing(sqlite3.connect(self.agent.index)) as db, db:
            db.execute("ALTER TABLE runs DROP COLUMN resume")
        self.assertEqual(len(self.look()), 1)

    def test_an_owner_in_another_form(self):
        self.agent.run("q1", "RUNNING", 0, checkpoint=False, resume="[]")
        self.assertEqual(self.look(), [])


class InT3Code(unittest.TestCase):
    def test_which_agent_it_is(self):
        """T3 Code still says "cursor" for Grok Build, whichever part of it ran."""
        from test_orchestrator import Case as Orchestrator

        other = "00000000-0000-4000-8000-000000000009"
        case = Orchestrator("run")
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.t3_server()
        case.t3_thread("a", driver="cursor", native=SIZES)
        case.t3_turn("a", "running")
        case.t3_request("a", "command")
        case.t3_thread("b", driver="cursor", native=other)
        ran, _ = t3code.read(case.t3, t3code.server(case.t3, case.proc))
        self.assertEqual(set(ran), {("grok", SIZES), ("grok", other)})
        look = Look(case.proc)
        self.assertEqual(look.origins([])["grok", SIZES].orchestrator, "t3code")
        # The SDK does not write down that a tool waits, but T3 Code does.
        working = live.Session("grok", SIZES, "working", "native", pid=77, client="sdk")
        session = look.add_to([working], {"grok-sdk"})[0]
        self.assertEqual((session.state, session.reason, session.state_source, session.orchestrator, session.client),
                         ("blocked", "permission", "t3code", "t3code", "sdk"))
        # T3 Code runs it with the SDK, so that is the source that shows it.
        self.assertEqual({s.session_id for s in look.add_to([], {"grok-sdk"})}, {SIZES, other})
        self.assertEqual(look.add_to([], {"grok", "grok-app"}), [])

    def test_a_process_can_run_many_agents(self):
        """So what started it is not the orchestrator of each of them."""
        from test_orchestrator import Case as Orchestrator

        case = Orchestrator("run")
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.process(60, environ={"HC_TERMINAL_SOCKET": "x"})
        origins = lambda client: Look(case.proc).origins([live.Session("grok", SIZES, "working", "native", pid=60, client=client)])
        self.assertEqual([origin.orchestrator for origin in origins("cli").values()], ["herdr"])
        self.assertEqual((origins("sdk"), origins("app")), ({}, {}))


class Provider(Case):
    def provider(self, event):
        return {a["key"]: a["value"]["stringValue"] for a in span(event)["attributes"] if a["key"] == "gen_ai.provider.name"}

    def test_it_is_only_sent_when_it_is_known(self):
        """Grok Build also runs models of other makers."""
        make_sdk(self.source.directory)
        known = {"gen_ai.provider.name": "x_ai"}
        events = self.read()
        self.assertEqual({e.model: self.provider(e) for e in events if e.type == "model_call"},
                         {"grok-4.7": known, "claude-opus-5-6": {}, "made-up-model": {}, None: {}})
        # A turn can use several models, and a tool none.
        self.assertEqual([self.provider(e) for e in events if e.type != "model_call" and self.provider(e)], [])
        call = next(e for e in events if e.type == "model_call")
        self.assertEqual(self.provider(replace(call, model=None, provider="made-up")), {"gen_ai.provider.name": "made-up"})
        self.assertEqual(self.provider(replace(call, agent="claude", model=None)), {"gen_ai.provider.name": "anthropic"})


if __name__ == "__main__":
    unittest.main()
