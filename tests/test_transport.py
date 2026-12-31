"""Encoding, compression, headers, TLS, refused traces, and doctor hints."""

import base64
import contextlib
import gzip
import io
import json
import os
import ssl
import stat
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import cli, doctor, mask, sender, store
from stintd.settings import Backend, Settings, basic
from test_sync import AFTER, SyncCase


def _cli(directory, *args, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, XDG_CONFIG_HOME=str(directory)), mock.patch("sys.stdin", io.StringIO(stdin)):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return cli.main(["config", *args]), out.getvalue() + err.getvalue()


def _expected_read_limit(*secrets):
    """The documented rule, worked out here so that a change in sender is noticed."""
    longest = max(max(len(secret), len(json.dumps(secret)[1:-1])) for secret in secrets)
    return max(sender.ERROR_READ, longest + sender.ERROR_READ)


def _echo_reply(secret, echo, kept, extra=" and more"):
    """An error reply that is `kept` bytes into `echo` when the read limit is reached.

    `echo` must be ASCII, so that one character is one byte. `secret` can be any text.
    Only the start of an error is shown, so the padding is leading whitespace.
    It counts towards the limit, but is stripped before the reply is shown.
    The reply exactly fits the limit when `extra` is empty and `kept` is `len(echo)`.
    """
    start = b'{"m": "bad key '
    padding = _expected_read_limit(secret) - len(start) - kept
    return b" " * padding + start + echo.encode() + extra.encode()


def _echo_bytes_reply(secret, echo, kept, limit=None):
    """Like _echo_reply, but `echo` is bytes, so `kept` can fall inside a character.

    Pass `limit` when `secret` is not the only secret of the backend.
    """
    start = b'{"m": "bad key '
    padding = (limit or _expected_read_limit(secret)) - len(start) - kept
    return b" " * padding + start + echo + b" and more"


