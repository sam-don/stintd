import gzip
import json
import shutil
import sqlite3
import stat
import tempfile
import threading
import unittest
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import otlp_decode
import isolated  # noqa: F401
from stintd import cli, sender, store
from stintd.claude_transcript import Claude, parse_time
from stintd.pricing import use as use_prices
from stintd.settings import Backend as Address
from stintd.sync import only_one, sync

FIXTURES = Path(__file__).parent / "fixtures" / "claude"
BEFORE = parse_time("2026-01-01T00:00:00Z")
HOUR = 3600 * 1_000_000_000
AFTER = BEFORE + 48 * HOUR


class Backend:
    """Accepts OTLP and remembers it. `answers` holds statuses to give first."""

    def __init__(self):
        self.answers, self.traces, self.metrics, self.paths = [], [], [], []
        self.reason = b"{}"
        self.requests = []
        backend = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                backend.paths.append(self.path)
                encoding = self.headers.get("Content-Encoding", "")
                kind = self.headers.get("Content-Type", "")
                raw = gzip.decompress(body) if encoding == "gzip" else body
                if "protobuf" in kind:
                    decoded = otlp_decode.metrics(raw) if "metrics" in self.path else otlp_decode.traces(raw)
                else:
                    decoded = json.loads(raw or b"{}")
                backend.requests.append({
                    "path": self.path, "headers": dict(self.headers), "body": body,
                    "decoded": decoded, "encoding": encoding, "type": kind,
                })
                status = backend.answers.pop(0) if backend.answers else 200
                if status == 200:
                    (backend.metrics if "metrics" in self.path else backend.traces).append(decoded)
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/elsewhere")
                answer = b"{}" if status == 200 else backend.reason
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def do_GET(self):
                backend.paths.append("GET " + self.path)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def spans(self):
        return [s for t in self.traces for r in t["resourceSpans"] for x in r["scopeSpans"] for s in x["spans"]]

    def totals(self, request=-1):
        found = {}
        for metric in self.metrics[request]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]:
            for point in metric["sum"]["dataPoints"]:
                labels = attributes(point)
                labels.pop("host")
                found[(metric["name"], *labels.values())] = float(point.get("asInt", point.get("asDouble")))
        return found


def attributes(item):
    return {a["key"]: next(iter(a["value"].values())) for a in item["attributes"]}


class SyncCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(use_prices, None)
        use_prices(None)
        self.config, self.state = Path(temp.name) / "claude", Path(temp.name) / "state"
        shutil.copytree(FIXTURES, self.config)
        self.backend = Backend()
        self.addCleanup(self.backend.close)
        self.now = AFTER

    def install(self):
        """Start stintd before anything in the fixtures happened."""
        store.Store(self.state / "state.db", "host", BEFORE).close()

    def sync(self, traces=True, metrics=True):
        return sync(
            [Claude(self.config)],
            Address(f"{self.backend.url}/v1/traces") if traces else None,
            Address(f"{self.backend.url}/v1/metrics") if metrics else None,
            self.state,
            lambda: self.now,
        )


