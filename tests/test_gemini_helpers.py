"""The helper calls of Gemini CLI, which count from its log records beside its files. Everything here is made up."""

import json
import unittest
from dataclasses import replace
from unittest import mock

import isolated  # noqa: F401
from make_fixtures import (
    G_DEMO, G_FIND, G_TEAM, GEMINI, gemini_failed, gemini_helpers, gemini_repeated, gemini_request, gemini_response, gemini_usage,
    received, telemetry_events)
from stintd import inputs
from stintd.gemini_cli import GeminiCli
from stintd.store import SECOND
from stintd.sync import Collector
from test_gemini_cli import LATER, START, Case, saved

AGENT = "gemini-cli"


class Counting(Case):
    def setUp(self):
        super().setUp()
        self.source = GeminiCli(GEMINI)
        self.spool = self.temp / "otlp"
        self.files = self.read()
        self.helpers = [json.loads(line) for line in (GEMINI / "expected-telemetry.jsonl").read_text("utf-8").splitlines()]

    def send(self, *records, chosen=None):
        return received(gemini_request(*records), self.spool, chosen)

    def everything(self, chosen=None):
        return received(json.loads((GEMINI / "telemetry.json").read_text("utf-8")), self.spool, chosen)

    def collect(self, store, *sources, chosen=None, now_ns=LATER):
        store.use_inputs(chosen or {}, now_ns, sources)
        new, problems = Collector(store, list(sources), origins=lambda _: {}).collect(now_ns)
        self.assertEqual(problems, [])
        return new

    def calls(self, store):
        """{id: (session, turn, tokens)}"""
        return {row[0]: row[1:] for row in store.db.execute(
            "SELECT id, session_id, turn_id, input + cache_read + output FROM model_calls WHERE agent = ?", (AGENT,))}

    def test_the_fixture(self):
        text = (GEMINI / "telemetry.json").read_text("utf-8")
        self.assertEqual(json.loads(text), gemini_request(*gemini_repeated(GEMINI), *gemini_failed(), *gemini_helpers()))
        self.assertEqual(telemetry_events(json.loads(text)).encode(), (GEMINI / "expected-telemetry.jsonl").read_bytes())
        # It repeats the calls of the files, or there would be nothing to count twice.
        repeated = len(gemini_repeated(GEMINI)) // 2
        self.assertGreater(repeated, 10)
        self.assertEqual(text.count('"gemini_cli.api_response"'), repeated + 1 + len(self.helpers))

    def test_off(self):
        store = self.store()
        self.collect(store, self.source)
        calls = self.calls(store)
        self.assertTrue(calls)
        self.assertFalse([i for i in calls if i.startswith("otlp:")])
        self.assertEqual(store.input_periods(), {})

    def test_on_adds_only_what_the_files_do_not_have_in_any_order(self):
        batch, received_source = self.everything()
        self.assertEqual(batch.message, "gemini-cli is counted from its files, and from logs only the calls that the files do not have")
        self.assertEqual(batch.rejected, len(gemini_repeated(GEMINI)) // 2 + 1)
        alone = self.store("files.db")
        self.collect(alone, self.source)
        from_files = self.calls(alone)
        expected = {**from_files, **{e["id"]: (e["session_id"], None, sum(e["tokens"][k] for k in ("input", "cache_read", "output")))
                                     for e in self.helpers}}
        results = []
        for name, rounds in {
            "telemetry first": ([received_source], [self.source]), "files first": ([self.source], [received_source]),
            "together": ([self.source, received_source],), "other way round": ([received_source, self.source],),
        }.items():
            with self.subTest(name):
                store = self.store(f"{name}.db")
                for sources in rounds:
                    self.collect(store, *sources)
                self.assertEqual(self.calls(store), expected)
                # The turns and the tools are those of the files.
                self.assertEqual([saved(store)[t] for t in ("turns", "tool_calls")], [saved(alone)[t] for t in ("turns", "tool_calls")])
                # Again, and after the service starts again.
                before = saved(store)
                self.assertEqual(self.collect(store, self.source, received_source, now_ns=LATER + SECOND), 0)
                self.assertEqual(saved(store), before)
                results.append(before)
        self.assertTrue(all(result == results[0] for result in results))

    def test_the_helper_calls_are_in_the_sessions_of_the_files(self):
        self.assertEqual({e["session_id"] for e in self.helpers}, {G_DEMO, G_TEAM})
        self.assertLessEqual({G_DEMO, G_TEAM}, {e.session_id for e in self.files})
        # Their turn is not known, and the id in the event is not that of the turn in the file.
        self.assertEqual({e["turn_id"] for e in self.helpers}, {None})

    def test_a_record_that_is_sent_again_counts_once(self):
        store, record = self.store(), gemini_response(G_DEMO, 11, "utility_tool", gemini_usage(60, 0, 70))
        for _ in range(2):
            _, source = self.send(*record)
            self.collect(store, source, self.source)
        _, source = self.send(*record, *record)
        self.collect(store, source, self.source)
        mine = [i for i in self.calls(store) if i.startswith("otlp:")]
        self.assertEqual(len(mine), 1)
        # The rows are removed after a day, and a sender may still repeat one.
        for path in source.find():
            path.unlink()
        _, source = self.send(*record)
        self.collect(store, source, self.source, now_ns=LATER + 90_000 * SECOND)
        self.assertEqual([i for i in self.calls(store) if i.startswith("otlp:")], mine)

    def test_each_role(self):
        usage = gemini_usage(10, 0, 1)
        counted = {"utility_" + role for role in (
            "tool", "compressor", "summarizer", "router", "loop_detector", "next_speaker", "edit_corrector", "autocomplete",
            "fast_ack_helper", "state_snapshot_processor")}
        # What is not known to be missing from the files could be in them.
        roles = (*sorted(counted), "main", "subagent", None, "", "utility_", "utility_new", "UTILITY_TOOL", ["utility_tool"], 5)
        for number, role in enumerate(roles):
            with self.subTest(role=role):
                self.spool = self.temp / f"role {number}"
                batch, source = self.send(*gemini_response(G_DEMO, 11, role, usage))
                known = isinstance(role, str) and role in counted
                self.assertEqual((len(source.find()), batch.rejected), (1, 0) if known else (0, 1))

    def test_the_safety_checks_are_known_by_their_prompt(self):
        usage = gemini_usage(10, 0, 1)
        for number, (role, prompt, known) in enumerate((
            ("subagent", "conseca-policy-generation", True), ("subagent", "conseca-policy-enforcement", True),
            ("main", "conseca-policy-generation", False), ("subagent", "conseca-policy-generation#0", False),
        )):
            with self.subTest(role=role, prompt=prompt):
                self.spool = self.temp / f"check {number}"
                _, source = self.send(*gemini_response(G_TEAM, 11, role, usage, prompt=prompt))
                self.assertEqual(len(source.find()), known)

    def test_whoever_chose_logs_gets_every_call_from_them(self):
        store = self.store()
        batch, source = self.everything({AGENT: "logs"})
        self.assertEqual(batch.rejected, 0)
        self.collect(store, self.source, source, chosen={AGENT: "logs"}, now_ns=START - SECOND)
        self.collect(store, self.source, source, chosen={AGENT: "logs"})
        calls = self.calls(store)
        self.assertEqual(len(calls), len(gemini_repeated(GEMINI)) // 2 + 1 + len(self.helpers))
        self.assertTrue(all(i.startswith("otlp:") for i in calls))
        # They then have the prompt that the event names, as all calls from logs do.
        self.assertEqual({turn for i, (_, turn, _) in calls.items() if i.startswith(inputs.HELPER)}, {
            f"{G_DEMO}########1", f"{G_DEMO}-verify", f"{G_FIND}#0", "conseca-policy-generation"})

    def test_an_agent_that_is_off_or_uses_another_signal_has_no_helper_calls(self):
        for name in ("off", "traces", "metrics"):
            with self.subTest(name):
                self.spool = self.temp / name
                batch, source = self.everything({AGENT: name})
                self.assertEqual(source.find(), [])
                self.assertIn("is not counted" if name == "off" else f"is counted from its {name}", batch.message)

    def test_a_change_of_the_input_neither_loses_nor_repeats_a_helper_call(self):
        _, source = self.send(*gemini_response(G_DEMO, 11, "utility_tool", gemini_usage(60, 0, 70), took=2000))
        call, = (event for path in source.find() for event in source.read(path).events())
        self.assertEqual(((call.start_ns - START) // SECOND, (call.end_ns - START) // SECOND), (9, 11))
        during = START + 10 * SECOND
        for spans, expected in (
            # There is only one record of it, so it does not matter which of the two was in use.
            ([[0, "files"], [during, "logs"]], True), ([[0, "logs"], [during, "files"]], True), ([[0, "files"]], True),
            ([[0, "files"], [during, "off"]], False), ([[0, "traces"], [during, "files"]], False),
            ([[0, "off"]], False), ([[0, "off"], [START, "files"]], True), ([[0, "files"], [LATER, "off"]], True),
        ):
            with self.subTest(spans=spans):
                self.assertEqual(inputs.counts_from(call, "logs", {AGENT: spans}), expected)
                self.assertFalse(inputs.counts_from(call, "traces", {AGENT: [[0, "off"]]}))

    def test_other_calls_count_from_their_own_input_only(self):
        call = next(e for e in self.files if e.type == "model_call")
        self.assertEqual([name for name in inputs.INPUTS if inputs.counts_from(call, name, {})], ["files"])
        helper = replace(call, id=self.helpers[0]["id"])
        self.assertEqual([name for name in inputs.SIGNALS if inputs.counts_from(helper, name, {AGENT: [[0, "logs"]]})], ["logs"])

    def test_saved_helper_calls_do_not_look_like_telemetry_from_before_the_files_were_read(self):
        """Otherwise the files would stop counting from the first helper call on."""
        store, (_, source) = self.store(), self.everything()
        self.collect(store, source)
        self.assertIsNone(inputs.received_since(store.db, AGENT))
        self.collect(store, self.source, source, now_ns=LATER + SECOND)
        self.assertEqual(store.input_periods(), {})
        # What was received before does.
        older = self.store("older.db")
        _, source = self.everything({AGENT: "logs"})
        with mock.patch.object(inputs, "file_agents", lambda: {"claude"}):
            self.collect(older, source)
        self.assertIsNotNone(inputs.received_since(older.db, AGENT))

    def test_content_is_off_by_default(self):
        batch, source = self.everything()
        kept = b"".join(path.read_bytes() for path in source.find())
        self.assertNotIn(b"SECRET", kept)
        self.assertNotIn(b"example.invalid", kept)


if __name__ == "__main__":
    unittest.main()
