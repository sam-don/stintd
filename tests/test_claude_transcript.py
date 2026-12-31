import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import cli
from stintd.claude_transcript import find, parse, parse_time, read, remove_copies
from stintd.events import Tokens, to_json
from stintd.pricing import cost_nano_usd, use as use_prices

FIXTURES = Path(__file__).parent / "fixtures" / "claude"


class Fixtures(unittest.TestCase):
    """The facts a reader would check by hand, apart from expected.jsonl."""

    @classmethod
    def setUpClass(cls):
        use_prices(None)
        cls.transcripts = [kept for _, kept in remove_copies([read(p) for p in find(FIXTURES)])]
        cls.turns = {t.id: t for x in cls.transcripts for t in x.turns}
        cls.calls = {c.id: c for x in cls.transcripts for c in x.model_calls}
        cls.tools = {t.id: t for x in cls.transcripts for t in x.tool_calls}

    def test_matches_the_expected_events(self):
        lines = [to_json(e) for t in self.transcripts for e in t.events()]
        self.assertEqual(lines, (FIXTURES / "expected.jsonl").read_text(encoding="utf-8").splitlines())

    def test_a_reply_over_several_lines_counts_once(self):
        call = self.calls["m1"]
        self.assertEqual(call.tokens, Tokens(10, 1000, 200, 300, 60, 25))
        # 10*4 + 1000*0.2 + 200*5 + 300*8 + 60*20 dollars per million tokens.
        self.assertEqual(call.cost_nano_usd, 4_840_000)
        self.assertEqual(call.output, "I will look.")

    def test_a_call_starts_when_its_request_was_sent(self):
        self.assertEqual(self.calls["m1"].start_ns, parse_time("2026-01-02T03:00:00Z"))
        self.assertEqual(self.calls["m2"].start_ns, self.tools["t1"].end_ns)

    def test_turns(self):
        self.assertEqual(
            {k: (t.origin, t.outcome) for k, t in self.turns.items() if k.startswith("p")},
            {
                "p1": ("human", "completed"),
                "p2": ("human", "completed"),
                "p3": ("agent", "error"),
                "p4": ("human", "interrupted"),
                "p5": ("human", None),
                "p6": ("human", "completed"),
            },
        )

    def test_older_versions_without_turn_marks(self):
        old = [t for t in self.turns.values() if t.session_id == "session-old"]
        self.assertEqual([(t.prompt, t.origin, t.outcome) for t in old],
                         [("Hello", "unknown", "completed"), ("Bye", "unknown", "completed")])
        self.assertEqual(self.calls["o1"].tokens, Tokens(input=3, cache_write_5m=400, output=2))

    def test_parallel_subagents_keep_their_launcher_and_turn(self):
        for call_id, tool_id in (("h1", "t2"), ("h2", "t2"), ("h3", "t3")):
            call = self.calls[call_id]
            self.assertEqual((call.parent_tool_id, call.turn_id, call.session_id), (tool_id, "p2", "session-main"))
            self.assertEqual(self.tools[tool_id].turn_id, "p2")

    def test_copied_history_counts_once_and_stays_with_the_original(self):
        ids = [c.id for t in self.transcripts for c in t.model_calls]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(self.calls["m1"].session_id, "session-main")
        self.assertEqual(self.calls["m7"].session_id, "session-a-fork")

    def test_a_summary_of_the_conversation_does_not_start_the_turn_again(self):
        # Claude marks the summary as a prompt and gives it an older time.
        rows = [
            {"type": "user", "timestamp": "2026-01-02T03:10:00Z", "promptId": "p", "turnOrigin": "human",
             "message": {"content": "hi"}},
            {"type": "user", "timestamp": "2026-01-02T03:04:00Z", "promptId": "p", "turnOrigin": "human",
             "isCompactSummary": True, "message": {"content": "A summary"}},
            {"type": "assistant", "timestamp": "2026-01-02T03:10:05Z",
             "message": {"id": "m", "stop_reason": "tool_use", "content": []}},
        ]
        found = parse([json.dumps(row) for row in rows], "s")
        self.assertEqual([(t.start_ns, t.outcome) for t in found.turns], [(parse_time("2026-01-02T03:10:00Z"), None)])
        self.assertEqual(found.model_calls[0].start_ns, parse_time("2026-01-02T03:10:00Z"))

    def test_unfinished_work(self):
        self.assertFalse(self.calls["m6"].complete)
        self.assertIsNone(self.tools["t4"].end_ns)
        self.assertTrue(all(c.complete for c in self.calls.values() if c.id != "m6"))

    def test_unusual_prices(self):
        self.assertEqual(self.calls["m5"].cost_nano_usd, 2 * (100 * 4000 + 10 * 20_000))
        self.assertEqual(self.calls["h1"].cost_nano_usd, 1000 * 100 + 100 * 500)
        self.assertEqual(self.calls["h2"].cost_nano_usd, 1000 * 500 + 100_000 * 50 + 100 * 2500)
        self.assertEqual(self.calls["h3"].cost_nano_usd, (500 * 100 + 50 * 500) * 11 // 10 + 20_000_000)
        self.assertIsNone(self.calls["m6"].cost_nano_usd)

    def test_bad_lines_are_reported(self):
        self.assertEqual(sum(t.bad_lines for t in self.transcripts), 2)

    def test_fixture_clients_and_orchestrator_hints(self):
        by_session = {t.session_id: t for t in self.transcripts if t.subagent is None}
        self.assertEqual(
            by_session["session-moved"].hints,
            {("turn", "c1"): "t3code", ("model_call", "c-m1"): "t3code",
             ("turn", "c2"): "t3code", ("model_call", "c-m2"): "t3code"},
        )
        self.assertEqual({e.client for e in (*by_session["session-moved"].turns, *by_session["session-moved"].model_calls)}, {"sdk"})
        self.assertEqual(by_session["session-cli"].hints, {})
        self.assertEqual({e.client for e in (*by_session["session-cli"].turns, *by_session["session-cli"].model_calls)}, {"cli"})


class Parse(unittest.TestCase):
    def test_wrong_types_never_raise(self):
        junk = [None, 7, "x", [], {}, [None, 7], {"id": []}, True, 1.5]
        rows = []
        for value in junk:
            for kind in ("user", "assistant", "system", "derived-from", value):
                for name in ("message", "timestamp", "promptId", "uuid", "turnOrigin", "sessions", "agentId"):
                    rows.append({"type": kind, "message": {"id": "a", "content": value, "usage": value}, name: value})
            for name in ("id", "model", "stop_reason", "content", "usage"):
                rows.append({"type": "assistant", "message": {name: value}})
            for block in ({"type": "tool_use", "id": value, "input": value, "name": value},
                          {"type": "tool_result", "tool_use_id": "t", "content": value},
                          {"type": "text", "text": value}):
                rows += [{"type": k, "message": {"content": [block]}} for k in ("user", "assistant")]
            rows.append({"type": "assistant", "message": {"usage": {"input_tokens": value, "cache_creation": value}}})
        transcript = parse([json.dumps(r) for r in rows], "s")
        for event in transcript.events():
            json.loads(to_json(event))

    def test_deeply_nested_line_is_skipped(self):
        self.assertEqual(parse(["[" * 200_000], "s").bad_lines, 1)

    def test_time_is_exact(self):
        self.assertEqual(parse_time("1970-01-01T00:00:01.123Z"), 1_123_000_000)
        self.assertEqual(parse_time("2026-01-02T03:04:05.123Z") % 1_000_000_000, 123_000_000)
        self.assertEqual(parse_time("1970-01-01T01:00:00+01:00"), 0)
        self.assertEqual([parse_time(v) for v in ("soon", None, 5)], [0, 0, 0])


class Prices(unittest.TestCase):
    def setUp(self):
        use_prices(None)
        self.addCleanup(use_prices, None)

    def test_model_names(self):
        one = Tokens(input=1)
        self.assertEqual(cost_nano_usd("claude-haiku-4-5-20251001", one), 1000)
        self.assertEqual(cost_nano_usd("claude-opus-5-6[1m]", one), 4000)
        self.assertIsNone(cost_nano_usd("claude-opus-9", one))
        self.assertIsNone(cost_nano_usd(None, one))
        # This model has no published fast price.
        self.assertIsNone(cost_nano_usd("claude-sonnet-5-6", one, fast=True))


class Commands(unittest.TestCase):
    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(FIXTURES), HOME="/nonexistent", GROK_HOME="/nonexistent",
                             XDG_DATA_HOME="/nonexistent", XDG_CONFIG_HOME="/nonexistent"):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                return cli.main(list(args)), out.getvalue(), err.getvalue()

    def test_events_hide_content_unless_asked(self):
        path = str(FIXTURES / "projects/demo/session-main.jsonl")
        secrets = ("Größe", "wc -c", "no such file", "There is no")
        _, plain, _ = self.run_cli("events", path)
        _, full, _ = self.run_cli("events", "--content", path)
        self.assertIn('"name":"Bash"', plain)
        for secret in secrets:
            self.assertNotIn(secret, plain)
            self.assertIn(secret, full)

    def test_a_missing_file_is_an_error_but_others_are_shown(self):
        code, out, err = self.run_cli("events", "/missing.jsonl", str(FIXTURES / "projects/demo/session-old.jsonl"))
        self.assertEqual(code, 1)
        self.assertIn("o1", out)
        self.assertIn("/missing.jsonl", err)

    def test_usage(self):
        code, out, err = self.run_cli("usage", "--json")
        self.assertIn("no known price", err)
        models = json.loads(out)["agents"]["claude"]
        self.assertEqual(code, 0)
        self.assertEqual(models["claude-opus-5-6"]["calls"], 8)
        self.assertIsNone(models["made-up-model"]["cost_nano_usd"])
        self.assertIn("unknown", self.run_cli("usage")[1])

    def test_reader_that_stops_early(self):
        path = FIXTURES / "projects/demo/session-main.jsonl"
        code = "import sys; from stintd.cli import main; sys.exit(main(sys.argv[1:]))"
        process = subprocess.Popen([sys.executable, "-c", code, "events", *[str(path)] * 200],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        process.stdout.close()
        self.assertEqual(process.stderr.read(), b"")
        process.stderr.close()
        self.assertEqual(process.wait(), 0)


if __name__ == "__main__":
    unittest.main()