class HeadersAndSettings(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.settings = Settings(self.home / "stintd")

    def test_old_credentials_still_load(self):
        self.settings.set_url("traces", "https://one.example/v1/traces")
        path = self.settings.directory / "credentials.json"
        path.write_text(json.dumps({
            "traces": {"server": "https://one.example:443", "authorization": "Bearer made-up-token"},
        }))
        backend = self.settings.backend("traces")
        self.assertEqual(backend.authorization, "Bearer made-up-token")
        self.assertEqual(backend.headers, ())
        self.assertEqual(backend.encoding, "json")

    def test_login_logout_and_header_keep_each_other(self):
        self.assertEqual(_cli(self.home, "set", "traces-url", "https://one.example/v1/traces")[0], 0)
        self.assertEqual(_cli(self.home, "login", "traces", stdin="made-up-token\n")[0], 0)
        self.assertEqual(_cli(self.home, "header", "set", "traces", "x-honeycomb-team", stdin="made-up-key\n")[0], 0)
        saved = json.loads((self.settings.directory / "credentials.json").read_text())
        self.assertEqual(saved["traces"]["authorization"], "Bearer made-up-token")
        self.assertEqual(saved["traces"]["headers"]["x-honeycomb-team"], "made-up-key")
        self.assertEqual((self.settings.directory / "credentials.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(_cli(self.home, "logout", "traces")[0], 0)
        saved = json.loads((self.settings.directory / "credentials.json").read_text())
        self.assertNotIn("authorization", saved["traces"])
        self.assertEqual(saved["traces"]["headers"]["x-honeycomb-team"], "made-up-key")
        backend = self.settings.backend("traces")
        self.assertIsNone(backend.authorization)
        self.assertEqual(backend.headers, (("x-honeycomb-team", "made-up-key"),))

    def test_headers_stay_with_their_server(self):
        _cli(self.home, "set", "traces-url", "https://one.example/v1/traces")
        _cli(self.home, "header", "set", "traces", "x-scope-orgid", "--public", "team-a")
        _cli(self.home, "header", "set", "traces", "x-honeycomb-team", stdin="made-up-key\n")
        self.assertEqual(self.settings.backend("traces").headers,
                         (("x-honeycomb-team", "made-up-key"), ("x-scope-orgid", "team-a")))
        for other in ("https://two.example/v1/traces", "http://one.example/v1/traces", "https://one.example:8443/v1/traces"):
            self.assertEqual(self.settings.backend("traces", other).headers, ())
        shown = _cli(self.home)[1]
        self.assertIn("x-scope-orgid: team-a", shown)
        self.assertIn("x-honeycomb-team (secret)", shown)
        self.assertNotIn("made-up-key", shown)
        _cli(self.home, "set", "traces-url", "https://two.example/v1/traces")
        shown = _cli(self.home)[1]
        self.assertIn("saved for another server", shown)
        self.assertNotIn("made-up-key", shown)
        self.assertNotIn("team-a", shown)

    def test_public_and_secret_replace_each_other(self):
        _cli(self.home, "set", "metrics-url", "https://one.example/v1/metrics")
        _cli(self.home, "header", "set", "metrics", "x-scope-orgid", "--public", "team-a")
        _cli(self.home, "header", "set", "metrics", "x-scope-orgid", stdin="team-b\n")
        config = json.loads((self.settings.directory / "config.json").read_text())
        self.assertNotIn("metrics_headers", config)
        self.assertEqual(self.settings.backend("metrics").headers, (("x-scope-orgid", "team-b"),))
        _cli(self.home, "header", "set", "metrics", "x-scope-orgid", "--public", "team-c")
        credentials = json.loads((self.settings.directory / "credentials.json").read_text())
        self.assertNotIn("metrics", credentials)
        self.assertEqual(self.settings.backend("metrics").headers, (("x-scope-orgid", "team-c"),))

    def test_reserved_and_invalid_headers_are_refused(self):
        _cli(self.home, "set", "traces-url", "https://one.example/v1/traces")
        for name in ("Host", "Content-Type", "Content-Encoding", "Authorization", "User-Agent", "Proxy-Foo"):
            with self.subTest(name=name):
                code, output = _cli(self.home, "header", "set", "traces", name, stdin="value\n")
                self.assertEqual(code, 1)
                self.assertNotIn("value", output)
        for value in ("", " padded", "x" * 9000):
            with self.subTest(value=value[:12]):
                code, output = _cli(self.home, "header", "set", "traces", "x-ok", stdin=value + "\n")
                self.assertEqual(code, 1)
        with self.assertRaises(ValueError):
            self.settings.set_header("traces", "x-ok", "has\nnewline")
        code, output = _cli(self.home, "header", "set", "traces", "x-honeycomb-team", "--public", "made-up-key")
        self.assertEqual(code, 1)
        self.assertNotIn("made-up-key", output)
        code, output = _cli(self.home, "header", "set", "traces", "x-ok", "leaked-secret")
        self.assertEqual(code, 1)
        self.assertNotIn("leaked-secret", output)

    def test_header_parsing_errors_do_not_repeat_arguments(self):
        cases = [
            ["header", "set", "traces", "x-custom", "--made-up-secret-value"],
            ["header", "set", "made-up-secret-value", "x-custom"],
            ["header", "made-up-secret-value"],
            ["header", "unset", "made-up-secret-value", "x-custom"],
        ]
        for args in cases:
            with self.subTest(args=args):
                err = io.StringIO()
                with mock.patch.dict(os.environ, XDG_CONFIG_HOME=str(self.home)):
                    with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
                        cli.main(["config", *args])
                self.assertEqual(raised.exception.code, 2)
                self.assertNotIn("made-up-secret-value", err.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as raised:
            cli.main(["config", "header", "set", "--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("--public", out.getvalue())
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            cli.main(["config", "set", "not-a-setting", "x"])
        self.assertIn("not-a-setting", err.getvalue())

    def test_invalid_headers_fail_on_load(self):
        self.settings.set_url("traces", "https://one.example/v1/traces")
        (self.settings.directory / "credentials.json").write_text(json.dumps({
            "traces": {"server": "https://one.example:443", "headers": {"host": "evil"}},
        }))
        with self.assertRaisesRegex(ValueError, "host"):
            self.settings.backend("traces")

    def test_secrets_stay_out_of_repr_and_output(self):
        _cli(self.home, "set", "traces-url", "http://one.example/v1/traces")
        code, output = _cli(self.home, "header", "set", "traces", "x-api-key", stdin="made-up-secret\n")
        self.assertEqual(code, 0)
        self.assertIn("not encrypted", output)
        self.assertNotIn("made-up-secret", output)
        backend = self.settings.backend("traces")
        self.assertNotIn("made-up-secret", repr(backend))
        self.assertIn("made-up-secret", backend.secrets)

    def test_basic_login_keeps_the_bare_token_secret(self):
        self.settings.set_url("traces", "https://one.example/v1/traces")
        authorization = basic("synthetic", "fake-password")
        self.settings.set_authorization("traces", authorization)
        token = authorization.split(" ", 1)[1]
        secrets = self.settings.backend("traces").secrets
        self.assertIn(authorization, secrets)
        self.assertIn(token, secrets)
        self.assertIn("fake-password", secrets)
        self.assertEqual(base64.b64decode(token), b"synthetic:fake-password")

    def test_public_headers_are_not_secrets(self):
        self.settings.set_url("traces", "https://one.example/v1/traces")
        self.settings.set_header("traces", "x-scope-orgid", "1", public=True)
        backend = self.settings.backend("traces")
        self.assertEqual(backend.headers, (("x-scope-orgid", "1"),))
        self.assertNotIn("1", backend.secrets)

    def test_changing_server_warns_about_dropped_public_headers(self):
        self.settings.set_url("traces", "https://one.example/v1/traces")
        self.settings.set_authorization("traces", "Bearer made-up-token")
        self.settings.set_header("traces", "x-scope-orgid", "team-a", public=True)
        self.settings.set_url("traces", "https://two.example/v1/traces")
        warning = self.settings.set_header("traces", "x-other", "team-b", public=True)
        self.assertIn("password", warning)
        self.assertIn("public headers", warning)
        self.assertNotIn("team-a", (self.settings.directory / "config.json").read_text())

    def test_encoding_compression_and_ca_commands(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(folder))
        ca = _write_ca(folder)
        self.assertEqual(_cli(self.home, "set", "traces-encoding", "protobuf")[0], 0)
        self.assertEqual(_cli(self.home, "set", "metrics-compression", "gzip")[0], 0)
        self.assertEqual(_cli(self.home, "set", "traces-ca-file", str(ca))[0], 0)
        shown = _cli(self.home)[1]
        self.assertIn("traces-encoding  protobuf", shown)
        self.assertIn("metrics-compression  gzip", shown)
        self.assertIn("traces-ca-file", shown)
        self.settings.set_url("traces", "https://one.example/v1/traces")
        backend = self.settings.backend("traces")
        self.assertEqual((backend.encoding, backend.ca_file), ("protobuf", os.path.abspath(ca)))
        self.assertEqual(_cli(self.home, "unset", "traces-encoding")[0], 0)
        self.assertEqual(self.settings.encoding("traces"), "json")
        link = folder / "ca-link.pem"
        link.symlink_to(ca.name)
        self.settings.set_ca_file("traces", str(link))
        saved = self.settings.ca_file("traces")
        self.assertEqual(saved, os.path.abspath(link))
        self.assertTrue(Path(saved).is_symlink())
        key = folder / "with-key.pem"
        key.write_text(ca.read_text() + "-----BEGIN PRIVATE KEY-----\nMIIB\n-----END PRIVATE KEY-----\n")
        code, output = _cli(self.home, "set", "traces-ca-file", str(key))
        self.assertEqual(code, 1)
        self.assertIn("private key", output)


class Sending(SyncCase):
    def test_protobuf_and_gzip_reach_the_backend(self):
        traces = Backend(f"{self.backend.url}/v1/traces", encoding="protobuf", compression="gzip")
        metrics = Backend(f"{self.backend.url}/v1/metrics", encoding="protobuf", compression="gzip")
        self.install()
        from stintd.claude_transcript import Claude
        from stintd.sync import sync
        sync([Claude(self.config)], traces, metrics, self.state, lambda: self.now)
        self.assertTrue(self.backend.spans())
        self.assertTrue(self.backend.metrics)
        request = self.backend.requests[0]
        self.assertEqual(request["encoding"], "gzip")
        self.assertIn("protobuf", request["type"])
        self.assertEqual(gzip.compress(gzip.decompress(request["body"]), compresslevel=6, mtime=0), request["body"])

    def test_custom_headers_are_sent_and_stintd_headers_win(self):
        seen = []
        handler = self.backend.server.RequestHandlerClass
        original = handler.do_POST

        def capture(request):
            seen.append({k.lower(): v for k, v in request.headers.items()})
            original(request)

        backend = Backend(f"{self.backend.url}/v1/traces", headers=(("x-scope-orgid", "team-a"),))
        with mock.patch.object(handler, "do_POST", capture):
            sender.post(backend, b'{"resourceSpans":[]}')
        self.assertEqual(seen[0]["x-scope-orgid"], "team-a")
        self.assertEqual(seen[0]["content-type"], "application/json")

    def test_gzip_is_repeatable_and_probes_match(self):
        body = b'{"resourceSpans":[]}'
        backend = Backend(f"{self.backend.url}/v1/traces", compression="gzip")
        sender.post(backend, body)
        sender.post(backend, body)
        first, second = self.backend.requests
        self.assertEqual(first["body"], second["body"])
        self.assertEqual(first["body"], gzip.compress(body, compresslevel=6, mtime=0))

    def test_protobuf_reply_that_looks_like_a_page(self):
        handler = self.backend.server.RequestHandlerClass

        def reply(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            # Field 1, length 0x3C would be odd; 0A 3C is field 1, then '<'.
            answer = b"\x0a\x3c" + b"x" * 0x3C
            request.send_response(200)
            request.send_header("Content-Type", "application/x-protobuf")
            request.send_header("Content-Length", str(len(answer)))
            request.end_headers()
            request.wfile.write(answer)

        with mock.patch.object(handler, "do_POST", reply):
            self.assertIsNone(sender.post(Backend(f"{self.backend.url}/v1/traces", encoding="protobuf"),
                                          b'{"resourceSpans":[]}'))

    def test_protobuf_error_and_zero_count_warning(self):
        handler = self.backend.server.RequestHandlerClass

        def error(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            message = b"no org id"
            answer = b"\x12" + bytes([len(message)]) + message
            request.send_response(401)
            request.send_header("Content-Type", "application/x-protobuf")
            request.send_header("Content-Length", str(len(answer)))
            request.end_headers()
            request.wfile.write(answer)

        with mock.patch.object(handler, "do_POST", error):
            with self.assertRaises(sender.Unavailable) as raised:
                sender.post(Backend(f"{self.backend.url}/v1/traces", encoding="protobuf"), b'{"resourceSpans":[]}')
        self.assertIn("no org id", str(raised.exception))

        def warning(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            # partial_success { rejected = 0, message = "slow down" }
            message = b"slow down"
            inner = b"\x12" + bytes([len(message)]) + message
            answer = b"\x0a" + bytes([len(inner)]) + inner
            request.send_response(200)
            request.send_header("Content-Type", "application/x-protobuf")
            request.send_header("Content-Length", str(len(answer)))
            request.end_headers()
            request.wfile.write(answer)

        with mock.patch.object(handler, "do_POST", warning):
            self.assertEqual(sender.post(Backend(f"{self.backend.url}/v1/traces", encoding="protobuf"),
                                         b'{"resourceSpans":[]}'), "slow down")

    def test_secrets_are_redacted_from_server_text(self):
        self.backend.answers = [401]
        self.backend.reason = b"bad token made-up-secret-value"
        backend = Backend(f"{self.backend.url}/v1/traces", authorization="Bearer made-up-secret-value")
        with self.assertRaises(sender.Unavailable) as raised:
            sender.post(backend, b'{"resourceSpans":[]}')
        self.assertNotIn("made-up-secret-value", str(raised.exception))
        self.assertIn("[redacted]", str(raised.exception))

    def test_partial_success_warnings_are_redacted(self):
        handler = self.backend.server.RequestHandlerClass
        secret = "made-up-header-secret"

        def json_warning(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            answer = json.dumps({"partialSuccess": {"rejectedSpans": 1, "errorMessage": f"bad {secret}"}}).encode()
            request.send_response(200)
            request.send_header("Content-Type", "application/json")
            request.send_header("Content-Length", str(len(answer)))
            request.end_headers()
            request.wfile.write(answer)

        backend = Backend(f"{self.backend.url}/v1/traces", headers=(("x-custom", secret),), secrets=(secret,))
        with mock.patch.object(handler, "do_POST", json_warning):
            warning = sender.post(backend, b'{"resourceSpans":[]}')
        self.assertNotIn(secret, warning)
        self.assertIn("[redacted]", warning)

        def proto_warning(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            message = f"bad {secret}".encode()
            inner = b"\x08\x01\x12" + bytes([len(message)]) + message
            answer = b"\x0a" + bytes([len(inner)]) + inner
            request.send_response(200)
            request.send_header("Content-Type", "application/x-protobuf")
            request.send_header("Content-Length", str(len(answer)))
            request.end_headers()
            request.wfile.write(answer)

        backend = Backend(f"{self.backend.url}/v1/traces", encoding="protobuf",
                          headers=(("x-custom", secret),), secrets=(secret,))
        with mock.patch.object(handler, "do_POST", proto_warning):
            warning = sender.post(backend, b'{"resourceSpans":[]}')
        self.assertNotIn(secret, warning)
        self.assertIn("[redacted]", warning)

    def test_long_partial_success_warning_is_cut(self):
        handler = self.backend.server.RequestHandlerClass

        def warning(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            answer = json.dumps({"partialSuccess": {"errorMessage": "w" * 500}}).encode()
            request.send_response(200)
            request.send_header("Content-Type", "application/json")
            request.send_header("Content-Length", str(len(answer)))
            request.end_headers()
            request.wfile.write(answer)

        with mock.patch.object(handler, "do_POST", warning):
            text = sender.post(Backend(f"{self.backend.url}/v1/traces"), b'{"resourceSpans":[]}')
        self.assertEqual(text, "w" * 200)

    def test_short_secret_hides_server_text(self):
        self.backend.answers = [401]
        self.backend.reason = b"bad abc"
        backend = Backend(f"{self.backend.url}/v1/traces", headers=(("x-ok", "abc"),), secrets=("abc",))
        with self.assertRaises(sender.Unavailable) as raised:
            sender.post(backend, b'{"resourceSpans":[]}')
        self.assertNotIn("abc", str(raised.exception))
        self.assertNotIn("bad", str(raised.exception))

    def test_basic_token_echo_is_redacted(self):
        authorization = basic("synthetic", "fake-password")
        token = authorization.split(" ", 1)[1]
        self.backend.answers = [401]
        self.backend.reason = f"invalid credentials {token}".encode()
        backend = Backend(f"{self.backend.url}/v1/traces", authorization=authorization)
        with self.assertRaises(sender.Unavailable) as raised:
            sender.post(backend, b'{"resourceSpans":[]}')
        self.assertNotIn(token, str(raised.exception))
        self.assertNotIn("fake-password", str(raised.exception))
        self.assertIn("[redacted]", str(raised.exception))

    def test_long_secret_echo_is_redacted(self):
        secret = "K" * 5000
        handler = self.backend.server.RequestHandlerClass

        def reply(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            answer = b"bad key " + secret.encode()
            request.send_response(401)
            request.send_header("Content-Type", "text/plain")
            request.send_header("Content-Length", str(len(answer)))
            request.end_headers()
            request.wfile.write(answer)

        backend = Backend(f"{self.backend.url}/v1/traces", headers=(("x-key", secret),), secrets=(secret,))
        with mock.patch.object(handler, "do_POST", reply):
            with self.assertRaises(sender.Unavailable) as raised:
                sender.post(backend, b'{"resourceSpans":[]}')
        text = str(raised.exception)
        self.assertNotIn(secret[:40], text)
        self.assertIn("[redacted]", text)

    def test_status_line_secret_is_redacted(self):
        handler = self.backend.server.RequestHandlerClass
        secret = "synthetic-secret"

        def reply(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            request.send_response(401, f"bad {secret}")
            request.send_header("Content-Length", "0")
            request.end_headers()

        backend = Backend(f"{self.backend.url}/v1/traces", headers=(("x-key", secret),), secrets=(secret,))
        with mock.patch.object(handler, "do_POST", reply):
            with self.assertRaises(sender.Unavailable) as raised:
                sender.post(backend, b'{"resourceSpans":[]}')
        self.assertNotIn(secret, str(raised.exception))
        self.assertIn("[redacted]", str(raised.exception))

    def test_json_escaped_secret_is_redacted(self):
        secret = 'syn"thetic\\secret'
        handler = self.backend.server.RequestHandlerClass

        def reply(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            answer = json.dumps({"m": f"bad {secret}"}).encode()
            request.send_response(401)
            request.send_header("Content-Type", "application/json")
            request.send_header("Content-Length", str(len(answer)))
            request.end_headers()
            request.wfile.write(answer)

        backend = Backend(f"{self.backend.url}/v1/traces", headers=(("x-key", secret),), secrets=(secret,))
        with mock.patch.object(handler, "do_POST", reply):
            with self.assertRaises(sender.Unavailable) as raised:
                sender.post(backend, b'{"resourceSpans":[]}')
        text = str(raised.exception)
        self.assertNotIn(secret, text)
        self.assertNotIn(json.dumps(secret)[1:-1], text)
        self.assertIn("[redacted]", text)

    def unauthorized_message(self, secret, answer):
        self.backend.answers = [401]
        self.backend.reason = answer
        # Not every character fits in a header, and only the reply matters here.
        headers = (("x-key", secret),) if secret.isascii() else ()
        backend = Backend(f"{self.backend.url}/v1/traces", headers=headers, secrets=(secret,))
        with self.assertRaises(sender.Unavailable) as raised:
            sender.post(backend, b'{"resourceSpans":[]}')
        return str(raised.exception)

    def test_secret_cut_off_by_the_read_limit_is_redacted(self):
        secret = "made-up-secret-value"
        # Four characters is the shortest piece that is hidden.
        for kept in (4, 11, len(secret) - 1):
            with self.subTest(kept=kept):
                text = self.unauthorized_message(secret, _echo_reply(secret, secret, kept))
                self.assertTrue(text.endswith(': {"m": "bad key [redacted]'), text)

    def test_json_escaped_secret_cut_off_by_the_read_limit_is_redacted(self):
        secret = 'syn"thetic\\secret'
        escaped = json.dumps(secret)[1:-1]
        # 4 cuts between the backslash and the quote. The others keep a whole
        # escape, so the piece left is not a prefix of the plain secret.
        for kept in (4, 5, 13, len(escaped) - 1):
            with self.subTest(kept=kept):
                self.assertFalse(secret.startswith(escaped[:kept]))
                text = self.unauthorized_message(secret, _echo_reply(secret, escaped, kept))
                self.assertTrue(text.endswith(': {"m": "bad key [redacted]'), text)

    def test_reply_that_is_not_cut_keeps_its_ending(self):
        # The server itself wrote only this much, so nothing was cut off.
        secret = "made-up-secret-value"
        piece = secret[:7]
        answers = {
            "short": f"bad key {piece}".encode(),
            "exactly at the limit": _echo_reply(secret, piece, len(piece), extra=""),
        }
        self.assertEqual(len(answers["exactly at the limit"]), _expected_read_limit(secret))
        for name, answer in answers.items():
            with self.subTest(name):
                text = self.unauthorized_message(secret, answer)
                self.assertTrue(text.endswith(f"bad key {piece}"), text)

    def test_secret_cut_inside_a_character_is_redacted(self):
        for character in ("\u00e4", "\u20ac", "\U0001f511"):
            secret = f"made-up-p{character}ssword"
            echo = secret.encode()
            start = echo.index(character.encode())
            limit = sender._read_limit([secret])
            self.assertEqual(limit, _expected_read_limit(secret))
            for kept in range(start + 1, start + len(character.encode())):
                with self.subTest(character=character, kept=kept):
                    answer = _echo_bytes_reply(secret, echo, kept)
                    self.assert_cut_inside_a_character(answer, limit)
                    text = self.unauthorized_message(secret, answer)
                    self.assertTrue(text.endswith(': {"m": "bad key [redacted]'), text)

    def assert_cut_inside_a_character(self, answer, limit):
        # The first byte left out continues a character, so its lead byte was kept.
        self.assertEqual(answer[limit] & 0xC0, 0x80)

    def basic_message(self, password, answer):
        """What is shown when the backend answers 401 to this Basic password."""
        self.backend.answers = [401]
        self.backend.reason = answer
        backend = Backend(f"{self.backend.url}/v1/traces", authorization=basic("user", password))
        with self.assertRaises(sender.Unavailable) as raised:
            sender.post(backend, b'{"resourceSpans":[]}')
        return str(raised.exception)

    def basic_limit(self, password):
        # The whole header and its token are secrets too.
        header = basic("user", password)
        limit = _expected_read_limit(header, header.split(" ")[1], password)
        self.assertEqual(sender._read_limit(sender.authorization_secrets(header)), limit)
        return limit

    def test_non_ascii_basic_password_is_redacted(self):
        password = "made-up-p\u00e4ssword"
        limit = self.basic_limit(password)
        echo = password.encode()
        kept = echo.index(b"\xc3") + 1
        answer = _echo_bytes_reply(password, echo, kept, limit)
        self.assert_cut_inside_a_character(answer, limit)
        with self.subTest("cut inside a character"):
            text = self.basic_message(password, answer)
            self.assertTrue(text.endswith(': {"m": "bad key [redacted]'), text)
        for escaped in ("made-up-p\\u00e4ssword", "made-up-p\\u00E4ssword"):
            with self.subTest(escaped=escaped):
                text = self.basic_message(password, f'{{"m": "bad key {escaped}"}}'.encode())
                self.assertTrue(text.endswith(': {"m": "bad key [redacted]"}'), text)

    def test_basic_password_with_unprintable_characters_is_redacted(self):
        # No-break space, soft hyphen, ideographic space, zero-width joiner.
        for character in ("\u00a0", "\u00ad", "\u3000", "\u200d"):
            password = f"made-up{character}p\u00e4ssword"
            self.assertFalse(character.isprintable())
            for echo in (password, json.dumps(password)[1:-1]):
                with self.subTest(echo=ascii(echo)):
                    text = self.basic_message(password, f'{{"m": "bad key {echo}"}}'.encode())
                    self.assertTrue(text.endswith(': {"m": "bad key [redacted]"}'), text)

    def test_cut_off_basic_password_with_unprintable_characters_is_redacted(self):
        for character in ("\u00a0", "\u00ad", "\u3000", "\u200d"):
            password = f"made-up{character}p\u00e4ssword"
            limit = self.basic_limit(password)
            for echo in (password.encode(), json.dumps(password)[1:-1].encode()):
                # Every cut: before, inside and just after each special character.
                for kept in range(4, len(echo)):
                    with self.subTest(echo=echo, kept=kept):
                        text = self.basic_message(password, _echo_bytes_reply(password, echo, kept, limit))
                        self.assertTrue(text.endswith(': {"m": "bad key [redacted]'), text)

    def test_basic_password_with_a_space_at_either_end_is_redacted(self):
        for space in (" ", "\u00a0"):
            for password in (f"{space}made-up-password", f"made-up-password{space}"):
                with self.subTest(password=ascii(password)):
                    text = self.basic_message(password, password.encode())
                    self.assertEqual(text, "HTTP 401 Unauthorized: [redacted]")

    def test_warning_with_an_unprintable_basic_password_is_redacted(self):
        handler = self.backend.server.RequestHandlerClass
        password = "made-up\u00a0p\u00e4ssword"

        def warning(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            message = f"bad\x1bkey {echoed[0]}"
            answer = json.dumps({"partialSuccess": {"rejectedSpans": 5, "errorMessage": message}}).encode()
            request.send_response(200)
            request.send_header("Content-Type", "application/json")
            request.send_header("Content-Length", str(len(answer)))
            request.end_headers()
            request.wfile.write(answer)

        # A password under four characters hides all of the server's words.
        cases = ((password, "5 rejected: bad key [redacted]"), ("a\u00a0b", "5 rejected"))
        echoed = [password]
        for secret, expected in cases:
            echoed[0] = secret
            backend = Backend(f"{self.backend.url}/v1/traces", authorization=basic("user", secret))
            with self.subTest(expected), mock.patch.object(handler, "do_POST", warning):
                self.assertEqual(sender.post(backend, b'{"resourceSpans":[]}'), expected)

    def test_status_line_with_an_unprintable_secret_is_redacted(self):
        handler = self.backend.server.RequestHandlerClass
        password = "made-up\u00a0p\u00e4ssword"

        def reply(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            # Written, and read by http.client, as Latin-1.
            request.send_response(401, f"bad\tkey {password}")
            request.send_header("Content-Length", "0")
            request.end_headers()

        backend = Backend(f"{self.backend.url}/v1/traces", authorization=basic("user", password))
        with mock.patch.object(handler, "do_POST", reply):
            with self.assertRaises(sender.Unavailable) as raised:
                sender.post(backend, b'{"resourceSpans":[]}')
        self.assertEqual(str(raised.exception), "HTTP 401 bad key [redacted]")

    def status_line_message(self, password, line, authorization=None):
        """What is shown when the backend answers with these raw bytes.

        The backend has this Basic password, unless `authorization` is given.
        If `line` is None, the server closes the connection without an answer.
        """
        def reply(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            # Not send_response, which always writes Latin-1.
            if line is not None:
                request.wfile.write(line + b"\r\nContent-Length: 0\r\n\r\n")
            request.close_connection = True

        authorization = authorization or basic("user", password)
        backend = Backend(f"{self.backend.url}/v1/traces", authorization=authorization)
        with mock.patch.object(self.backend.server.RequestHandlerClass, "do_POST", reply):
            with self.assertRaises(sender.Unavailable) as raised:
                sender.post(backend, b'{"resourceSpans":[]}')
        return str(raised.exception)

    def test_utf_8_status_line_secret_is_redacted(self):
        passwords = {
            "in Latin-1": "made-up-p\u00e4ssword",
            "outside Latin-1": "made-up-\u20ac-\U0001f511-password",
            "no-break space": "made-up\u00a0p\u00e4ssword",
            "tab": "made-up\tp\u00e4ssword",
        }
        for name, password in passwords.items():
            with self.subTest(name):
                text = self.status_line_message(password, f"HTTP/1.1 401 bad {password} given".encode())
                self.assertEqual(text, "HTTP 401 bad [redacted] given")

    def test_latin_1_status_line_secret_is_redacted(self):
        for password in ("made-up-p\u00e4ssword", "made-up\u00a0p\u00e4ssword", "made-up\tp\u00e4ssword"):
            with self.subTest(password):
                text = self.status_line_message(password, f"HTTP/1.1 401 bad {password} given".encode("latin-1"))
                self.assertEqual(text, "HTTP 401 bad [redacted] given")

    def test_status_line_secret_that_loses_its_ends_is_redacted(self):
        # http.client strips the reason. The last byte of "\u00e0" in UTF-8 reads as a no-break space.
        lines = {
            "last byte": ("made-up-\u00e0", "bad made-up-\u00e0".encode(), "HTTP 401 bad [redacted]"),
            "space at the end": ("made-up-password ", b"bad made-up-password ", "HTTP 401 bad [redacted]"),
            "space at the start": (" made-up-password", b" made-up-password given", "HTTP 401 [redacted] given"),
            "no-break space at the start": (
                "\u00a0made-up-password", b"\xa0made-up-password given", "HTTP 401 [redacted] given",
            ),
        }
        for name, (password, reason, expected) in lines.items():
            with self.subTest(name):
                text = self.status_line_message(password, b"HTTP/1.1 401 " + reason)
                self.assertEqual(text, expected)

    def test_cut_off_status_line_secret_is_redacted(self):
        password = "made-up-p\u00e4ss\u20acword"
        for encoding, secret in (("utf-8", password), ("latin-1", password.replace("\u20ac", "-"))):
            echo = secret.encode(encoding)
            # Every length, so that some cuts fall inside a character.
            for kept in range(4, len(echo) + 1):
                with self.subTest(encoding=encoding, kept=kept):
                    text = self.status_line_message(secret, b"HTTP/1.1 401 bad " + echo[:kept])
                    self.assertEqual(text, "HTTP 401 bad [redacted]")

    def test_malformed_status_line_secret_is_redacted(self):
        password = "made-up-p\u00e4ssword"
        for encoding in ("utf-8", "latin-1"):
            with self.subTest(encoding):
                text = self.status_line_message(password, f"HTTP/1.1 bad {password}".encode(encoding))
                self.assertEqual(text, "HTTP/1.1 bad [redacted]")

    def test_unknown_protocol_secret_is_redacted(self):
        password = "made-up-p\u00e4ssword"
        for encoding in ("utf-8", "latin-1"):
            with self.subTest(encoding):
                text = self.status_line_message(password, f"HTTP/{password} 401 Unauthorized".encode(encoding))
                self.assertEqual(text, "HTTP/[redacted]")

    def test_unknown_protocol_without_a_secret_is_kept(self):
        self.assertEqual(self.status_line_message("made-up-password", b"HTTP/2.0 401 Unauthorized"), "HTTP/2.0")

    def test_short_secret_hides_the_status_line(self):
        # The second is three characters, but four bytes in UTF-8.
        for password in ("p\u00e4", "p\u00e4s"):
            lines = {
                "HTTP 401 ": f"HTTP/1.1 401 bad {password}",
                "BadStatusLine": f"HTTP/1.1 bad {password}",
                "UnknownProtocol": f"HTTP/{password} 401 Unauthorized",
            }
            for expected, line in lines.items():
                for encoding in ("utf-8", "latin-1"):
                    with self.subTest(password=password, expected=expected, encoding=encoding):
                        self.assertEqual(self.status_line_message(password, line.encode(encoding)), expected)

    def test_closed_connection_is_reported_with_a_short_secret(self):
        text = self.status_line_message("p\u00e4", None)
        self.assertEqual(text, "Remote end closed connection without response")

    def test_scheme_name_in_the_status_line_is_kept(self):
        for authorization in ("Bearer made-up-token", basic("user", "made-up-password")):
            scheme = authorization.split(" ")[0]
            for reason in (f"Invalid {scheme}", f"Invalid {scheme} ", f"Invalid {scheme[:4]}"):
                with self.subTest(reason):
                    text = self.status_line_message(None, f"HTTP/1.1 401 {reason}".encode(), authorization)
                    self.assertEqual(text, f"HTTP 401 {reason.strip()}")

    def test_status_line_cut_off_after_the_scheme_is_redacted(self):
        for authorization in ("Bearer made-up-token", basic("user", "made-up-password")):
            start = authorization.index(" ") + 1
            for kept in range(start + 1, len(authorization) + 1):
                with self.subTest(authorization[:kept]):
                    line = f"HTTP/1.1 401 Invalid {authorization[:kept]}".encode()
                    self.assertEqual(self.status_line_message(None, line, authorization), "HTTP 401 Invalid [redacted]")

    def test_only_a_known_scheme_is_kept(self):
        # The first word of anything else could be secret.
        text = self.status_line_message(None, b"HTTP/1.1 401 Invalid made-up", "made-up password")
        self.assertEqual(text, "HTTP 401 Invalid [redacted]")
        # A password can start like a scheme.
        text = self.status_line_message("Basic-made-up", b"HTTP/1.1 401 Invalid Basic")
        self.assertEqual(text, "HTTP 401 Invalid [redacted]")

    def test_long_status_line_is_cut_after_redaction(self):
        password = "made-up-p\u00e4ssword"
        # The secret lies across the cut, so cutting first would leave its start.
        padding = "x" * (sender.ERROR_SHOW - 6)
        shown = f"{padding} [reda"
        lines = {
            "HTTP 401 " + shown: f"HTTP/1.1 401 {padding} {password} {'y' * 500}",
            shown: f"{padding} {password} {'y' * 500}",
        }
        for expected, line in lines.items():
            with self.subTest(expected[:8]):
                self.assertEqual(self.status_line_message(password, line.encode()), expected)

    def test_blank_status_line_shows_the_error_type(self):
        self.assertEqual(self.status_line_message("made-up-password", b"\x01\x02"), "BadStatusLine")

    def test_wide_space_in_a_secret_does_not_hide_the_status_line(self):
        # http.client never strips U+3000, so this secret is not too short.
        text = self.status_line_message("\u3000abc", b"HTTP/1.1 401 Unauthorized")
        self.assertEqual(text, "HTTP 401 Unauthorized")
        text = self.status_line_message("\u3000abc", "HTTP/1.1 401 bad \u3000abc".encode())
        self.assertEqual(text, "HTTP 401 bad [redacted]")

    def test_status_line_without_a_secret_is_kept(self):
        text = self.status_line_message("made-up-p\u00e4ssword", b"HTTP/1.1 401 Unauthorized")
        self.assertEqual(text, "HTTP 401 Unauthorized")

    def test_replacement_characters_from_the_server_are_kept(self):
        secret = "made-up-p\u00e4ssword"
        answers = {
            "written by the server": "bad key made-up-p\ufffd".encode(),
            "half a character, but not cut by stintd": b"bad key made-up-p\xc3",
        }
        for name, answer in answers.items():
            with self.subTest(name):
                text = self.unauthorized_message(secret, answer)
                self.assertTrue(text.endswith("bad key made-up-p\ufffd"), text)
        with self.subTest("before the cut"):
            echo = "caf\ufffd made-up-p\u00e4".encode()
            text = self.unauthorized_message(secret, _echo_bytes_reply(secret, echo, len(echo) - 1))
            self.assertTrue(text.endswith("bad key caf\ufffd [redacted]"), text)

    def test_ascii_escaped_secret_is_redacted(self):
        # Uppercase escapes by secret. An escaped backslash before "u00e4" is not an escape.
        uppercase = {
            "made-up-p\u00e4ssword": "made-up-p\\u00E4ssword",
            "made-up-p\U0001f511ssword": "made-up-p\\uD83D\\uDD11ssword",
            'made-up-"p\\u00e4\u00e4': 'made-up-\\"p\\\\u00e4\\u00E4',
        }
        for secret, upper in uppercase.items():
            lower = json.dumps(secret)[1:-1]
            for echo in (lower, upper):
                with self.subTest(echo=echo):
                    self.assertEqual(json.loads(f'"{echo}"'), secret)
                    text = self.unauthorized_message(secret, f'{{"m": "bad key {echo}"}}'.encode())
                    self.assertTrue(text.endswith(': {"m": "bad key [redacted]"}'), text)

    def test_ascii_escaped_secret_cut_off_by_the_read_limit_is_redacted(self):
        secret = "made-up-p\u00e4ssword"
        for echo in ("made-up-p\\u00e4ssword", "made-up-p\\u00E4ssword"):
            # From just after the backslash, through the whole escape, to the last character.
            for kept in range(echo.index("\\") + 1, len(echo)):
                with self.subTest(echo=echo, kept=kept):
                    text = self.unauthorized_message(secret, _echo_reply(secret, echo, kept))
                    self.assertTrue(text.endswith(': {"m": "bad key [redacted]'), text)

    def test_the_longest_cut_off_piece_is_redacted(self):
        # The last "\\u00" is also the start of both escaped forms.
        secret = "\u00e4\u00f6made-up\u00fc\u00e4"
        for echo in (json.dumps(secret)[1:-1], "\\u00E4\\u00F6made-up\\u00FC\\u00E4"):
            for kept in (10, len(echo) - 8, len(echo) - 2):
                with self.subTest(echo=echo, kept=kept):
                    text = self.unauthorized_message(secret, _echo_reply(secret, echo, kept))
                    self.assertTrue(text.endswith(': {"m": "bad key [redacted]'), text)

    def test_protobuf_error_with_a_non_ascii_secret(self):
        secret = "made-up-p\u00e4ssword"
        limit = _expected_read_limit(secret)
        self.assertEqual(sender._read_limit([secret]), limit)

        def answer(message):
            size = len(message)
            return b"\x12" + bytes([size & 0x7F | 0x80, size >> 7]) + message

        def padded(kept):
            start = b"bad key "
            return answer(b" " * (limit - 3 - len(start) - kept) + start + secret.encode() + b" and more")

        # The limit falls between this whole message and the next field.
        message = b"bad key made-up"
        before = b"\x12" + bytes([len(message)]) + message
        size = limit - len(before) - 3
        between = before + b"\x1a" + bytes([size & 0x7F | 0x80, size >> 7]) + b"x" * size
        self.assertEqual(len(between), limit)
        half = secret.encode().index(b"\xc3") + 1
        whole = "bad key " + json.dumps(secret)[1:-1]
        cases = {
            # A message that was cut is not shown at all.
            "cut inside a character": (padded(half), "HTTP 401 Unauthorized"),
            # The server wrote only a piece of the secret, so nothing was cut off.
            "cut after the message": (between + b"\x22\x01x", "HTTP 401 Unauthorized: bad key made-up"),
            "escaped, not cut": (answer(whole.encode() + b" " * 200), "HTTP 401 Unauthorized: bad key [redacted]"),
        }
        self.assertEqual(cases["cut inside a character"][0][:limit][-1:], b"\xc3")
        handler = self.backend.server.RequestHandlerClass
        for name, (reply, expected) in cases.items():
            def error(request, reply=reply):
                request.rfile.read(int(request.headers.get("Content-Length") or 0))
                request.send_response(401)
                request.send_header("Content-Type", "application/x-protobuf")
                request.send_header("Content-Length", str(len(reply)))
                request.end_headers()
                request.wfile.write(reply)

            backend = Backend(f"{self.backend.url}/v1/traces", encoding="protobuf", secrets=(secret,))
            with self.subTest(name), mock.patch.object(handler, "do_POST", error):
                with self.assertRaises(sender.Unavailable) as raised:
                    sender.post(backend, b'{"resourceSpans":[]}')
                self.assertEqual(str(raised.exception), expected)

    def test_short_public_header_keeps_rejection_count(self):
        handler = self.backend.server.RequestHandlerClass

        def reply(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            answer = json.dumps({"partialSuccess": {"rejectedSpans": 5, "errorMessage": "too old"}}).encode()
            request.send_response(200)
            request.send_header("Content-Type", "application/json")
            request.send_header("Content-Length", str(len(answer)))
            request.end_headers()
            request.wfile.write(answer)

        backend = Backend(f"{self.backend.url}/v1/traces", headers=(("x-scope-orgid", "1"),))
        with mock.patch.object(handler, "do_POST", reply):
            self.assertEqual(sender.post(backend, b'{"resourceSpans":[]}'), "5 rejected: too old")

    def test_short_secret_keeps_rejection_count(self):
        handler = self.backend.server.RequestHandlerClass

        def reply(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            answer = json.dumps({"partialSuccess": {"rejectedSpans": 5, "errorMessage": "too old"}}).encode()
            request.send_response(200)
            request.send_header("Content-Type", "application/json")
            request.send_header("Content-Length", str(len(answer)))
            request.end_headers()
            request.wfile.write(answer)

        backend = Backend(f"{self.backend.url}/v1/traces", headers=(("x-ok", "abc"),), secrets=("abc",))
        with mock.patch.object(handler, "do_POST", reply):
            self.assertEqual(sender.post(backend, b'{"resourceSpans":[]}'), "5 rejected")

    def test_damaged_header_is_not_repeated(self):
        backend = Backend(f"{self.backend.url}/v1/traces", headers=(("x-ok", "bad\nvalue"),), secrets=("bad\nvalue",))
        with self.assertRaises(sender.Unavailable) as raised:
            sender.post(backend, b'{"resourceSpans":[]}')
        self.assertNotIn("bad", str(raised.exception))

    def test_413_splits_json_under_protobuf(self):
        self.install()
        saved = store.Store(self.state / "state.db", "host", self.now)
        self.addCleanup(saved.close)
        from stintd.claude_transcript import Claude
        events = []
        for path in (self.config / "projects" / "demo").rglob("*.jsonl"):
            events.extend(Claude(self.config).read(path).events())
        saved.record([("f", (1, 1), events[:4])], self.now)
        self.backend.answers = [413]
        backend = Backend(f"{self.backend.url}/v1/traces", encoding="protobuf")
        sender.send_traces(saved, backend, lambda: self.now)
        self.assertGreaterEqual(len(self.backend.traces), 1)
        self.assertEqual(saved.waiting_spans(), 0)

    def test_changing_path_or_encoding_resets_acceptance(self):
        self.sync(metrics=False)
        saved = store.Store(self.state / "state.db", "host", self.now)
        self.addCleanup(saved.close)
        body = b'{"resourceSpans":[{"scopeSpans":[{"spans":[{"name":"made-up"}]}]}]}'
        saved.db.execute("INSERT INTO outbox (body, spans) VALUES (?, 1)", (body,))
        self.backend.answers = [400]
        other = Backend(f"{self.backend.url}/v1/other")
        problems = sender.send_traces(saved, other, lambda: self.now)
        self.assertEqual(saved.waiting_spans(), 1)
        self.assertIn("will retry", problems[0])

    def test_stricter_content_applies_before_protobuf(self):
        self.settings_dir = self.state / "cfg"
        saved = store.Store(self.state / "state.db", "host", self.now)
        self.addCleanup(saved.close)
        from stintd.events import Turn
        turn = Turn("claude", "s1", "t1", "human", 1, 2, "completed", title="Secret title", prompt="Secret prompt")
        saved.record([("f", (1, 1), [turn])], AFTER, content="full")
        saved.rewrite_waiting("metadata_only", "none", saved.host, saved.attributes, AFTER)
        backend = Backend(f"{self.backend.url}/v1/traces", encoding="protobuf")
        sender.send_traces(saved, backend, lambda: AFTER)
        sent = json.dumps(self.backend.traces)
        self.assertNotIn("Secret title", sent)
        self.assertNotIn("Secret prompt", sent)


class DoctorHints(SyncCase):
    def setUp(self):
        super().setUp()
        self.settings = Settings(self.state / "settings")
        self.settings.set_url("traces", f"{self.backend.url}/v1/traces")

    def examine(self):
        checks = doctor.examine([], self.settings, self.state, False, self.now)
        return {c.name: c for c in checks}["traces"]

    def test_other_encoding_hint(self):
        handler = self.backend.server.RequestHandlerClass
        original = handler.do_POST

        def only_protobuf(request):
            if "protobuf" not in request.headers.get("Content-Type", ""):
                request.rfile.read(int(request.headers.get("Content-Length") or 0))
                request.send_response(415)
                request.send_header("Content-Length", "0")
                request.end_headers()
                return
            original(request)

        with mock.patch.object(handler, "do_POST", only_protobuf):
            found = self.examine()
        self.assertEqual(found.status, "fail")
        self.assertIn("traces-encoding protobuf", found.hint)
        self.assertEqual(self.settings.encoding("traces"), "json")

    def test_hints_for_common_answers(self):
        cases = [
            (400, b"unsupported path requested", "VictoriaTraces"),
            (401, b"no org id", "x-scope-orgid"),
            (401, b"missing x-honeycomb-dataset", "x-honeycomb-dataset"),
        ]
        for status, reason, hint in cases:
            with self.subTest(reason=reason):
                self.backend.answers = [status] * 4
                self.backend.reason = reason
                found = self.examine()
                self.assertIn(hint, found.hint or found.message)

    def test_other_encoding_hint_after_400(self):
        handler = self.backend.server.RequestHandlerClass
        original = handler.do_POST

        def like_victoriametrics(request):
            if "protobuf" not in request.headers.get("Content-Type", ""):
                request.rfile.read(int(request.headers.get("Content-Length") or 0))
                request.send_response(400)
                request.send_header("Content-Length", "0")
                request.end_headers()
                return
            original(request)

        self.settings.set_url("metrics", f"{self.backend.url}/opentelemetry/v1/metrics")
        with mock.patch.object(handler, "do_POST", like_victoriametrics):
            checks = doctor.examine([], self.settings, self.state, False, self.now)
        found = {c.name: c for c in checks}["metrics"]
        self.assertEqual(found.status, "fail")
        self.assertIn("metrics-encoding protobuf", found.hint)
        self.assertEqual(self.settings.encoding("metrics"), "json")

    def test_classic_honeycomb_needs_both_headers(self):
        error = sender.Unavailable("HTTP 401: missing x-honeycomb-dataset", 401)
        hint = doctor.advice("traces", error, "https://api.honeycomb.io/v1/traces")
        self.assertIn("`stintd config header set traces x-honeycomb-dataset --public DATASET`", hint)
        self.assertIn("x-honeycomb-team", hint)

    def test_victoria_and_collector_paths(self):
        error = sender.Refused('HTTP 400 Bad Request: unsupported path requested: "/v1/metrics"', 400)
        self.assertIn("/opentelemetry/v1/metrics", doctor.advice("metrics", error, "http://localhost:8428/v1/metrics"))
        self.assertIn("/insert/opentelemetry/v1/traces", doctor.advice("traces", error, "http://localhost:10428/v1/traces"))
        missing = sender.Unavailable("HTTP 404", 404)
        self.assertIn("metrics pipeline", doctor.advice("metrics", missing, "http://localhost:4318/v1/metrics"))

    def test_hosted_hints_use_domain_suffix(self):
        error = sender.Unavailable("HTTP 401", 401)
        self.assertIn("x-honeycomb-team", doctor.advice("traces", error, "https://api.honeycomb.io/v1/traces"))
        self.assertNotIn("honeycomb", doctor.advice("traces", error, "https://honeycomb.io.example/v1/traces") or "")
        self.assertIn("signoz-ingestion-key", doctor.advice("traces", error, "https://ingest.eu.signoz.cloud/v1/traces"))
        self.assertIn("INSTANCE_ID", doctor.advice("metrics", error, "https://otlp-gateway-prod.grafana.net/otlp/v1/metrics"))
        missing = sender.Unavailable("HTTP 404", 404)
        self.assertIn("/otlp/v1/traces", doctor.advice("traces", missing, "https://otlp-gateway-prod.grafana.net/otlp/v1/traces"))
        self.assertIn("Jaeger", doctor.advice("metrics", missing, "http://localhost:4318/v1/metrics"))

    def test_http_error_is_not_given_tls_advice(self):
        error = sender.Unavailable("HTTP 429 API key usage limit exceeded", 429)
        hint = doctor.advice("traces", error, "https://tempo.example/v1/traces")
        self.assertIn("limiting", hint)
        self.assertNotIn("CA certificate", hint or "")

    def test_short_public_header_keeps_encoding_hint(self):
        self.settings.set_header("traces", "x-scope-orgid", "1", public=True)
        handler = self.backend.server.RequestHandlerClass

        def refuse_json(request):
            request.rfile.read(int(request.headers.get("Content-Length") or 0))
            answer = b"json encoding isn't supported"
            request.send_response(415)
            request.send_header("Content-Type", "text/plain")
            request.send_header("Content-Length", str(len(answer)))
            request.end_headers()
            request.wfile.write(answer)

        with mock.patch.object(handler, "do_POST", refuse_json):
            found = self.examine()
        self.assertIn("protobuf", found.hint or found.message)

    def test_cut_off_secret_is_not_shown(self):
        secret = 'syn"thetic\\secret'
        self.settings.set_header("traces", "x-key", secret)
        for echo in (secret, json.dumps(secret)[1:-1]):
            with self.subTest(echo=echo):
                self.backend.answers = [401]
                self.backend.reason = _echo_reply(secret, echo, 9)
                found = self.examine()
                self.assertEqual(found.status, "fail")
                self.assertTrue(found.message.endswith("bad key [redacted]"), found.message)

    def test_tls_hints_come_before_is_it_running(self):
        error = sender.Unavailable("certificate verify failed: unable to get local issuer certificate")
        self.assertIn("ca-file", doctor.advice("traces", error, "https://tempo.example/v1/traces"))
        mismatch = sender.Unavailable("certificate verify failed: Hostname mismatch")
        self.assertIn("another name", doctor.advice("traces", mismatch, "https://tempo.example/v1/traces"))
        strict = sender.Unavailable("certificate verify failed: Missing Authority Key Identifier")
        self.assertIn("Reissue", doctor.advice("traces", strict, "https://tempo.example/v1/traces"))

    def test_http_ca_file_is_reported_unused(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(folder))
        self.settings.set_ca_file("traces", str(_write_ca(folder)))
        found = self.examine()
        self.assertEqual(found.status, "warn")
        self.assertIn("unused", found.hint)

    def test_probe_does_not_change_settings_or_store_activity(self):
        before = (self.settings.directory / "config.json").read_text()
        self.examine()
        self.assertEqual((self.settings.directory / "config.json").read_text(), before)
        self.assertFalse((self.state / "state.db").exists())


class CustomCA(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.ca, self.cert, self.key = _write_server(self.folder, "localhost")
        self.other_ca, _, _ = _write_server(self.folder / "other", "localhost")
        self.seen = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.seen.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, self.key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"https://localhost:{self.server.server_port}/v1/traces"

    def test_trusted_untrusted_wrong_name_missing_and_renewed(self):
        trusted = Backend(self.url, ca_file=str(self.ca))
        self.assertIsNone(sender.post(trusted, b'{"resourceSpans":[]}'))
        with self.assertRaises(sender.Unavailable):
            sender.post(Backend(self.url, ca_file=str(self.other_ca)), b'{"resourceSpans":[]}')
        with self.assertRaises(sender.Unavailable) as raised:
            sender.post(Backend(self.url.replace("localhost", "127.0.0.1"), ca_file=str(self.ca)),
                        b'{"resourceSpans":[]}')
        self.assertTrue(raised.exception)
        with self.assertRaises(sender.Unavailable):
            sender.post(Backend(self.url, ca_file=str(self.folder / "missing.pem")), b'{"resourceSpans":[]}')
        # A renewed CA written to the same path is loaded on the next request.
        renewed, cert, key = _write_server(self.folder / "renewed", "localhost")
        self.ca.write_bytes(renewed.read_bytes())
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        renewed_server = ThreadingHTTPServer(("127.0.0.1", 0), self.server.RequestHandlerClass)
        renewed_server.socket = context.wrap_socket(renewed_server.socket, server_side=True)
        threading.Thread(target=renewed_server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(renewed_server.server_close)
        self.addCleanup(renewed_server.shutdown)
        url = f"https://localhost:{renewed_server.server_port}/v1/traces"
        self.assertIsNone(sender.post(Backend(url, ca_file=str(self.ca)), b'{"resourceSpans":[]}'))


class Masking(unittest.TestCase):
    def test_honeycomb_and_signoz_headers_are_masked(self):
        self.assertEqual(mask.mask("x-honeycomb-team: made-up-key-value"), "x-honeycomb-team: [REDACTED]")
        self.assertEqual(mask.mask("signoz-ingestion-key: made-up-key-value"), "signoz-ingestion-key: [REDACTED]")
        cleaned = json.loads(mask.prepare_data('{"x-honeycomb-team": "made-up-key-value"}'))
        self.assertEqual(cleaned["x-honeycomb-team"], "[REDACTED]")


def _write_ca(folder):
    folder.mkdir(parents=True, exist_ok=True)
    key, cert = folder / "ca.key", folder / "ca.pem"
    subprocess.check_call([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout", str(key), "-out", str(cert),
        "-days", "1", "-nodes", "-subj", "/CN=stintd-test-ca",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        "-addext", "subjectKeyIdentifier=hash",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return cert


def _write_server(folder, name):
    folder.mkdir(parents=True, exist_ok=True)
    ca = _write_ca(folder)
    key, csr, cert = folder / "server.key", folder / "server.csr", folder / "server.pem"
    subprocess.check_call([
        "openssl", "req", "-newkey", "rsa:2048", "-keyout", str(key), "-out", str(csr),
        "-nodes", "-subj", f"/CN={name}",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ext = folder / "ext.cnf"
    ext.write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        f"subjectAltName=DNS:{name}\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid,issuer\n"
    )
    subprocess.check_call([
        "openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca), "-CAkey", str(folder / "ca.key"),
        "-CAcreateserial", "-out", str(cert), "-days", "1", "-extfile", str(ext),
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return ca, cert, key
