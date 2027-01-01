"""Price overrides, matching, zeros, and commands. Every record here is made up."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import cli, doctor, otlp, sender, service
from stintd.claude_transcript import Claude, read
from stintd.events import ModelCall, Tokens
from stintd.pricing import cost_nano_usd, load_user, resolve, use as use_prices
from stintd.settings import Settings
from stintd.store import Counter, Store, counts
from stintd.sync import Collector
from stintd.transcript import parse_time
from stintd.watcher import Watcher
from test_sync import AFTER, BEFORE, HOUR, SyncCase

ROOT = Path(__file__).resolve().parents[1]


def write_prices(directory, data):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "prices.json").write_text(json.dumps(data), encoding="utf-8")


class Validation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        use_prices(None)
        self.addCleanup(use_prices, None)

    def load(self, data=None, raw=None):
        path = self.directory / "prices.json"
        path.write_text(raw if raw is not None else json.dumps(data), encoding="utf-8")
        return load_user(self.directory)

    def test_no_file(self):
        self.assertEqual(load_user(self.directory), ({}, ()))

    def test_rules(self):
        table, warnings = self.load({"models": {"local": {"input": 0, "output": 0}}})
        self.assertEqual(table["models"]["local"]["input"], 0)
        self.assertEqual(warnings, ())
        bad = [
            {"version": 2},
            {"version": True},
            {"models": {"local": {"input": 1}}},
            {"models": {"local": {"input": 1, "output": 1, "cache-read": 1}}},
            {"models": {"local": {"input": True, "output": 1}}},
            {"models": {"local": {"input": -1, "output": 1}}},
            {"models": {"local": {"input": 1.1234567, "output": 1}}},
            {"models": {"": {"input": 1, "output": 1}}},
            {"models": {"a": {"input": 1, "output": 1}}, "aliases": {"a": "claude-opus-5-6"}},
            {"aliases": {"a": "b", "b": "claude-opus-5-6"}},
            {"models": {"a": {"input": 1, "output": 1, "changes": [{"from": "soon", "input": 1, "output": 1}]}}},
            {"models": {"a": {"input": 1, "output": 1, "changes": [
                {"from": "2027-02-01", "input": 1, "output": 1},
                {"from": "2027-01-01", "input": 1, "output": 1},
            ]}}},
            {"models": {"a": {"input": 1, "output": 1, "fast_multiplier": 0}}},
            # Leaving it out says the same.
            {"models": {"a": {"input": 1, "output": 1, "fast_multiplier": None}}},
            *({"models": {"a": {"input": 1, "output": 1, "fast_multiplier": 2, "long_prompt": {
                "over": 9, "input": 1, "output": 1, "fast_multiplier": fast}}}} for fast in (0, -1, "2", True, [])),
        ]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.load(data)
        with self.assertRaises(ValueError):
            self.load(raw='{"models": {"a": {"input": 1, "output": 1}, "a": {"input": 2, "output": 2}}}')
        with self.assertRaises(ValueError):
            self.load(raw='{"models": {"a": {"input": NaN, "output": 1}}}')
        _, warnings = self.load({"aliases": {"gone": "no-such-model"}})
        self.assertTrue(warnings)


class Matching(unittest.TestCase):
    def setUp(self):
        use_prices(None)
        self.addCleanup(use_prices, None)
        self.one = Tokens(input=1)

    def test_precedence_and_suffixes(self):
        use_prices({
            "models": {
                "claude-opus-5-6": {"input": 1, "output": 2},
                "qwen3": {"input": 1, "output": 1},
                "ollama/qwen3:8b": {"input": 3, "output": 3},
                "anthropic/claude-opus-5-6": {"input": 9, "output": 9},
            },
            "aliases": {"local": "claude-opus-5-6"},
        })
        self.assertEqual(cost_nano_usd("anthropic/claude-opus-5-6", self.one, provider="anthropic"), 9000)
        self.assertEqual(cost_nano_usd("claude-opus-5-6", self.one), 1000)
        self.assertEqual(cost_nano_usd("claude-opus-5-6[1m]", self.one), 1000)
        self.assertEqual(cost_nano_usd("local", self.one), 1000)
        self.assertEqual(cost_nano_usd("qwen3", self.one), 1000)
        self.assertIsNone(cost_nano_usd("qwen3-max", self.one))
        self.assertEqual(cost_nano_usd("qwen3:8b", self.one, provider="ollama"), 3000)
        use_prices({"models": {"claude-opus-5-6": {"input": 1, "output": 2}}})
        self.assertIsNone(cost_nano_usd("claude-opus-5-6", Tokens(input=1, cache_read=1)))

    def test_routes_and_unknown_rows(self):
        self.assertEqual(cost_nano_usd("anthropic/claude-opus-5.6", self.one), 4000)
        self.assertEqual(cost_nano_usd("google/gemini-4-neon", Tokens(input=1_000_000)), 3_000_000_000)
        self.assertEqual(cost_nano_usd("x-ai/grok-4.7", Tokens(input=1_000_000), calls=6), 2_000_000_000)
        self.assertEqual(cost_nano_usd("xai/grok-4.7", Tokens(input=1_000_000), calls=6), 2_000_000_000)
        self.assertEqual(cost_nano_usd("openrouter/google/gemini-4-neon", Tokens(input=1_000_000)), 3_000_000_000)
        self.assertEqual(cost_nano_usd("global.anthropic.claude-opus-5-6-20251101-v1:0", self.one), 4000)
        arn = "arn:aws:bedrock:us-east-1:000000000000:inference-profile/global.anthropic.claude-opus-5-6"
        self.assertEqual(cost_nano_usd(arn, self.one), 4000)
        for name in (
            "us.anthropic.claude-opus-5-6",
            "eu.anthropic.claude-opus-5-6",
            "jp.anthropic.claude-opus-5-6",
            "us-gov.anthropic.claude-opus-5-6",
            "anthropic.claude-opus-5-6",
            "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/example",
            "claude-opus-5-6@default",
            "anthropic/claude-opus-5-6:nitro",
            "claude-opus-5-6:free",
            "google/claude-opus-5-6",
            "x-ai/gemini-4-neon",
            "anthropic/gemini-4-neon",
        ):
            with self.subTest(name=name):
                self.assertIsNone(cost_nano_usd(name, self.one))
        use_prices({"models": {arn: {"input": 1, "output": 1}}})
        self.assertEqual(cost_nano_usd(arn, self.one), 1000)
        self.assertEqual(resolve("claude-opus-5-6")[1], "bundled")

    def test_zero_unknown_and_arithmetic(self):
        use_prices({"models": {
            "free": {"input": 0, "cache_read": 0, "cache_write_5m": 0, "cache_write_1h": 0, "output": 0,
                     "fast_multiplier": 1},
            "tiny": {"input": 0.0004, "output": 0},
            "fast": {"input": 1, "output": 1, "fast_multiplier": 1.5},
            "partial": {"input": 1, "output": 1},
        }})
        self.assertEqual(cost_nano_usd("free", Tokens(input=10, output=10)), 0)
        self.assertIsNone(cost_nano_usd("partial", Tokens(input=1, cache_read=1)))
        self.assertEqual(cost_nano_usd("tiny", Tokens(input=1)), 0)
        self.assertEqual(cost_nano_usd("tiny", Tokens(input=3)), 1)
        got = cost_nano_usd("fast", Tokens(input=1), fast=True)
        self.assertEqual(got, 1500)
        self.assertIs(type(got), int)
        self.assertEqual(
            cost_nano_usd("claude-haiku-5-5", Tokens(input=500, output=50), us_only=True, web_searches=2),
            (500 * 100 + 50 * 500) * 11 // 10 + 20_000_000,
        )
        self.assertIsNone(cost_nano_usd("made-up-model", self.one))

    def test_github_copilot_names(self):
        for name, bundled in (("claude-sonnet-4.6", "claude-sonnet-4-6"), ("claude-opus-5.6", "claude-opus-5-6"),
                              ("claude-sonnet-5", "claude-sonnet-5"), ("gpt-5.3-codex", "gpt-5.3-codex"), ("claude-opus-5.6-fast", None), ("made-up-4.6", None)):
            entry, _, _, found = resolve(name)
            self.assertEqual(found if entry else None, bundled, name)

    def test_the_first_price_of_mai_code_2_ends(self):
        for day, cost in (("2027-05-16", 50_000), ("2027-05-17", 100_000)):
            self.assertEqual(cost_nano_usd("mai-code-2-flash", Tokens(input=1000), at_ns=parse_time(day)), cost)

    def test_bundled_results_stay_whole_numbers(self):
        from stintd.pricing import prices
        million = Tokens(input=100, cache_read=20, output=5)
        for name in prices()["models"]:
            cost = cost_nano_usd(name, million)
            if cost is not None:
                self.assertIs(type(cost), int, name)


class ZerosAndHistory(SyncCase):
    def test_known_zero_creates_a_cost_series(self):
        zero = ModelCall(agent="claude", session_id="s", turn_id="t", id="c0", model="free",
                         start_ns=AFTER, end_ns=AFTER, complete=True, error=False, stop_reason="end_turn",
                         tokens=Tokens(input=3, output=1), cost_nano_usd=0)
        unknown = ModelCall(agent="claude", session_id="s", turn_id="t", id="c1", model="unknown",
                            start_ns=AFTER, end_ns=AFTER, complete=True, error=False, stop_reason="end_turn",
                            tokens=Tokens(input=3, output=1), cost_nano_usd=None)
        names = {(name, amount) for name, _, amount in counts(zero)}
        self.assertIn(("stintd.cost.usd", 0), names)
        self.assertFalse(any(name == "stintd.cost.usd" for name, _, _ in counts(unknown)))
        body = json.loads(otlp.metrics(
            [Counter("stintd.cost.usd", {"agent": "claude", "model": "free"}, AFTER, 0, 0)],
            "host", AFTER + 2_000_000_000,
        ))
        points = body["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["sum"]["dataPoints"]
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["asDouble"], 0)

    def test_saved_costs_stay_after_a_price_change(self):
        self.install()
        settings = Settings(self.state / "settings")
        write_prices(settings.directory, {"models": {"claude-opus-5-6": {"input": 4, "output": 20,
                                                                        "cache_read": 0.2, "cache_write_5m": 5,
                                                                        "cache_write_1h": 8}}})
        use_prices(settings.load().prices)
        store = Store(self.state / "hist.db", "host", BEFORE)
        self.addCleanup(store.close)
        collector = Collector(store, [Claude(self.config)])
        collector.collect(AFTER)
        before = [tuple(row) for row in store.db.execute("SELECT name, labels, value FROM counters ORDER BY name, labels")]
        days = [tuple(row) for row in store.db.execute("SELECT day, agent, cost_nano_usd FROM days ORDER BY day, agent")]
        traces = [row[0] for row in store.db.execute("SELECT body FROM outbox ORDER BY id")]
        write_prices(settings.directory, {"models": {"claude-opus-5-6": {"input": 40, "output": 200,
                                                                        "cache_read": 2, "cache_write_5m": 50,
                                                                        "cache_write_1h": 80}}})
        use_prices(settings.load().prices)
        collector.collect(AFTER + HOUR)
        after = [tuple(row) for row in store.db.execute("SELECT name, labels, value FROM counters ORDER BY name, labels")]
        self.assertEqual(before, after)
        self.assertEqual(days, [tuple(row) for row in store.db.execute("SELECT day, agent, cost_nano_usd FROM days ORDER BY day, agent")])
        self.assertEqual(traces, [row[0] for row in store.db.execute("SELECT body FROM outbox ORDER BY id")])
        path = self.config / "projects" / "demo" / "session-main.jsonl"
        fresh = read(path).model_calls[0].cost_nano_usd
        self.assertNotEqual(fresh, 4_840_000)


class Reload(SyncCase):
    def setUp(self):
        super().setUp()
        self.install()
        self.settings = Settings(self.state / "settings")
        self.logged = []
        self.store = Store(self.state / "state.db", "host", AFTER)
        self.addCleanup(self.store.close)
        self.watcher = Watcher()
        self.addCleanup(self.watcher.close)
        self.service = service.Service(
            [Claude(self.config)], self.settings, self.store, self.watcher, lambda: self.now, self.logged.append
        )

    def test_override_reload_broken_and_delete(self):
        write_prices(self.settings.directory, {"models": {"claude-opus-5-6": {"input": 1, "output": 2}}})
        self.service.load_settings()
        self.assertEqual(cost_nano_usd("claude-opus-5-6", Tokens(input=1)), 1000)
        (self.settings.directory / "prices.json").write_text("{", encoding="utf-8")
        self.service.load_settings()
        self.assertEqual(cost_nano_usd("claude-opus-5-6", Tokens(input=1)), 1000)
        self.assertTrue(any("prices.json" in message or "JSON" in message for message in self.logged))
        write_prices(self.settings.directory, {"models": {"claude-opus-5-6": {"input": 2, "output": 2}}})
        self.service.load_settings()
        self.assertEqual(cost_nano_usd("claude-opus-5-6", Tokens(input=1)), 2000)
        (self.settings.directory / "prices.json").unlink()
        self.service.look_at = 0
        self.service.work()
        self.assertEqual(cost_nano_usd("claude-opus-5-6", Tokens(input=1)), 4000)

    def test_deleting_a_broken_file_clears_the_problem(self):
        (self.settings.directory / "prices.json").write_text("{", encoding="utf-8")
        self.service.load_settings()
        self.assertTrue(self.service.problems.current.get("settings"))
        (self.settings.directory / "prices.json").unlink()
        self.service.look_at = 0
        self.service.work()
        self.assertFalse(self.service.problems.current.get("settings"))
        self.assertTrue(any("working again" in message for message in self.logged))
        self.assertEqual(cost_nano_usd("claude-opus-5-6", Tokens(input=1)), 4000)

    def test_startup_refuses_broken_prices(self):
        (self.settings.directory / "prices.json").write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            service.Service([Claude(self.config)], self.settings, self.store, self.watcher, lambda: self.now, [].append)


class Commands(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(use_prices, None)
        use_prices(None)
        self.home = Path(temp.name)
        self.env = {"XDG_CONFIG_HOME": str(self.home), "HOME": str(self.home / "home")}

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return cli.main(list(args)), out.getvalue(), err.getvalue()

    def test_commands_and_doctor(self):
        code, out, _ = self.run_cli("prices")
        self.assertEqual(code, 0)
        self.assertIn("No user prices.", out)
        code, out, err = self.run_cli("prices", "set", "ollama/qwen3:8b", "--free")
        self.assertEqual(code, 0)
        self.assertIn("will not change", out)
        saved = json.loads((self.home / "stintd" / "prices.json").read_text())
        self.assertEqual(saved["models"]["ollama/qwen3:8b"]["input"], 0)
        self.assertEqual(saved["models"]["ollama/qwen3:8b"]["fast_multiplier"], 1)
        code, out, _ = self.run_cli("prices", "show", "ollama/qwen3:8b")
        self.assertEqual(code, 0)
        self.assertIn("user", out)
        code, _, _ = self.run_cli("prices", "show", "no-such-model")
        self.assertEqual(code, 1)
        code, _, err = self.run_cli("prices", "set", "copy", "--like", "claude-opus-5-6", "--times", "1.1")
        self.assertEqual(code, 0)
        saved = json.loads((self.home / "stintd" / "prices.json").read_text())
        self.assertEqual(saved["models"]["copy"]["input"], 4.4)
        code, _, err = self.run_cli("prices", "set", "partial", "--input", "1", "--output", "2")
        self.assertEqual(code, 0)
        self.assertIn("unknown", err)
        code, _, _ = self.run_cli("prices", "alias", "mine", "claude-opus-5-6")
        self.assertEqual(code, 0)
        code, out, _ = self.run_cli("prices", "--json")
        self.assertEqual(json.loads(out)["aliases"]["mine"], "claude-opus-5-6")
        code, _, _ = self.run_cli("prices", "unset", "mine")
        self.assertEqual(code, 0)
        code, _, _ = self.run_cli("prices", "set", "x", "--free", "--like", "claude-opus-5-6")
        self.assertEqual(code, 1)
        settings = Settings(self.home / "stintd")
        checks = {c.name: c for c in doctor.examine([], settings, self.home / "state", False, AFTER)}
        self.assertEqual(checks["prices"].status, "ok")
        write_prices(settings.directory, {"aliases": {"gone": "missing-model"}})
        checks = {c.name: c for c in doctor.examine([], settings, self.home / "state", False, AFTER)}
        self.assertEqual(checks["prices"].status, "warn")
        (settings.directory / "prices.json").write_text("{", encoding="utf-8")
        checks = {c.name: c for c in doctor.examine([], settings, self.home / "state", False, AFTER)}
        self.assertEqual(checks["prices"].status, "fail")
        code, _, err = self.run_cli("usage")
        self.assertEqual(code, 1)
        code, _, err = self.run_cli("events", "missing.jsonl")
        self.assertEqual(code, 1)

    def test_a_copy_of_a_price_that_is_partly_unknown(self):
        """OpenAI publishes no price of Fast for a long prompt to these."""
        for model in ("gpt-5.5", "gpt-5.4"):
            for times in ((), ("--times", "2")):
                with self.subTest(model=model, times=times):
                    code, _, err = self.run_cli("prices", "set", "mine", "--like", model, *times)
                    self.assertEqual((code, "fast_multiplier" in err), (0, False))
                    self.assertEqual(self.run_cli("prices", "show", "mine")[0], 0)
                    use_prices(load_user(self.home / "stintd")[0])
                    for tokens, fast in ((1000, False), (1000, True), (300_000, False), (300_000, True)):
                        cost = cost_nano_usd(model, Tokens(input=tokens), fast=fast)
                        self.assertEqual(cost is None, fast and tokens > 1000)
                        self.assertEqual(cost_nano_usd("mine", Tokens(input=tokens), fast=fast), cost and cost * (2 if times else 1))

    def test_broken_prices_stop_usage_and_events(self):
        write_prices(self.home / "stintd", {})
        (self.home / "stintd" / "prices.json").write_text("{", encoding="utf-8")
        self.assertEqual(self.run_cli("usage")[0], 1)
        self.assertEqual(self.run_cli("events", "x.jsonl")[0], 1)
        self.assertEqual(self.run_cli("prices")[0], 1)

    def test_invalid_writes_leave_the_file_alone(self):
        path = self.home / "stintd" / "prices.json"
        self.assertEqual(self.run_cli("prices", "set", "keep", "--free")[0], 0)
        before = path.read_text(encoding="utf-8")
        for args in (
            ("prices", "set", "", "--free"),
            ("prices", "alias", "", "claude-opus-5-6"),
            ("prices", "alias", "mine", ""),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.run_cli(*args)[0], 1)
                self.assertEqual(path.read_text(encoding="utf-8"), before)
                self.assertEqual(self.run_cli("prices")[0], 0)

    def test_like_refuses_rate_flags(self):
        self.assertEqual(self.run_cli("prices", "set", "copy", "--like", "claude-opus-5-6")[0], 0)
        for flag, value in (("--cache-read", "1"), ("--cache-write-5m", "1"),
                            ("--cache-write-1h", "1"), ("--fast-multiplier", "2")):
            with self.subTest(flag=flag):
                self.assertEqual(self.run_cli("prices", "set", "copy", "--like", "claude-opus-5-6", flag, value)[0], 1)
        saved = json.loads((self.home / "stintd" / "prices.json").read_text())
        self.assertEqual(saved["models"]["copy"]["input"], 4)

    def test_prices_json_before_show(self):
        code, out, _ = self.run_cli("prices", "--json", "show", "claude-opus-5-6")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["source"], "bundled")
        code, out, _ = self.run_cli("prices", "show", "claude-opus-5-6", "--json")
        self.assertEqual(json.loads(out)["matched"], "claude-opus-5-6")


class Isolation(unittest.TestCase):
    def test_developer_file_does_not_change_bundled_costs(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(use_prices, None)
        directory = Path(temp.name) / "stintd"
        write_prices(directory, {"models": {"claude-opus-5-6": {"input": 99, "output": 99}}})
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": temp.name, "HOME": temp.name}):
            use_prices(None)
            self.assertEqual(cost_nano_usd("claude-opus-5-6", Tokens(input=1)), 4000)
            from stintd.claude_transcript import find, read, remove_copies
            from stintd.events import to_json
            fixtures = Path(__file__).parent / "fixtures" / "claude"
            lines = [to_json(e) for _, t in remove_copies([read(p) for p in find(fixtures)]) for e in t.events()]
            self.assertEqual(lines, (fixtures / "expected.jsonl").read_text(encoding="utf-8").splitlines())


class CheckPrices(unittest.TestCase):
    def test_recorded_samples(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("check_prices", ROOT / "tools" / "check_prices.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        bundled = {"models": {"claude-opus-5-6": {"input": 4, "output": 20, "cache_read": 0.2}}}
        litellm = {"claude-opus-5-6": {"input_cost_per_token": 4e-6, "output_cost_per_token": 2e-5,
                                       "cache_read_input_token_cost": 2e-7}}
        models_dev = {"anthropic": {"models": {"claude-opus-5-6": {"cost": {"input": 4, "output": 20, "cache_read": 0.2}}}}}
        code, lines = module.check(bundled, litellm, models_dev, "2026-12-28")
        self.assertEqual(code, 0)
        litellm["claude-opus-5-6"]["input_cost_per_token"] = 5e-6
        models_dev["anthropic"]["models"]["claude-opus-5-6"]["cost"]["input"] = 5
        code, lines = module.check(bundled, litellm, models_dev, "2026-12-28")
        self.assertEqual(code, 1)
        self.assertTrue(any("both datasets" in line for line in lines))
        code, lines = module.check(bundled, None, models_dev, "2026-12-28")
        self.assertEqual(code, 0)
        self.assertTrue(any("not checked" in line for line in lines))
        litellm["claude-opus-5-7"] = {"input_cost_per_token": 1e-6, "output_cost_per_token": 1e-6}
        models_dev["anthropic"]["models"]["claude-opus-5-7"] = {"cost": {"input": 1, "output": 1}}
        code, lines = module.check(bundled, litellm, models_dev, "2026-12-28")
        self.assertEqual(code, 1)
        self.assertTrue(any("claude-opus-5-7" in line for line in lines))

    def test_dated_names_replaced_changes_and_missing_rates(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("check_prices", ROOT / "tools" / "check_prices.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        bundled = {"models": {"claude-opus-5-6": {
            "input": 4, "output": 20, "cache_read": 0.2,
            "changes": [{"from": "2026-01-01", "input": 3, "output": 15}],
        }}}
        litellm = {"claude-opus-5-6-20260101": {
            "input_cost_per_token": 3e-6, "output_cost_per_token": 1.5e-5,
            "cache_read_input_token_cost": 2e-7,
        }}
        models_dev = {"anthropic": {"models": {"claude-opus-5-6-20260101": {
            "cost": {"input": 3, "output": 15, "cache_read": 0.2},
        }}}}
        code, lines = module.check(bundled, litellm, models_dev, "2026-12-28")
        self.assertEqual(code, 1)
        self.assertFalse(any("not bundled" in line for line in lines))
        self.assertTrue(any("cache_read" in line and "bundled has none" in line for line in lines))
        bundled = {"models": {"claude-opus-5-6": {"input": 4, "output": 20}}}
        litellm = {"claude-opus-5-6": {
            "input_cost_per_token": 4e-6, "output_cost_per_token": 2e-5,
            "cache_read_input_token_cost": 2e-7,
        }}
        models_dev = {"anthropic": {"models": {"claude-opus-5-6": {
            "cost": {"input": 4, "output": 20, "cache_read": 0.2},
        }}}}
        code, lines = module.check(bundled, litellm, models_dev, "2026-12-28")
        self.assertEqual(code, 1)
        self.assertTrue(any("bundled has none" in line for line in lines))

    def test_models_of_openai(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("check_prices", ROOT / "tools" / "check_prices.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        bundled = {"models": {"gpt-5.5": {"input": 5, "output": 30}, "gpt-5.4-mini": {"input": 1, "output": 4}}}
        rates, cost = {"input_cost_per_token": 5e-6, "output_cost_per_token": 3e-5}, {"cost": {"input": 5, "output": 30}}
        small = {"input_cost_per_token": 1e-6, "output_cost_per_token": 4e-6}, {"cost": {"input": 1, "output": 4}}
        # One of them is only there with its provider, and one only with the date of the snapshot.
        litellm = {"openai/gpt-5.5": rates, "gpt-5.4-mini-2026-03-05": small[0]}
        models = {"gpt-5.5": cost, "gpt-5.4-mini": small[1]}
        check = lambda: module.check(bundled, litellm, {"openai": {"models": models}}, "2026-12-28")
        self.assertEqual(check(), (0, ["bundled prices match the datasets that were checked"]))
        # Azure writes gpt-3.5 like this.
        for name in ("gpt-5.5-2026-04-23", "gpt-35-turbo", "gpt-4o", "gpt-image-2"):
            litellm[name], models[name] = rates, cost
        code, lines = check()
        self.assertEqual((code, [line.split(":")[1].strip() for line in lines]), (0, ["gpt-35-turbo", "gpt-4o", "gpt-image-2"]))
        litellm["gpt-5.10-2026-12-01"], models["gpt-5.10"] = rates, cost
        code, lines = check()
        self.assertEqual((code, [line for line in lines if not line.startswith("notice:")][0].startswith("gpt-5.10:")), (1, True))
        del litellm["gpt-5.10-2026-12-01"]
        litellm["openai/gpt-5.5"], models["gpt-5.5"] = {**rates, "input_cost_per_token": 6e-6}, {"cost": {"input": 6, "output": 30}}
        code, lines = check()
        self.assertEqual((code, any("gpt-5.5.input" in line and "both datasets" in line for line in lines)), (1, True))

    def test_only_newer_family_models_fail(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("check_prices", ROOT / "tools" / "check_prices.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        bundled = {"models": {
            "claude-opus-5-6": {"input": 4, "output": 20},
            "gemini-4-neon": {"input": 3, "output": 15},
            "gemini-3.8-flash": {"input": 0.75, "output": 3.75},
            "grok-4.7": {"input": 2, "output": 6},
        }}
        rates = {"input_cost_per_token": 1e-6, "output_cost_per_token": 1e-6}
        cost = {"cost": {"input": 1, "output": 1}}
        older = {
            "claude-opus-4-5@20251101": rates,
            "claude-opus-5.6": rates,
            "anthropic/claude-opus-5-6:nitro": rates,
            "gemini-2.5-pro": rates,
            "grok-3": rates,
            "grok-4.20": rates,
            "grok-4-1-fast": rates,
            "gemini-nano-banana-3": rates,
        }
        litellm = {
            "claude-opus-5-6": {"input_cost_per_token": 4e-6, "output_cost_per_token": 2e-5},
            "gemini-4-neon": {"input_cost_per_token": 3e-6, "output_cost_per_token": 1.5e-5},
            "gemini-3.8-flash": {"input_cost_per_token": 0.75e-6, "output_cost_per_token": 3.75e-6},
            "grok-4.7": {"input_cost_per_token": 2e-6, "output_cost_per_token": 6e-6},
            **older,
        }
        models_dev = {
            "anthropic": {"models": {"claude-opus-5-6": {"cost": {"input": 4, "output": 20}}}},
            "google": {"models": {
                "gemini-4-neon": {"cost": {"input": 3, "output": 15}},
                "gemini-3.8-flash": {"cost": {"input": 0.75, "output": 3.75}},
            }},
            "xai": {"models": {"grok-4.7": {"cost": {"input": 2, "output": 6}}}},
        }
        for name in older:
            plain = name.split("/")[-1]
            provider = "anthropic" if "claude" in plain else "google" if "gemini" in plain else "xai"
            models_dev[provider]["models"][plain] = cost
        code, lines = module.check(bundled, litellm, models_dev, "2026-12-28")
        self.assertEqual(code, 0)
        self.assertTrue(any(line.startswith("notice:") and "claude-opus-4-5" in line for line in lines))
        self.assertTrue(any(line.startswith("notice:") and "gemini-2.5-pro" in line for line in lines))
        self.assertTrue(any(line.startswith("notice:") and "grok-4.20" in line for line in lines))
        self.assertTrue(any(line.startswith("notice:") and "gemini-nano-banana-3" in line for line in lines))
        self.assertFalse(any("claude-opus-5-6" in line and "notice:" in line for line in lines))
        litellm["claude-opus-5-7"] = rates
        models_dev["anthropic"]["models"]["claude-opus-5-7"] = cost
        code, lines = module.check(bundled, litellm, models_dev, "2026-12-28")
        self.assertEqual(code, 1)
        self.assertTrue(any("claude-opus-5-7" in line and "newer" in line for line in lines))
        del models_dev["anthropic"]["models"]["claude-opus-5-7"]
        code, lines = module.check(bundled, litellm, models_dev, "2026-12-28")
        self.assertEqual(code, 0)
        self.assertFalse(any("claude-opus-5-7" in line and "newer" in line for line in lines))


class OpenCodePrices(unittest.TestCase):
    def setUp(self):
        use_prices(None)
        self.addCleanup(use_prices, None)

    def test_user_zero_beats_opencode_figure(self):
        from stintd.opencode import _cost
        tokens = Tokens(input=10, output=10)
        self.assertEqual(_cost("somebody/model", tokens, 0.25, 0), 250_000_000)
        self.assertIsNone(_cost("somebody/model", tokens, 0, 0))
        use_prices({"models": {"somebody/model": {"input": 0, "output": 0, "cache_read": 0,
                                                  "cache_write_5m": 0, "cache_write_1h": 0}}})
        self.assertEqual(_cost("somebody/model", tokens, 0.25, 0), 0)

    def test_matched_user_price_does_not_fall_back(self):
        from stintd.opencode import _cost
        tokens = Tokens(input=10, cache_read=10, output=10)
        use_prices({"models": {"local": {"input": 1, "output": 1}}})
        self.assertIsNone(_cost("local", tokens, 0.25, 0))
        use_prices({"models": {"claude-opus-5-6": {"input": 1, "output": 2}}})
        self.assertIsNone(_cost("claude-opus-5-6", tokens, 0.25, 0))
        use_prices({"aliases": {"gone": "no-such-model"}})
        self.assertIsNone(_cost("gone", tokens, 0.25, 0))
        use_prices({"aliases": {"mine": "grok-4.7"}})
        self.assertIsNone(_cost("mine", Tokens(input=1000, cache_write_5m=200, output=100), 0.25, 0))
        self.assertEqual(_cost("somebody/model", Tokens(input=10, output=10), 0.25, 0), 250_000_000)

    def test_bundled_missing_rate_falls_back_to_opencode_figure(self):
        from stintd.opencode import _cost
        tokens = Tokens(input=1000, cache_write_5m=200, output=100)
        self.assertEqual(_cost("grok-4.7", tokens, 0.25, 0), 250_000_000)
        self.assertEqual(_cost("gemini-4-neon", tokens, 0.25, 0), 250_000_000)
        self.assertIsNone(_cost("grok-4.7", tokens, 0, 0))


class SenderZero(SyncCase):
    def test_zero_counter_is_treated_as_sent_on_refusal(self):
        from stintd.settings import Backend as Address

        store = Store(self.state / "zero.db", "host", AFTER)
        self.addCleanup(store.close)
        store.db.execute(
            "INSERT INTO counters (name, labels, start_ns, value) VALUES ('stintd.cost.usd', ?, ?, 0)",
            (json.dumps({"model": "free"}), AFTER - 1_000_000_000),
        )
        self.backend.answers = [400]
        problems = sender.send_metrics(store, Address(f"{self.backend.url}/v1/metrics"), lambda: AFTER)
        self.assertEqual(problems, ["metrics: will retry: HTTP 400 Bad Request"])
        self.assertEqual(len(self.backend.paths), 1)
