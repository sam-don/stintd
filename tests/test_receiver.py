"""The OTLP receiver and the rule that every request counts once. All payloads are made up."""

import contextlib
import gzip
import http.client
import io
import json
import os
import select
import socket
import tempfile
import threading
import time
import tracemalloc
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
import otlp_payloads as made
from otlp_payloads import NOON, SECOND, agent, chat, histogram, log, logs, metrics, span, to_json, to_protobuf, traces
from stintd import cli, doctor, history, init, inputs, receiver, service, settings, store, sync
from stintd.claude_transcript import Claude
from stintd.events import ModelCall, Tokens, Turn
from stintd.otlp_source import KEEP_NS, OtlpSource, spool_dir
from stintd.settings import Settings
from stintd.watcher import Watcher
from stintd.wire import fields, message, whole

PROTOBUF, JSON = "application/x-protobuf", "application/json"
TRACES = traces(chat(2, 1), agent(1))
TOKEN = "made-up-token-of-a-test"


class Locked(BaseHTTPRequestHandler):
    """Another program that wants a login."""

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(401)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"log in first")

    def log_message(self, *args):
        pass


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class HomeCase(unittest.TestCase):
    """An empty home with settings of its own."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        names = {"HOME": "home", "XDG_CONFIG_HOME": "config", "XDG_STATE_HOME": "state", "XDG_DATA_HOME": "data"}
        patch = mock.patch.dict(os.environ, {key: str(self.home / name) for key, name in names.items()})
        patch.start()
        self.addCleanup(patch.stop)
        self.settings = Settings()
        self.directory = sync.state_dir()
        self.port = free_port()

    def configure(self, **data):
        self.settings.directory.mkdir(parents=True, exist_ok=True)
        (self.settings.directory / "config.json").write_text(json.dumps(
            {"otlp_receiver": True, "otlp_receiver_port": self.port, **data}))

    def post(self, body, path="/v1/traces", kind=JSON, method="POST", host="127.0.0.1", **headers):
        if isinstance(body, dict):
            body = to_json(body) if kind == JSON else to_protobuf(body)
        connection = http.client.HTTPConnection(host, self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.request(method, path, body, {"Content-Type": kind, **{k.replace("_", "-"): v for k, v in headers.items()}})
        response = connection.getresponse()
        return response.status, response.read()

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()


class Http(HomeCase):
    def setUp(self):
        super().setUp()
        self.configure()
        self.logged = []
        self.receiver = receiver.Receiver(self.logged.append)
        self.addCleanup(self.receiver.stop)
        self.assertIsNone(self.receiver.configure(self.settings.load()))
        self.source = OtlpSource()

    def events(self):
        return [event for path in self.source.find() for event in self.source.read(path).events()]

    def refused(self, status, body=b"{}", **options):
        answer = self.post(body, **options)
        self.assertEqual(answer[0], status, answer)
        self.assertEqual(self.source.find(), [])
        return answer[1]

    def test_json_and_protobuf_with_and_without_gzip(self):
        for kind, body, empty in ((JSON, to_json(TRACES), b"{}"), (PROTOBUF, to_protobuf(TRACES), b"")):
            for packed in (False, True):
                with self.subTest(kind=kind, gzip=packed):
                    headers = {"Content_Encoding": "gzip"} if packed else {}
                    self.assertEqual(self.post(gzip.compress(body) if packed else body, kind=kind, **headers), (200, empty))
                    self.assertEqual([e.type for e in self.events()], ["turn", "model_call"])
                    self.source.find()[0].unlink()

    def test_saved_before_it_answers(self):
        self.assertEqual(self.post(TRACES)[0], 200)
        self.assertEqual(len(self.events()), 2)

    def test_chunks(self):
        body = to_json(TRACES)
        chunks = [body[i : i + 100] for i in range(0, len(body), 100)]
        self.assertEqual(self.post(iter(chunks)), (200, b"{}"))
        self.assertEqual(len(self.events()), 2)

    def test_one_connection_for_many_requests(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        for number in range(1, 4):
            connection.request("POST", "/v1/traces", to_json(traces(chat(number))), {"Content-Type": JSON})
            self.assertEqual(connection.getresponse().read(), b"{}")
        self.assertEqual(len(self.events()), 3)

    def test_ipv6(self):
        try:
            socket.create_server(("::1", 0), family=socket.AF_INET6).close()
        except OSError:
            self.skipTest("there is no IPv6")
        self.assertEqual(self.post(TRACES, host="::1"), (200, b"{}"))
        self.assertEqual(len(self.events()), 2)

    def network_address(self):
        """An address of this computer that others can use."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            try:
                # Sends nothing. It only chooses an address.
                probe.connect(("192.0.2.1", 9))
            except OSError:
                self.skipTest("there is no network")
            address = probe.getsockname()[0]
        if settings.is_loopback(address):
            self.skipTest("there is no network")
        return address

    def test_an_address_of_this_computer_on_the_network_is_not_open(self):
        address = self.network_address()
        # Another server can be reached there, so it is not the network that refuses.
        with socket.create_server((address, 0)) as other:
            socket.create_connection(other.getsockname(), timeout=2).close()
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection((address, self.port), timeout=2).close()

    def test_senders_with_another_address_are_refused(self):
        # Even if it did listen on the network. Such a connection comes from the network address itself.
        address = self.network_address()
        self.receiver.stop()
        with mock.patch.object(receiver, "ADDRESSES", ((socket.AF_INET, address),)):
            self.assertIsNone(self.receiver.configure(self.settings.load()))
        with self.assertRaises((ConnectionError, http.client.HTTPException)):
            self.post(TRACES, host=address, Host="localhost")
        with mock.patch.object(receiver._Server, "verify_request", return_value=True):
            self.assertIn(b"only programs on this computer", self.refused(403, TRACES, host=address, Host="localhost"))

    def test_web_pages_are_refused(self):
        self.refused(403, Origin="http://localhost:3000")
        for host in ("evil.example", "evil.example:4319", "", "127.0.0.1.evil.example", "192.0.2.1"):
            with self.subTest(host=host):
                self.refused(403, Host=host)
        for kind in ("text/plain", "application/x-www-form-urlencoded", ""):
            self.refused(415, kind=kind)
        for host in ("localhost", f"localhost:{self.port}", f"[::1]:{self.port}", "127.0.0.1"):
            self.assertEqual(self.post(b"{}", Host=host)[0], 200, host)

    def test_only_the_three_paths_and_only_post(self):
        self.refused(404, path="/v1/profiles")
        self.refused(404, path="/")
        for method in ("GET", "PUT", "OPTIONS", "DELETE"):
            self.assertEqual(self.post(b"", method=method)[0], 501)
        for path in ("/v1/logs", "/v1/metrics", "/v1/traces/"):
            self.assertEqual(self.post(b"{}", path=path)[0], 200)

    def test_too_large(self):
        with mock.patch.object(receiver, "MAX_BODY", 1000):
            self.refused(413, b"x" * 1001)
            self.refused(413, iter([b"x" * 600] * 2))
            # Small as sent, large when decompressed.
            self.refused(413, gzip.compress(b" " * 100_000), Content_Encoding="gzip")
            self.assertEqual(self.post(b"{}" + b" " * 998)[0], 200)
            self.assertEqual(self.post(gzip.compress(b"{}" + b" " * 998), Content_Encoding="gzip")[0], 200)

    def test_a_refused_body_is_not_taken_for_the_next_request(self):
        inner = to_json(TRACES)
        hidden = b"POST /v1/traces HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%b" % (len(inner), inner)
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as raw:
            raw.sendall(b"POST /v1/traces HTTP/1.1\r\nHost: localhost\r\nContent-Type: text/plain\r\n"
                        b"Content-Length: %d\r\n\r\n%b" % (len(hidden), hidden))
            answer = b""
            with contextlib.suppress(ConnectionError):
                while data := raw.recv(1000):
                    answer += data
        self.assertEqual(answer.count(b"HTTP/1.1 "), 1)
        self.assertEqual(self.source.find(), [])

    def test_without_a_length(self):
        for header in (b"", b"Content-Length: x\r\n", b"Content-Length: -1\r\n"):
            with self.subTest(header=header), socket.create_connection(("127.0.0.1", self.port), timeout=10) as raw:
                raw.sendall(b"POST /v1/traces HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n" + header + b"\r\n")
                self.assertIn(b" 411 ", raw.recv(1000))

    def test_a_length_that_is_a_lie_is_not_read(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as raw:
            raw.sendall(b"POST /v1/traces HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                        b"Content-Length: 99999999999\r\n\r\n")
            self.assertIn(b" 413 ", raw.recv(1000))

    def test_damaged(self):
        for body, options in (
            (b"nope", {}), (b"nope", {"kind": PROTOBUF}), (b"[" * 100_000, {}),
            (b"nope", {"Content_Encoding": "gzip"}), (gzip.compress(b"{}")[:-4], {"Content_Encoding": "gzip"}),
            (gzip.compress(b"") * 100, {"Content_Encoding": "gzip"}),
        ):
            with self.subTest(body=body[:20], **options):
                self.refused(400, body, **options)
        self.refused(415, Content_Encoding="br")
        # It still works afterwards.
        self.assertEqual(self.post(TRACES)[0], 200)

    def test_damaged_chunks(self):
        for body in (b"zz\r\n{}\r\n0\r\n\r\n", b"-2\r\n{}\r\n0\r\n\r\n", b"2\r\n{}xx0\r\n\r\n", b"\r\n"):
            with self.subTest(body=body), socket.create_connection(("127.0.0.1", self.port), timeout=10) as raw:
                raw.sendall(b"POST /v1/traces HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                            b"Transfer-Encoding: chunked\r\n\r\n" + body)
                self.assertIn(b" 400 ", raw.recv(1000))

    def test_errors_are_protobuf_for_protobuf(self):
        body = self.refused(400, b"nope", kind=PROTOBUF)
        self.assertEqual(message(fields(body), 2), b"damaged protobuf data")

    def test_a_silent_sender_is_let_go(self):
        with mock.patch.object(receiver._Handler, "timeout", 0.2), \
                socket.create_connection(("127.0.0.1", self.port), timeout=10) as raw:
            raw.sendall(b"POST /v1/traces HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: 9\r\n\r\n{")
            self.assertEqual(raw.recv(1000), b"")

    def test_connections_are_limited(self):
        stalled = [self.stall(b"POST /v1/traces HT") for _ in range(32)]
        for _ in range(3):
            with self.assertRaises((ConnectionError, http.client.HTTPException)):
                self.post(b"{}")
        stalled.pop().close()
        self.wait_for(200)

    def stall(self, data):
        """A connection that sends this and then nothing."""
        raw = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.addCleanup(raw.close)
        raw.sendall(data)
        return raw

    def wait_for(self, status, body=b"{}"):
        """The receiver takes a moment to notice what other connections did."""
        until = time.monotonic() + 5
        while True:
            with contextlib.suppress(ConnectionError, http.client.HTTPException):
                if self.post(body)[0] == status:
                    return
            self.assertLess(time.monotonic(), until, status)
            time.sleep(0.01)

    def test_unfinished_large_requests_are_limited_together(self):
        size = 8 * 1024 * 1024
        head = b"POST /v1/traces HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % size
        # All but the last byte of four full bodies.
        raws = [self.stall(head + b" " * (size - 1)) for _ in range(4)]
        # Not by asking, because a request that asks takes room itself.
        until = time.monotonic() + 5
        while self.receiver.room.held < 4 * (size - 1):
            self.assertLess(time.monotonic(), until)
            time.sleep(0.01)
        self.assertEqual(self.post(b"{}   ")[0], 503)
        # Those four were not refused.
        self.assertEqual(select.select(raws, [], [], 0)[0], [])
        raws.pop().close()
        self.wait_for(200, b"{}   ")
        for raw in raws:
            raw.close()
        # Everything was given back, also by the requests that were refused and those that were not finished.
        self.wait_for(200, b"{}" + b" " * (size - 2))
        self.assertEqual(self.receiver.room.held, 0)

    def test_a_stalled_large_request_does_not_stop_the_others(self):
        self.stall(b"POST /v1/traces HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                   b"Content-Length: 8388608\r\n\r\n" + b" " * 1_000_000)
        began = time.monotonic()
        self.assertEqual(self.post(TRACES)[0], 200)
        self.assertLess(time.monotonic() - began, 5)

    def test_many_requests_do_not_fill_the_memory_when_decompressed(self):
        size = 8 * 1024 * 1024
        body = gzip.compress(b"{}" + b" " * (size - 2))
        answers = []
        threads = [threading.Thread(target=lambda: answers.append(self.post(body, Content_Encoding="gzip")[0])) for _ in range(16)]
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(answers, [200] * 16)
        self.assertLess(tracemalloc.get_traced_memory()[1], 5 * size)

    def test_an_agent_that_is_counted_from_its_files_is_told(self):
        status, body = self.post(traces(span(1, name="claude_code.llm_request", input_tokens=1, output_tokens=1), service="claude-code"))
        partial = json.loads(body)["partialSuccess"]
        self.assertEqual((status, partial["rejectedSpans"], self.source.find()), (200, "1", []))
        self.assertIn("stintd config input set claude traces", partial["errorMessage"])
        status, body = self.post(traces(chat(1), service="claude"), kind=PROTOBUF)
        partial = fields(message(fields(body), 1))
        self.assertEqual((whole(partial, 1), b"claude is counted from its files" in message(partial, 2)), (1, True))

    def test_no_room_and_no_disk(self):
        with mock.patch.object(self.receiver.spool, "limit", 10):
            self.refused(503, TRACES)
        with mock.patch("stintd.otlp_source._append", side_effect=OSError(28, "No space left on device")):
            self.assertIn(b"No space left", self.refused(503, TRACES))

    def test_without_a_token_nothing_is_asked(self):
        for headers in ({}, {"Authorization": "Bearer anything"}, {"Authorization": "Basic b3RoZXI6bWFkZS11cA=="}):
            self.assertEqual(self.post(TRACES, **headers), (200, b"{}"), headers)

    def test_with_a_token_only_those_who_send_it(self):
        self.settings.set_receiver_token(TOKEN)
        self.assertIsNone(self.receiver.configure(self.settings.load()))
        for given in (None, "", TOKEN, "Bearer", "Bearer ", f"Basic {TOKEN}", f"Bearer {TOKEN}x", f"Bearer {TOKEN[:-1]}",
                      f"Bearer {TOKEN.upper()}", "Bearer t\u00f6ken", f"Bearer {settings.receiver_hash(TOKEN)}"):
            for kind, path in ((JSON, "/v1/traces"), (PROTOBUF, "/v1/traces"), (JSON, "/v1/logs"), (JSON, "/v1/metrics")):
                with self.subTest(given=given, kind=kind, path=path):
                    headers = {} if given is None else {"Authorization": given}
                    answer = self.refused(401, TRACES, kind=kind, path=path, **headers)
                    self.assertIn(b"Authorization: Bearer", answer)
                    self.assertNotIn(TOKEN.encode(), answer)
        for scheme in ("Bearer", "bearer"):
            self.assertEqual(self.post(TRACES, Authorization=f"{scheme} {TOKEN}"), (200, b"{}"))
            self.assertEqual(len(self.events()), 2)
            self.source.find()[0].unlink()
        # Not in what was saved, and not in what was logged.
        self.assertEqual(self.post(TRACES, Authorization=f"Bearer {TOKEN}")[0], 200)
        self.assertNotIn(TOKEN, "".join(path.read_text() for path in self.source.find()) + "".join(self.logged))

    def test_a_missing_token_is_refused_before_the_body_is_read(self):
        self.settings.set_receiver_token(TOKEN)
        self.receiver.configure(self.settings.load())
        for given in ("", "Authorization: Bearer made-up-wrong-token\r\n"):
            # Larger than allowed, announced and not sent, and in chunks that do not come.
            for body in (f"Content-Length: {receiver.MAX_BODY + 1}", "Content-Length: 1000", "Transfer-Encoding: chunked"):
                with self.subTest(given=given, body=body):
                    raw = self.stall(f"POST /v1/traces HTTP/1.1\r\nHost: localhost\r\nContent-Type: {JSON}\r\n"
                                     f"{given}{body}\r\n\r\n".encode())
                    # Well before the receiver gives up on a silent sender.
                    raw.settimeout(receiver.TIMEOUT_SECONDS / 4)
                    answer = http.client.HTTPResponse(raw)
                    answer.begin()
                    self.assertEqual((answer.status, answer.headers["Connection"]), (401, "close"))
                    answer.read()
                    self.assertEqual(raw.recv(1), b"")
                    self.assertEqual(self.receiver.room.held, 0)
        self.assertEqual(self.source.find(), [])

    def test_only_one_plain_authorization_header(self):
        def send(*values):
            headers = b"".join(b"Authorization: " + value + b"\r\n" for value in values)
            raw = self.stall(b"POST /v1/traces HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                             b"Content-Length: 2\r\n" + headers + b"\r\n{}")
            answer = http.client.HTTPResponse(raw)
            answer.begin()
            answer.read()
            return answer.status

        self.settings.set_receiver_token(TOKEN)
        self.receiver.configure(self.settings.load())
        right = f"Bearer {TOKEN}".encode()
        for values, status in (
            ((right,), 200), ((right + b" \t",), 200), ((b"Bearer  " + TOKEN.encode(),), 200),
            ((right, right), 401), ((right, b"Bearer other"), 401), ((b"Bearer other", right), 401),
            ((right + b"\xa0",), 401), ((b"Bearer \xa0" + TOKEN.encode(),), 401), ((right + b"\x1f",), 401),
        ):
            with self.subTest(values=values):
                self.assertEqual(send(*values), status)
        # Even if the saved hash is that of nothing.
        (self.settings.directory / "credentials.json").write_text(
            json.dumps({"otlp_receiver": {"token_sha256": settings.receiver_hash("")}}))
        self.receiver.configure(self.settings.load())
        for value in (b"Bearer", b"Bearer ", b"Bearer \t"):
            with self.subTest(value=value):
                self.assertEqual(send(value), 401)

    def test_a_refusal_says_what_is_missing(self):
        self.settings.set_receiver_token(TOKEN)
        self.receiver.configure(self.settings.load())
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("POST", "/v1/traces", to_json(TRACES), {"Content-Type": JSON})
        response = connection.getresponse()
        self.assertEqual((response.status, response.headers["WWW-Authenticate"]), (401, "Bearer"))

    def test_a_new_token_applies_to_open_connections(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)

        def send(**headers):
            connection.request("POST", "/v1/traces", to_json(TRACES), {"Content-Type": JSON, **headers})
            response = connection.getresponse()
            response.read()
            return response.status

        self.assertEqual(send(), 200)
        self.settings.set_receiver_token(TOKEN)
        self.receiver.configure(self.settings.load())
        self.assertEqual(send(), 401)
        self.assertEqual(send(Authorization=f"Bearer {TOKEN}"), 200)
        self.settings.set_receiver_token(None)
        self.receiver.configure(self.settings.load())
        self.assertEqual(send(), 200)

    def test_changing_the_settings(self):
        old, self.port = self.port, free_port()
        self.configure()
        self.assertIsNone(self.receiver.configure(self.settings.load()))
        self.assertEqual(self.post(TRACES)[0], 200)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", old), timeout=2).close()
        self.configure(otlp_receiver=False)
        self.assertIsNone(self.receiver.configure(self.settings.load()))
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=2).close()

    def test_a_stricter_content_mode_applies_to_what_was_saved(self):
        text = json.dumps([{"role": "user", "parts": [{"type": "text", "content": "the prompt"}]}])
        payload = traces(agent(1, gen_ai__input__messages=text))
        self.configure(content="full")
        self.receiver.configure(self.settings.load())
        self.post(payload)
        self.assertIn(b"the prompt", self.source.find()[0].read_bytes())
        self.configure()
        self.receiver.configure(self.settings.load())
        self.post(payload)
        self.assertNotIn(b"the prompt", self.source.find()[0].read_bytes())

    def test_no_other_program_may_answer_for_localhost(self):
        if len(self.receiver.servers) < 2:
            self.skipTest("there is no IPv6")
        with socket.create_server(("::1", 0), family=socket.AF_INET6) as other:
            self.port = other.getsockname()[1]
            self.configure()
            self.assertIn(f"port {self.port}", self.receiver.configure(self.settings.load()))
            self.assertEqual(self.receiver.servers, [])

    def test_a_port_in_use_is_a_problem_and_not_the_end(self):
        with socket.create_server(("127.0.0.1", 0)) as other:
            self.port = other.getsockname()[1]
            self.configure()
            self.assertIn(f"port {self.port}", self.receiver.configure(self.settings.load()))
            self.assertEqual(self.receiver.servers, [])
        self.assertIsNone(self.receiver.configure(self.settings.load()))
        self.assertEqual(self.post(TRACES)[0], 200)


CLAUDE_SESSION = "11111111-1111-4111-8111-111111111111"


class ServiceCase(HomeCase):
    """A service that receives, with a clock of its own."""

    def setUp(self):
        super().setUp()
        self.now = NOON
        self.project = self.home / "home" / ".claude" / "projects" / "demo"
        self.project.mkdir(parents=True)
        self.logged = []

    def start(self):
        opened = sync.open_store(self.directory, self.now)
        watcher = Watcher()
        self.receiver = receiver.Receiver(self.logged.append, clock=lambda: self.now)
        made_service = service.Service(None, self.settings, opened, watcher, clock=lambda: self.now,
                                       log=self.logged.append, receiver=self.receiver)
        made_service.collector.origins = lambda sources: {}
        self.stop = contextlib.ExitStack()
        self.stop.callback(opened.close)
        self.stop.callback(watcher.close)
        self.stop.callback(self.receiver.stop)
        self.addCleanup(self.stop.close)
        self.service = made_service
        for source in made_service.sources:
            if source.id == "otlp":
                source.clock = lambda: self.now
        self.look()
        return made_service

    def look(self):
        self.service.look_at = 0
        self.service.work()

    def tokens(self):
        """What the counters, the days, and the local history each say."""
        counted = sum(c.value for c in self.service.store.counters() if c.name == "stintd.tokens")
        calls = self.service.store.db.execute("SELECT count(*) FROM model_calls").fetchone()[0]
        days = self.days()
        # Each day, and not only today, because midnight can be anywhere in between.
        self.assertEqual(days, self.days_in_history())
        self.assertEqual(sum(days.values()), counted)
        return calls, counted

    def days(self):
        """The saved totals, as {day: tokens}."""
        return dict(self.service.store.db.execute("SELECT day, sum(tokens) FROM days GROUP BY day HAVING sum(tokens)"))

    def in_history(self):
        return sum(self.days_in_history().values())

    def days_in_history(self):
        with history.open_history([Claude(self.home / "home" / ".claude"), OtlpSource(clock=lambda: self.now)], self.now, self.directory) as report:
            rows = history.usage_rows(report, history.parse_range(), ["day"])
        days = {row["day"]: row["tokens"]["input"] + row["tokens"]["output"] for row in rows}
        return {day: tokens for day, tokens in days.items() if tokens}


class Once(ServiceCase):
    """The same requests from files and from telemetry must count once."""

    def in_file(self, number, at):
        """What Claude Code writes itself about one request, at a number of seconds after NOON."""
        when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOON // SECOND + at))
        with (self.project / f"{CLAUDE_SESSION}.jsonl").open("a") as handle:
            handle.write(json.dumps({
                "type": "assistant", "sessionId": CLAUDE_SESSION, "timestamp": when,
                "message": {"id": f"msg_{number}", "model": "claude-opus-5-6", "stop_reason": "end_turn", "content": [],
                            "usage": {"input_tokens": 100, "output_tokens": 20}},
            }) + "\n")

    def exported(self, number, at, took=0):
        """The same request, as it sends it in a span and in a log record."""
        used = {"model": "claude-opus-5-6", "input_tokens": 100, "output_tokens": 20, "session__id": CLAUDE_SESSION}
        self.post(traces(span(1, name="claude_code.llm_request", trace=number, start=at - took, end=at, **used), service="claude-code"))
        self.post(logs(log("api_request", at, body="claude_code.api_request", **used), service="claude-code"), "/v1/logs")

    def request(self, number, at, took=0):
        self.now = NOON + (at + 1) * SECOND
        self.in_file(number, at)
        self.exported(number, at, took)
        self.look()

    def test_files_count_by_default(self):
        self.configure()
        self.start()
        for number in range(1, 4):
            self.request(number, number * 10)
        self.assertEqual(self.tokens(), (3, 360))

    def test_one_signal_counts_when_chosen(self):
        for signal in ("traces", "logs"):
            with self.subTest(signal):
                self.setUp()
                self.configure(inputs={"claude": signal})
                self.start()
                for number in range(1, 4):
                    self.request(number, number * 10)
                self.assertEqual(self.tokens(), (3, 360))

    def test_changing_the_input_counts_everything_once(self):
        self.configure()
        self.start()
        self.request(1, 10)
        for number, chosen in ((2, "traces"), (3, "logs"), (4, "files"), (5, "traces")):
            self.now = NOON + (number * 10 - 5) * SECOND
            self.configure(inputs={"claude": chosen})
            self.service.load_settings()
            self.request(number, number * 10)
            self.look()
            self.assertEqual(self.tokens(), (number, 120 * number), chosen)
        # A new service, and reading every file again, change nothing.
        self.stop.close()
        self.start()
        self.service.store.db.execute("DELETE FROM files")
        self.look()
        self.assertEqual(self.tokens(), (5, 600))

    def test_metrics_in_requests_of_their_own_count_once(self):
        self.configure(inputs={"my-agent": "metrics"})
        self.start()
        asked, answered = (histogram("gen_ai.client.token.usage", total, start=1, end=61, gen_ai__token__type=kind)
                           for kind, total in (("input", 300), ("output", 60)))
        self.now += 62 * SECOND
        # The service looks after each of them.
        for items in ((asked,), (answered,), (asked, answered), (asked,)):
            self.post(metrics(*items), "/v1/metrics")
            self.look()
        self.assertEqual(self.tokens(), (1, 360))
        self.now += 700 * SECOND
        self.look()
        self.assertEqual(self.tokens(), (1, 360))

    def test_a_request_during_the_change_is_never_counted_twice(self):
        self.configure()
        self.start()
        self.now = NOON + 15 * SECOND
        self.configure(inputs={"claude": "traces"})
        self.service.load_settings()
        self.request(1, 20, took=10)
        # Neither input can be sure of it, so it is left out.
        self.assertEqual(self.tokens(), (0, 0))
        self.request(2, 30)
        self.assertEqual(self.tokens(), (1, 120))

    def test_turning_the_receiver_off_goes_back_to_files(self):
        self.configure(inputs={"claude": "traces"})
        self.start()
        self.request(1, 10)
        self.now = NOON + 15 * SECOND
        self.configure(inputs={"claude": "traces"}, otlp_receiver=False)
        self.service.load_settings()
        self.now = NOON + 21 * SECOND
        self.in_file(2, 20)
        self.look()
        self.assertEqual(self.tokens(), (2, 240))

    def test_an_agent_can_be_left_out(self):
        self.configure(inputs={"my-agent": "off"})
        self.start()
        _, body = self.post(TRACES)
        self.look()
        self.assertIn(b"my-agent is not counted", body)
        self.assertEqual(self.service.store.db.execute("SELECT count(*) FROM model_calls").fetchone()[0], 0)

    def test_history_without_the_service_agrees(self):
        self.configure(inputs={"claude": "traces"})
        self.start()
        self.request(1, 10)
        # Received, but the service stopped before it looked.
        self.now = NOON + 21 * SECOND
        self.in_file(2, 20)
        self.exported(2, 20)
        self.stop.close()
        self.assertEqual(self.in_history(), 240)


class Whole(ServiceCase):
    """From a request over HTTP to the local history and the backends."""

    def test_it_reaches_the_queue_and_the_history(self):
        self.configure()
        self.start()
        self.now += 5 * SECOND
        self.post(TRACES)
        changed, _, _ = select.select([self.service.watcher], [], [], 10)
        self.assertTrue(changed)
        self.service.file_events()
        self.now += 60 * SECOND
        self.service.work()
        self.service.work()
        groups = [group for body, in self.service.store.db.execute("SELECT body FROM outbox")
                  for group in json.loads(body)["resourceSpans"]]
        plain = lambda items: {item["key"]: item["value"].get("stringValue") for item in items}
        self.assertEqual({plain(group["resource"]["attributes"])["service.name"] for group in groups}, {"my-agent"})
        sent = {item["name"].partition(" ")[0]: plain(item["attributes"])
                for group in groups for scope in group["scopeSpans"] for item in scope["spans"]}
        self.assertEqual({name: found["gen_ai.conversation.id"] for name, found in sent.items()},
                         {"invoke_agent": "talk-1", "chat": "talk-1"})
        self.assertNotIn("gen_ai.response.id", sent["chat"])
        names = {(c.name, c.labels["agent"]) for c in self.service.store.counters()}
        self.assertEqual(names, {("stintd.tokens", "my-agent"), ("stintd.turns", "my-agent")})
        code, out, _ = self.cli("usage", "--since", "2026-01-01", "--json")
        self.assertEqual(code, 0)
        self.assertIn("my-agent", out)

    def test_ids_that_stintd_made_are_not_sent_as_the_agents(self):
        self.configure()
        self.start()
        self.now += 5 * SECOND
        self.post(traces(chat(1)))
        self.look()
        body = json.loads(self.service.store.db.execute("SELECT body FROM outbox").fetchone()[0])
        sent = {a["key"] for a in body["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]}
        self.assertFalse({"gen_ai.conversation.id", "gen_ai.response.id"} & sent)

    def test_old_files_are_removed_once_saved(self):
        self.configure()
        self.start()
        self.now += 5 * SECOND
        self.post(TRACES)
        path, = OtlpSource().find()
        os.utime(path, ns=(self.now, self.now))
        self.service.sources[-1].clock = lambda: self.now
        self.look()
        self.assertTrue(path.exists())
        self.now += KEEP_NS + SECOND
        self.look()
        self.look()
        self.assertFalse(path.exists())
        self.assertEqual(self.service.store.db.execute("SELECT count(*) FROM files").fetchone()[0], 0)
        self.assertEqual(self.service.store.db.execute("SELECT count(*) FROM model_calls").fetchone()[0], 1)

    def test_a_port_in_use_is_tried_again(self):
        with socket.create_server(("127.0.0.1", self.port)):
            self.configure()
            self.start()
            self.assertTrue(any("cannot receive on port" in line for line in self.logged))
        self.look()
        self.assertIn("otlp receiver: working again", self.logged)
        self.assertEqual(self.post(TRACES)[0], 200)

    def test_off_by_default(self):
        self.settings.directory.mkdir(parents=True)
        self.start()
        self.assertEqual(self.receiver.servers, [])
        self.assertFalse(spool_dir().exists())
        self.assertNotIn("otlp", [s.id for s in self.service.sources])
        self.assertNotIn("otlp receiver", self.cli("doctor")[1])
        self.assertNotIn("otlp", self.cli("config")[1])


class Token(ServiceCase):
    """The token is in no file, no output, and nothing that is sent."""

    def test_a_running_service_notices_it(self):
        self.configure()
        self.start()
        self.assertEqual(self.post(TRACES)[0], 200)
        self.assertEqual(self.cli("config", "otlp-receiver", "token", "set")[0], 0)
        self.look()
        self.assertEqual(self.post(TRACES)[0], 401)
        # A damaged file does not open the receiver.
        (self.settings.directory / "credentials.json").write_text('{"otlp_receiver": {}}')
        self.look()
        self.assertEqual(self.post(TRACES)[0], 401)
        self.assertEqual(self.cli("config", "otlp-receiver", "token", "clear")[0], 0)
        self.look()
        self.assertEqual(self.post(TRACES)[0], 200)

    def test_it_stays_secret(self):
        self.configure(content="full")
        _, out, error = self.cli("config", "otlp-receiver", "token", "set")
        token = out.strip()
        self.assertNotIn(token, error)
        self.start()
        self.assertEqual(self.post(TRACES, Authorization=f"Bearer {token}")[0], 200)
        # An agent may run the command itself, or set the variable, and its telemetry has the text.
        words = f"{token} OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer%20{token}"
        prompt = json.dumps([{"role": "user", "parts": [{"type": "text", "content": words}]}])
        private = traces(agent(3, gen_ai__input__messages=prompt))
        self.assertEqual(self.post(private, Authorization=f"Bearer {token}")[0], 200)
        spooled = "".join(path.read_text() for path in OtlpSource().find())
        self.assertIn("[REDACTED] OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer%20[REDACTED]", spooled)
        self.look()
        shown = [*self.cli("config"), *self.cli("config", "set", "otlp-receiver", "on"), *self.cli("usage", "--json"),
                 repr(self.settings.load()), *self.logged]
        with sync.only_one(self.directory):
            shown += [*self.cli("doctor"), *self.cli("doctor", "--json")]
        self.assertIn("works with a token", shown[-5])
        for text in shown:
            self.assertNotIn(token, str(text))
        files = [path for path in self.home.rglob("*") if path.is_file()]
        self.assertTrue({"credentials.json", "config.json", "state.db"} <= {path.name for path in files})
        for path in files:
            self.assertNotIn(token.encode(), path.read_bytes(), path)


class Halves(ServiceCase):
    """Input and output of one period, sent apart."""

    ASKED, ANSWERED = (histogram("gen_ai.client.token.usage", total, count=calls, start=1, end=61, gen_ai__token__type=kind)
                       for kind, total, calls in (("input", 111, 2), ("output", 60, 3)))

    def setUp(self):
        super().setUp()
        self.configure(inputs={"my-agent": "metrics"})
        self.start()

    def send(self, *items, wait=0):
        self.now += wait * SECOND
        self.assertEqual(self.post(metrics(*items), "/v1/metrics")[0], 200)
        for path in OtlpSource().find():
            os.utime(path, ns=(self.now, self.now))

    def later(self, seconds):
        self.now += seconds * SECOND
        self.look()

    def saved(self):
        return [tuple(row) for row in self.service.store.db.execute("SELECT input, output, calls FROM model_calls")]

    def exported(self):
        """The spans for a backend, as {id: (input, output, calls)}."""
        found = {}
        for body, in self.service.store.db.execute("SELECT body FROM outbox"):
            for item in json.loads(body)["resourceSpans"][0]["scopeSpans"][0]["spans"]:
                self.assertNotIn(item["spanId"], found)
                values = {a["key"]: a["value"].get("intValue") for a in item["attributes"]}
                found[item["spanId"]] = tuple(int(values[name]) for name in (
                    "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "stintd.model_calls"))
        return found

    def check_complete(self, spans):
        self.assertEqual(self.saved(), [(111, 60, 3)])
        self.assertEqual(self.tokens(), (1, 171))
        self.assertEqual(sorted(self.exported().values()), spans)
        # Nothing that comes again changes it, nor does time or a new start.
        for items in ((self.ASKED,), (self.ANSWERED,), (self.ANSWERED, self.ASKED)):
            self.send(*items, wait=5)
            self.look()
            self.later(700)
        self.stop.close()
        self.start()
        self.service.store.db.execute("DELETE FROM files")
        self.look()
        self.assertEqual((self.saved(), self.tokens()), ([(111, 60, 3)], (1, 171)))
        self.assertEqual(sorted(self.exported().values()), spans)

    def test_a_period_exported_long_after_it_ended(self):
        for first, second in ((self.ASKED, self.ANSWERED), (self.ANSWERED, self.ASKED)):
            with self.subTest(first=first is self.ASKED and "input" or "output"):
                self.setUp()
                self.send(first, wait=3600)
                self.look()
                self.assertEqual((self.saved(), self.in_history()), ([], 0))
                self.send(second, wait=30)
                self.look()
                self.check_complete([(111, 60, 3)])

    def test_a_half_that_was_saved_gets_the_rest(self):
        # The same half again, and time, do not complete it.
        for _ in range(2):
            self.send(self.ASKED, wait=3600)
            self.look()
            self.later(601)
            self.assertEqual((self.saved(), self.tokens()), ([(111, 0, 2)], (1, 111)))
        # The backend already has the first half.
        self.service.store.counters_sent(self.service.store.counters(), self.now)
        self.send(self.ANSWERED, wait=30)
        self.look()
        self.check_complete([(0, 60, 1), (111, 0, 2)])

    def test_a_rest_of_nothing_is_not_sent(self):
        self.send(self.ASKED, wait=3600)
        self.later(601)
        self.send(histogram("gen_ai.client.token.usage", 0, count=2, start=1, end=61, gen_ai__token__type="output"), wait=30)
        self.look()
        self.assertEqual((self.saved(), self.tokens()), ([(111, 0, 2)], (1, 111)))
        self.assertEqual(list(self.exported().values()), [(111, 0, 2)])
        # It is complete now, so it stays like this.
        self.send(self.ANSWERED, self.ASKED, wait=30)
        self.look()
        self.assertEqual(self.saved(), [(111, 0, 2)])

    def test_a_new_start_completes_a_saved_half(self):
        self.send(self.ASKED, wait=3600)
        self.later(601)
        self.send(self.ANSWERED, wait=30)
        self.stop.close()
        # Reports are right before the service is back, and do not have the half as well.
        self.assertEqual(self.in_history(), 171)
        self.start()
        self.check_complete([(0, 60, 1), (111, 0, 2)])

    def test_a_new_start_while_a_half_waits(self):
        self.send(self.ASKED, wait=3600)
        self.look()
        self.stop.close()
        self.start()
        self.assertEqual(self.saved(), [])
        self.send(self.ANSWERED, wait=30)
        self.look()
        self.check_complete([(111, 60, 3)])

    def test_nothing_else_that_was_saved_changes(self):
        opened = self.service.store
        for number, (name, complete) in enumerate((("msg_1", False), ("otlp:1", True))):
            first = ModelCall("my-agent", "s", None, name, "made-up", NOON, NOON + SECOND, complete, False, None, Tokens(5), 1)
            self.now += 700 * SECOND
            opened.record([(self.home / "a", (1, number), [first])], self.now)
            before = opened.counters(), [tuple(row) for row in opened.db.execute("SELECT * FROM model_calls")], self.exported()
            opened.record([(self.home / "a", (2, number), [replace(first, complete=True, tokens=Tokens(5, output=9), calls=2)])], self.now)
            self.assertEqual((opened.counters(), [tuple(row) for row in opened.db.execute("SELECT * FROM model_calls")],
                              self.exported()), before)

    def test_a_database_from_before_halves(self):
        self.service.store.db.execute("DROP TABLE halves")
        self.assertEqual(self.in_history(), 0)
        self.stop.close()
        self.start()
        self.send(self.ASKED, wait=3600)
        self.later(601)
        self.assertEqual(self.tokens(), (1, 111))


class HalvesAtMidnight(Halves):
    """The same where a period ends just before midnight, and what comes later is on the next day."""

    def setUp(self):
        zone = mock.patch.dict(os.environ, {"TZ": "Australia/Melbourne"})
        zone.start()
        # After the variable is back. Cleanups run last in, first out.
        self.addCleanup(time.tzset)
        self.addCleanup(zone.stop)
        time.tzset()
        super().setUp()

    def test_the_rest_is_added_to_the_day_of_the_period(self):
        self.send(self.ASKED, wait=3600)
        self.later(601)
        self.assertEqual(self.days(), {"2026-01-02": 111})
        self.send(self.ANSWERED, wait=30)
        self.look()
        self.assertEqual(store.local_day(self.now), "2026-01-03")
        self.assertEqual(self.days(), {"2026-01-02": 171})
        self.assertEqual(self.days_in_history(), {"2026-01-02": 171})


class Periods(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual({name: inputs.default_input(name) for name in ("claude", "grok", "opencode", "antigravity", "codex",
                                                                       "copilot-cli", "gemini-cli", "anything")},
                         {"claude": "files", "grok": "files", "opencode": "files", "antigravity": "files", "codex": "files",
                          "copilot-cli": "files", "gemini-cli": "files", "anything": "traces"})

    def test_a_change_is_remembered_and_the_same_choice_is_not(self):
        first = inputs.changed({}, {"claude": "traces"}, 100)
        self.assertEqual(first, {"claude": [[0, "files"], [100, "traces"]]})
        self.assertEqual(inputs.changed(first, {"claude": "traces"}, 200), first)
        self.assertEqual(inputs.changed(first, {}, 300)["claude"][-1], [300, "files"])
        self.assertEqual(inputs.changed({}, {"claude": "files"}, 100), {})

    def test_files_that_were_never_chosen_leave_no_gap(self):
        # A package can read this agent from now on, but the user wants its logs, as before.
        periods = inputs.changed({}, {"codex": "logs"}, 20, {"codex"}, lambda agent: 10)
        self.assertEqual(periods, {"codex": [[0, "files"], [10, "logs"]]})
        during = Turn("codex", "s", "t", "human", 15, 25)
        self.assertEqual([name for name in inputs.INPUTS if inputs.counts_from(during, name, periods)], ["logs"])
        # Files that were in use for some time keep it.
        self.assertEqual(inputs.changed({"codex": [[0, "logs"], [20, "files"]]}, {"codex": "logs"}, 21)["codex"],
                         [[0, "logs"], [20, "files"], [21, "logs"]])

    def test_telemetry_from_before_stintd_read_the_files_itself_keeps_its_time(self):
        """An update can make files the default of an agent. What was received until then is saved already."""
        kept = [[0, "files"], [10, "logs"], [20, "files"]]
        for built_in in (False, True):
            files = mock.patch.object(inputs, "file_agents", lambda: {"codex", "claude"} if built_in else {"claude"})
            with self.subTest(built_in=built_in), files:
                since = {"codex": 10}.get
                periods = inputs.with_readers({}, {"codex", "claude"}, 20, since)
                self.assertEqual(periods, {"codex": kept})
                self.assertEqual(inputs.changed({}, {}, 20, {"codex"}, since), {"codex": kept})
                # It stays so at every later look, and for someone who wants the logs, they never stopped.
                self.assertEqual(inputs.changed(periods, {}, 30, {"codex"}, since), {"codex": kept})
                self.assertEqual(inputs.changed({}, {"codex": "logs"}, 20, {"codex"}, since), {"codex": kept[:2]})
                for start, end, expected in ((5, 9, ["files"]), (12, 15, ["logs"]), (15, 25, []), (20, 25, ["files"])):
                    event = Turn("codex", "s", "t", "human", start, end)
                    self.assertEqual([name for name in inputs.INPUTS if inputs.counts_from(event, name, periods)], expected)

    def test_an_agent_that_never_sent_anything_counts_from_its_files(self):
        with mock.patch.object(inputs, "file_agents", lambda: {"codex"}):
            self.assertEqual(inputs.with_readers({}, {"codex"}, 20, lambda agent: None), {})
            self.assertEqual(inputs.changed({}, {}, 20, {"codex"}), {})

    def test_an_event_belongs_to_one_period_at_most(self):
        periods = {"claude": [[0, "files"], [100, "traces"], [200, "files"]]}

        def used(start, end):
            event = Turn("claude", "s", "t", "human", start, end)
            return [name for name in inputs.INPUTS if inputs.counts_from(event, name, periods)]

        for start, end, expected in ((10, 99, ["files"]), (10, 100, []), (99, 101, []), (100, 100, ["traces"]), (100, 199, ["traces"]),
                                     (150, 200, []), (50, 250, []), (200, 200, ["files"]), (0, 150, ["traces"]), (0, None, ["files"])):
            self.assertEqual(used(start, end), expected, (start, end))


class Configuring(HomeCase):
    def test_config(self):
        self.assertEqual(self.cli("config", "set", "otlp-receiver", "on")[0], 0)
        self.assertEqual(self.cli("config", "set", "otlp-receiver-port", "5000")[0], 0)
        config = self.settings.load()
        self.assertEqual((config.otlp_receiver, config.otlp_receiver_port), (True, 5000))
        self.assertIn("http://127.0.0.1:5000", self.cli("config")[1])
        self.cli("config", "unset", "otlp-receiver")
        self.cli("config", "unset", "otlp-receiver-port")
        self.assertEqual((self.settings.directory / "config.json").read_text(), "{}\n")
        for name, value in (("otlp-receiver", "yes"), ("otlp-receiver-port", "80"), ("otlp-receiver-port", "x"),
                            ("otlp-receiver-port", "70000")):
            self.assertEqual(self.cli("config", "set", name, value)[0], 1, value)
        self.assertEqual(self.settings.receiver(), (False, settings.DEFAULT_RECEIVER_PORT))

    def test_a_token(self):
        self.cli("config", "set", "otlp-receiver", "on")
        self.assertNotIn("token", "".join(self.cli("config")[1:]))
        code, out, error = self.cli("config", "otlp-receiver", "token", "set")
        token, = out.splitlines()
        self.assertEqual((code, self.settings.load().otlp_receiver_token), (0, settings.receiver_hash(token)))
        self.assertGreaterEqual(len(token), 43)
        self.assertIn("only time", error)
        self.assertRegex(self.cli("config")[1], r"http://127.0.0.1:4319  \(with a token\)")
        self.assertIn("must send the saved token", self.cli("config", "set", "otlp-receiver", "on")[1])
        # A second one replaces it, also over a file that others could read.
        path = self.settings.directory / "credentials.json"
        path.chmod(0o644)
        self.assertNotEqual(self.cli("config", "otlp-receiver", "token", "set")[1], out)
        self.assertNotEqual(self.settings.receiver_token(), settings.receiver_hash(token))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(token, path.read_text())
        self.assertEqual(self.cli("config", "otlp-receiver", "token", "clear")[0], 0)
        self.assertIsNone(self.settings.load().otlp_receiver_token)
        self.assertNotIn("token", "".join(self.cli("config")[1:]))

    def test_a_token_of_your_own(self):
        with mock.patch("sys.stdin", io.StringIO(f"{TOKEN}\n")):
            code, out, error = self.cli("config", "otlp-receiver", "token", "set", "--own")
        self.assertEqual((code, out), (0, ""))
        self.assertIn("once the receiver is on", error)
        self.assertNotIn(TOKEN, error)
        self.assertEqual(self.settings.receiver_token(), settings.receiver_hash(TOKEN))
        for wrong in ("", "too-short", "made up with spaces", "made-up,with=others", "made-up-t\u00f6ken-and-more"):
            with self.subTest(wrong), mock.patch("sys.stdin", io.StringIO(f"{wrong}\n")):
                code, out, error = self.cli("config", "otlp-receiver", "token", "set", "--own")
                self.assertEqual((code, out, bool(wrong) and wrong in error), (1, "", False))
        self.assertEqual(self.settings.receiver_token(), settings.receiver_hash(TOKEN))

    def test_a_token_on_the_command_line_is_not_repeated(self):
        for args in (("token", TOKEN), ("token", "set", TOKEN), ("token", "set", f"--own={TOKEN}"), (TOKEN,),
                     ("token", "clear", TOKEN)):
            err = io.StringIO()
            with self.subTest(args), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                cli.main(["config", "otlp-receiver", *args])
            self.assertNotIn(TOKEN, err.getvalue())
        self.assertFalse((self.settings.directory / "credentials.json").exists())

    def test_the_token_lives_beside_other_logins(self):
        self.cli("config", "set", "traces-url", "https://traces.example.invalid/v1/traces")
        self.settings.set_authorization("traces", "Bearer made-up")
        self.settings.set_receiver_token(TOKEN)
        self.settings.set_authorization("traces", None)
        self.assertEqual(self.settings.receiver_token(), settings.receiver_hash(TOKEN))
        self.settings.set_authorization("traces", "Bearer made-up")
        self.settings.set_receiver_token(None)
        self.assertEqual(self.settings.backend("traces").authorization, "Bearer made-up")

    def test_a_damaged_token_stops_turning_it_on(self):
        self.settings.directory.mkdir(parents=True)
        (self.settings.directory / "credentials.json").write_text('{"otlp_receiver": {}}')
        code, out, error = self.cli("config", "set", "otlp-receiver", "on")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("token set", error)
        self.assertFalse((self.settings.directory / "config.json").exists())
        # What the message says repairs it.
        self.assertEqual(self.cli("config", "otlp-receiver", "token", "set")[0], 0)
        self.assertEqual(self.cli("config", "set", "otlp-receiver", "on")[0], 0)
        # It can always be turned off.
        (self.settings.directory / "credentials.json").write_text('{"otlp_receiver": {}}')
        self.assertEqual(self.cli("config", "set", "otlp-receiver", "off")[0], 0)
        self.assertEqual(self.settings.receiver()[0], False)

    def test_a_damaged_token_is_not_no_token(self):
        for saved in (None, {}, TOKEN, {"token_sha256": None}, {"token_sha256": TOKEN}, {"token_sha256": "A" * 64}):
            with self.subTest(saved), self.assertRaisesRegex(ValueError, "not valid") as caught:
                settings.parse_config({}, {"otlp_receiver": saved}, {})
            self.assertNotIn(TOKEN, str(caught.exception))

    def test_inputs(self):
        self.assertIn("once the receiver is on", self.cli("config", "input", "set", "claude", "traces")[2])
        self.assertEqual(self.settings.load().active_inputs, {})
        self.assertRegex(self.cli("config", "input", "list")[1], r"claude +files +\(traces when")
        self.cli("config", "set", "otlp-receiver", "on")
        self.assertEqual(self.settings.load().active_inputs, {"claude": "traces"})
        self.assertEqual(json.loads(self.cli("config", "input", "list", "--json")[1])["inputs"]["claude"], "traces")
        self.assertIn("claude: traces", self.cli("config")[1])
        self.cli("config", "input", "unset", "claude")
        self.assertEqual(self.settings.inputs(), {})
        code, _, error = self.cli("config", "input", "set", "my-agent", "files")
        self.assertEqual((code, "cannot read files of my-agent" in error), (1, True))
        for data in ({"inputs": []}, {"inputs": {"claude": "both"}}, {"otlp_receiver": "on"}, {"otlp_receiver_port": 80},
                     {"otlp_receiver_port": True}):
            with self.subTest(data), self.assertRaises(ValueError):
                settings.parse_config(data, {}, {})

    def test_it_never_sends_to_itself(self):
        self.cli("config", "set", "otlp-receiver", "on")
        for host in ("127.0.0.1", "localhost", "[::1]"):
            self.assertEqual(self.cli("config", "set", "traces-url", f"http://{host}:4319/v1/traces")[0], 1, host)
        self.assertEqual(self.cli("config", "set", "traces-url", "http://127.0.0.1:4318/v1/traces")[0], 0)
        self.assertEqual(self.cli("config", "set", "otlp-receiver-port", "4318")[0], 1)

    def test_init(self):
        with mock.patch.object(doctor, "examine", return_value=[doctor.Check("sending", "traces", "ok", "works")]):
            code, out, _ = self.cli("init", "--non-interactive", "--mode", "local", "--otlp-receiver", "on",
                                    "--otlp-receiver-port", "5000")
            self.assertEqual(code, 0)
            self.assertRegex(out, r"receiver +http://127.0.0.1:5000")
            self.assertEqual(self.settings.receiver(), (True, 5000))
            self.assertEqual(self.cli("init", "--non-interactive", "--mode", "local")[0], 0)
            self.assertEqual(self.settings.receiver(), (True, 5000))
            self.cli("init", "--non-interactive", "--mode", "local", "--otlp-receiver", "off")
            self.assertEqual(self.settings.receiver(), (False, 5000))

    def test_doctor(self):
        self.configure()

        def check():
            return next(c for c in doctor.examine(None, self.settings, self.directory, True, time.time_ns())
                        if c.name == "otlp receiver")

        self.assertEqual(check().status, "off")
        with sync.only_one(self.directory):
            self.assertEqual(check().status, "fail")
            running = receiver.Receiver(lambda text: None)
            self.addCleanup(running.stop)
            running.configure(self.settings.load())
            self.assertEqual((check().status, "nothing received" in check().message), ("ok", True))
            self.assertEqual(self.post(TRACES)[0], 200)
            self.assertIn("last data", check().message)
            # The service may remove a file while this looks.
            path, = OtlpSource().find()
            with mock.patch.object(OtlpSource, "find", return_value=[path, path.with_name("gone.jsonl")]):
                self.assertIn("last data", check().message)
            with mock.patch.object(OtlpSource, "find", side_effect=PermissionError(13, "Permission denied")):
                self.assertEqual((check().status, "Permission denied" in check().message), ("fail", True))
            # It looks where it is told, and not where the variables of this shell point.
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.home / "another")}):
                self.assertIn("last data", check().message)
            # It says whether there is a token, and does not need it to look.
            self.assertIn("works without a token", check().message)
            self.settings.set_receiver_token(TOKEN)
            self.assertEqual((check().status, "without the token" in check().message), ("fail", True))
            running.configure(self.settings.load())
            self.assertEqual((check().status, "works with a token" in check().message), ("ok", True))
            self.assertNotIn(TOKEN, str(check()))
            self.settings.set_receiver_token(None)
            self.assertEqual((check().status, "401" in check().message), ("fail", True))
            # Another program may want a login too.
            running.stop()
            self.settings.set_receiver_token(TOKEN)
            other = HTTPServer(("127.0.0.1", self.port), Locked)
            self.addCleanup(other.server_close)
            self.addCleanup(other.shutdown)
            threading.Thread(target=other.serve_forever, daemon=True).start()
            self.assertEqual((check().status, "Another program" in (check().hint or "")), ("fail", True))
            self.settings.set_receiver_token(None)
        self.assertIn("without a token while the service runs", check().message)


if __name__ == "__main__":
    unittest.main()