class Traces(SyncCase):
    def test_each_turn_is_one_tree(self):
        self.sync()
        spans = {s["spanId"]: s for s in self.backend.spans()}
        self.assertEqual(len(spans), len(self.backend.spans()))
        for span in spans.values():
            parent = span.get("parentSpanId")
            if parent and attributes(span).get("stintd.turn.id") != "p5":
                self.assertEqual(spans[parent]["traceId"], span["traceId"])
        by_id = {attributes(s).get("gen_ai.response.id"): s for s in spans.values()}
        launcher = spans[by_id["h1"]["parentSpanId"]]
        self.assertEqual(attributes(launcher)["gen_ai.tool.call.id"], "t2")
        call = attributes(by_id["m1"])
        self.assertEqual(call["gen_ai.usage.input_tokens"], "1510")
        self.assertEqual(call["gen_ai.usage.cache_write.input_tokens"], "500")
        self.assertEqual(call["stintd.cost.usd"], 0.00484)
        self.assertNotIn("stintd.cost.usd", attributes(by_id["m6"]))

    def test_no_content_leaves(self):
        self.sync()
        sent = json.dumps([self.backend.traces, self.backend.metrics], ensure_ascii=False)
        for secret in ("Größe", "wc -c", "no such file", "There is no", "Compare both", "API Error"):
            self.assertNotIn(secret, sent)

    def test_nothing_is_sent_twice(self):
        first = self.sync()[0]
        sent = len(self.backend.spans())
        self.assertEqual(first, sent)
        self.assertEqual(self.sync(), (0, 0, []))
        # A copy under another name brings nothing new.
        project = self.config / "projects" / "demo"
        shutil.copy(project / "session-main.jsonl", project / "session-copy.jsonl")
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(len(self.backend.spans()), sent)

    def test_unfinished_work_is_sent_when_it_finishes(self):
        self.now = parse_time("2026-01-02T03:01:43Z")
        self.sync()
        ids = {attributes(s).get("gen_ai.response.id") for s in self.backend.spans()}
        self.assertNotIn("m6", ids)
        path = self.config / "projects" / "demo" / "session-main.jsonl"
        whole = path.read_text(encoding="utf-8").rpartition("\n")[0]
        rows = [
            {"type": "user", "promptId": "p5", "timestamp": "2026-01-02T03:01:50Z",
             "message": {"content": [{"type": "tool_result", "tool_use_id": "t4", "content": "x"}]}},
            {"type": "assistant", "timestamp": "2026-01-02T03:01:52Z",
             "message": {"id": "m8", "model": "claude-opus-5-6", "stop_reason": "end_turn", "content": [],
                         "usage": {"input_tokens": 1, "output_tokens": 1}}},
        ]
        path.write_text("\n".join([whole, *map(json.dumps, rows), ""]), encoding="utf-8")
        self.now = parse_time("2026-01-02T03:01:53Z")
        self.sync()
        # The turn waits, although the file does not change again.
        self.assertNotIn("p5", self.turns())
        self.now += HOUR
        self.sync()
        self.assertIn("p5", self.turns())
        counted = Counter(s["spanId"] for s in self.backend.spans())
        self.assertEqual(max(counted.values()), 1)

    def turns(self):
        return {attributes(s)["stintd.turn.id"] for s in self.backend.spans() if s["name"].startswith("invoke_agent")}


class Delivery(SyncCase):
    def test_an_outage_loses_and_repeats_nothing(self):
        self.install()
        with mock.patch.object(store, "SPANS_PER_REQUEST", 5):
            self.backend.answers = [200, 503, 503]
            _, waiting, problems = self.sync()
        self.assertGreater(waiting, 0)
        self.assertEqual(len(problems), 2)
        # Too soon, so traces are not tried again.
        before = len(self.backend.traces)
        self.sync()
        self.assertEqual(len(self.backend.traces), before)
        self.now += HOUR
        self.assertEqual(self.sync(), (0, 0, []))
        ids = [s["spanId"] for s in self.backend.spans()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(self.backend.totals()[("stintd.tokens", "claude", "claude-opus-5-6", "output")], 155)
        self.assertEqual(self.backend.totals()[("stintd.tokens", "claude", "sdk", "claude-opus-5-6", "t3code", "output")], 4)

    def _queue(self, spans=1):
        saved = store.Store(self.state / "state.db", "host", self.now)
        self.addCleanup(saved.close)
        body = b'{"resourceSpans":[{"scopeSpans":[{"spans":[{"name":"made-up"}]}]}]}'
        saved.db.execute("INSERT INTO outbox (body, spans) VALUES (?, ?)", (body, spans))
        return saved

    def test_refused_data_is_dropped_and_reported(self):
        # A 400 is treated as bad data only after this address and format have worked.
        self.assertEqual(self.sync(metrics=False)[1], 0)
        saved = self._queue()
        self.backend.answers = [400]
        problems = sender.send_traces(saved, Address(f"{self.backend.url}/v1/traces"), lambda: self.now)
        self.assertEqual(saved.waiting_spans(), 0)
        self.assertIn("dropped", problems[0])

    def test_http_400_before_success_keeps_the_data(self):
        self.backend.answers = [400]
        _, waiting, problems = self.sync(metrics=False)
        self.assertGreater(waiting, 0)
        self.assertIn("will retry", problems[0])
        self.assertNotIn("dropped", problems[0])

    def test_wrong_address_or_password_keeps_the_data(self):
        for status in (401, 404, 302):
            with self.subTest(status=status):
                self.backend.answers = [status]
                self.now += HOUR
                self.assertGreater(self.sync(metrics=False)[1], 0)
        self.assertFalse([p for p in self.backend.paths if p.startswith("GET")])

    def test_one_bad_batch_does_not_block_the_rest(self):
        with mock.patch.object(store, "SPANS_PER_REQUEST", 5):
            self.backend.answers = [500]
            self.sync(metrics=False)
        self.now += HOUR
        real_post = sender.post
        bad = []

        def post(address, body):
            bad.append(body) if not bad and b"u-2026" in body else None
            if body in bad:
                raise sender.Unavailable("HTTP 500")
            return real_post(address, body)

        with mock.patch.object(sender, "post", post):
            for _ in range(3):
                waiting = self.sync(metrics=False)[1]
                self.now += HOUR
        self.assertTrue(0 < waiting <= 5)

    def test_backend_that_is_not_there(self):
        self.install()
        self.backend.close()
        _, waiting, problems = self.sync()
        self.assertGreater(waiting, 0)
        self.assertEqual(len(problems), 2)
        self.backend.close = lambda: None

    def test_a_full_queue_drops_the_oldest(self):
        with mock.patch.object(store, "SPANS_PER_REQUEST", 5), mock.patch.object(store, "MAX_OUTBOX_BYTES", 8000):
            new, waiting, _ = self.sync(traces=False)
        saved = store.Store(self.state / "state.db", "host", self.now)
        self.addCleanup(saved.close)
        self.assertGreater(saved.dropped_spans, 0)
        self.assertGreater(waiting, 0)
        self.assertEqual(saved.dropped_spans + waiting, new)

    def test_a_crash_while_saving_leaves_nothing_behind(self):
        with mock.patch.object(store.Store, "_queue", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.sync()
        new, waiting, problems = self.sync()
        self.assertEqual((new, waiting, problems), (len(self.backend.spans()), 0, []))

    def test_waits_grow_and_stop_growing(self):
        for attempts, longest in ((0, 5), (1, 10), (3, 40), (50, 300)):
            wait = sender.wait_ns(attempts) / 1e9
            self.assertTrue(longest / 2 <= wait <= longest)


class Metrics(SyncCase):
    def test_usage_before_installation_is_not_counted(self):
        self.sync()
        self.assertTrue(self.backend.traces)
        self.assertEqual(self.backend.metrics, [])

    def test_totals(self):
        self.install()
        self.sync()
        totals = self.backend.totals()
        self.assertEqual(totals[("stintd.tokens", "claude", "claude-opus-5-6", "input")], 130)
        self.assertEqual(totals[("stintd.tokens", "claude", "claude-opus-5-6", "cache_read")], 7300)
        self.assertEqual(totals[("stintd.tokens", "claude", "sdk", "claude-opus-5-6", "t3code", "input")], 8)
        self.assertEqual(totals[("stintd.tokens", "claude", "cli", "claude-sonnet-5-6", "input")], 4)
        self.assertEqual(totals[("stintd.tokens", "claude", "made-up-model", "output")], 3)
        self.assertNotIn(("stintd.cost.usd", "claude", "made-up-model"), totals)
        self.assertEqual(totals[("stintd.turns", "claude", "human", "completed")], 3)
        self.assertEqual(totals[("stintd.turns", "claude", "sdk", "t3code", "human", "completed")], 2)
        self.assertEqual(totals[("stintd.turns", "claude", "cli", "human", "completed")], 1)
        self.assertEqual(totals[("stintd.turns", "claude", "agent", "error")], 1)

    def test_a_new_series_starts_at_zero_until_accepted(self):
        self.install()
        self.backend.answers = [503]
        self.sync(traces=False)
        self.sync(traces=False)
        self.sync(traces=False)

        def values(request):
            metrics = self.backend.metrics[request]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
            tokens = next(m for m in metrics if m["name"] == "stintd.tokens")
            return Counter(p["asInt"] == "0" for p in tokens["sum"]["dataPoints"])

        self.assertEqual(values(0)[True], values(0)[False])
        self.assertEqual(values(1)[True], 0)


class Safety(SyncCase):
    def test_only_the_user_can_read_the_state(self):
        self.sync()
        self.assertEqual(stat.S_IMODE((self.state / "state.db").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)

    def test_two_copies_cannot_run(self):
        with only_one(self.state), self.assertRaises(RuntimeError):
            self.sync()

    def test_a_newer_database_is_left_alone(self):
        self.install()
        db = sqlite3.connect(self.state / "state.db")
        db.execute("PRAGMA user_version = 99")
        db.close()
        with self.assertRaises(ValueError):
            self.sync()

    def test_addresses(self):
        for good in ("http://localhost:4318/v1/traces", "https://example.com/x"):
            self.assertEqual(sender.check_url(good), good)
        for bad in ("", "localhost:4318", "http://a b/", "http://user:hunter2@host/", "file:///etc/passwd", "http://", "http://host:port/"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sender.check_url(bad)

    def test_an_address_is_required(self):
        with mock.patch("sys.stderr"), mock.patch.dict("os.environ", XDG_CONFIG_HOME=str(self.state)):
            self.assertEqual(cli.main(["sync"]), 2)


class NewCounters(unittest.TestCase):
    """Prometheus refuses a whole request when one sample is older than the last one."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = store.Store(Path(temp.name) / "state.db", "host", BEFORE)
        self.addCleanup(self.store.close)
        self.backend = Backend()
        self.addCleanup(self.backend.close)
        self.now = AFTER

    def count(self, model):
        self.store.db.execute(
            "INSERT INTO counters (name, labels, start_ns, value) VALUES ('stintd.tokens', ?, ?, 5)",
            (json.dumps({"model": model}), self.now - store.SECOND))

    def send(self):
        """Send, and return the problems and the last request as {model: [(time, value)]}."""
        problems = sender.send_metrics(self.store, Address(f"{self.backend.url}/v1/metrics"), lambda: self.now)
        points = {}
        for request in self.backend.metrics[-1:]:
            for point in request["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["sum"]["dataPoints"]:
                model = next(a["value"]["stringValue"] for a in point["attributes"] if a["key"] == "model")
                points.setdefault(model, []).append((int(point["timeUnixNano"]) - AFTER, int(point["asInt"])))
        return problems, points

    def test_the_zero_is_never_older_than_the_last_send(self):
        self.count("a")
        self.assertEqual(self.send(), ([], {"a": [(-store.SECOND, 0), (0, 5)]}))
        self.now += store.SECOND // 2
        self.count("b")
        half = store.SECOND // 2
        self.assertEqual(self.send(), ([], {"a": [(half, 5)], "b": [(1_000_000, 0), (half, 5)]}))

    def test_a_lost_answer_does_not_block_metrics_for_ever(self):
        self.count("a")
        self.backend.answers = [400]
        self.assertEqual(self.send(), ([], {"a": [(0, 5)]}))
        self.assertEqual(self.send(), ([], {"a": [(0, 5)]}))

    def test_the_reason_is_shown(self):
        self.count("a")
        for reason, shown in ((b"out of order sample\n", ": out of order sample"), (b"<html>", ""), (b"a\x1bb", ": a b"),
                              (b"x" * 999, ": " + "x" * 200)):
            self.backend.answers, self.backend.reason = [400, 400], reason
            self.assertEqual(self.send()[0], [f"metrics: will retry: HTTP 400 Bad Request{shown}"])


if __name__ == "__main__":
    unittest.main()
