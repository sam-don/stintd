import contextlib
import io
import json
import os
import socket
import unittest
from unittest import mock

import isolated  # noqa: F401
from stintd import cli, doctor
from stintd.claude_transcript import Claude
from stintd.grok import Grok
from stintd.settings import Settings
from stintd.store import SECOND, Store
from stintd.sync import only_one
from test_agents import files_under
from test_sync import SyncCase


class Doctor(SyncCase):
    def setUp(self):
        super().setUp()
        self.settings = Settings(self.state / "settings")
        self.temp = self.config.parent

    def connect(self):
        for name in ("traces", "metrics"):
            self.settings.set_url(name, f"{self.backend.url}/v1/{name}")

    def examine(self, sources=None, installed=False):
        sources = [Claude(self.config)] if sources is None else sources
        self.checks = doctor.examine(sources, self.settings, self.state, installed, self.now + 90 * SECOND)
        return {c.name: c for c in self.checks}

    def test_all_is_well(self):
        self.connect()
        self.install()
        self.sync()
        before = files_under(self.temp)
        sent = len(self.backend.spans()), len(self.backend.metrics)
        with only_one(self.state):
            found = self.examine()
        self.assertEqual({n: c.status for n, c in found.items() if n != "prices"},
                         {n: "ok" for n in found if n != "prices"}, doctor.to_text(self.checks))
        self.assertEqual(found["prices"].status, "off")
        self.assertIn("last sent 1m ago", found["traces"].message)
        self.assertIn("project none", found["traces"].message)
        self.assertIn("last sent 1m ago", found["metrics"].message)
        # It sends a request with nothing in it, and leaves no files.
        self.assertEqual(len(self.backend.spans()), sent[0])
        self.assertEqual(self.backend.metrics[sent[1]:], [{"resourceMetrics": []}])
        self.assertEqual(files_under(self.temp), before)

    def test_a_new_computer(self):
        found = self.examine([Claude(self.temp / "none")])
        self.assertEqual({n: c.status for n, c in found.items()},
                         {"settings": "ok", "prices": "off", "project-path": "ok", "claude": "off", "service": "warn", "saved": "off",
                          "traces": "off", "metrics": "off"})
        self.assertEqual(found["project-path"].message, "none")
        self.assertTrue(doctor.healthy(self.checks))
        self.assertFalse((self.state / "state.db").exists())
        self.assertFalse((self.state / "lock").exists())

    def test_answers_and_what_to_do(self):
        self.connect()
        for status, expected, hint in ((401, "fail", "config login"), (404, "fail", "path"), (302, "fail", "redirects"),
                                       (503, "fail", None), (400, "warn", None)):
            with self.subTest(status=status):
                # A 400 also tries the other encoding once for each signal.
                self.backend.answers = [status] * 4
                found = self.examine()
                for name in ("traces", "metrics"):
                    self.assertEqual(found[name].status, expected)
                    self.assertIn(hint or "", found[name].hint or "")
                if status == 400:
                    self.assertIn("kept until", found["traces"].hint)
                    self.assertIn("normal", found["metrics"].hint)
        self.assertNotIn("GET /elsewhere", self.backend.paths)

    def test_nothing_is_listening(self):
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            self.settings.set_url("traces", f"http://127.0.0.1:{unused.getsockname()[1]}/v1/traces?key=hunter2")
            found = self.examine()["traces"]
        self.assertEqual((found.status, found.hint), ("fail", "Is it running, and is the address right?"))
        self.assertNotIn("hunter2", doctor.to_text(self.checks))

    def test_swapped_addresses(self):
        with self.assertRaisesRegex(ValueError, "one for metrics"):
            self.settings.set_url("traces", f"{self.backend.url}/api/v1/otlp/v1/metrics/")
        self.settings.directory.mkdir(parents=True, exist_ok=True)
        (self.settings.directory / "config.json").write_text(json.dumps({"metrics_url": f"{self.backend.url}/v1/traces"}))
        self.assertEqual(self.examine()["metrics"].status, "fail")
        self.assertEqual(self.backend.paths, [])

    def test_https_by_mistake(self):
        self.settings.set_url("traces", self.backend.url.replace("http", "https") + "/v1/traces")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIn("Try http", self.examine()["traces"].hint)

    def test_a_web_page_is_not_success(self):
        self.connect()
        handler = self.backend.server.RequestHandlerClass

        def page(request):
            request.rfile.read(int(request.headers["Content-Length"]))
            request.send_response(200)
            request.end_headers()
            request.wfile.write(b"\n<!doctype html>")

        with mock.patch.object(handler, "do_POST", page):
            self.assertEqual(self.examine()["traces"].status, "fail")
            _, waiting, problems = self.sync()
        self.assertGreater(waiting, 0)
        self.assertIn("web page", problems[0])

    def test_the_service_and_its_queue(self):
        self.assertEqual(self.examine(installed=True)["service"].status, "fail")
        self.backend.answers = [503]
        self.sync(metrics=False)
        self.assertIn("1 failed", self.examine()["saved"].message)
        self.now += 3600 * SECOND
        # After a successful send, a 400 is treated as bad data and dropped.
        self.sync(metrics=False)
        saved = Store(self.state / "state.db", "host", self.now)
        saved.db.execute(
            "INSERT INTO outbox (body, spans) VALUES (?, 1)",
            (b'{"resourceSpans":[{"scopeSpans":[{"spans":[{"name":"made-up"}]}]}]}',),
        )
        saved.close()
        self.backend.answers = [400]
        self.sync(metrics=False)
        self.assertIn("dropped", self.examine()["saved"].message)
        (self.state / "state.db").write_bytes(b"x" * 5000)
        self.assertEqual(self.examine()["saved"].status, "fail")

    def test_agents_that_cannot_be_read(self):
        folder = self.temp / "grok" / "agent-host" / "sessions" / "s"
        folder.mkdir(parents=True)
        (folder / "usage.json").write_text("{")
        project = self.config / "projects" / "demo"
        for path in project.rglob("*.jsonl"):
            path.write_text('{"type": "something new"}\n')
        found = self.examine([Claude(self.config), Grok(self.temp / "grok")])
        self.assertEqual((found["claude"].status, found["grok"].status), ("warn", "fail"))
        self.assertIn("format may have changed", found["claude"].hint)

    def test_broken_settings(self):
        self.connect()
        (self.settings.directory / "config.json").write_text("{")
        self.assertEqual({self.examine()[n].status for n in ("traces", "metrics")}, {"fail"})

    def test_the_command(self):
        nowhere = dict.fromkeys(("HOME", "GROK_HOME", "CODEX_HOME", "COPILOT_HOME", "GEMINI_CLI_HOME", "XDG_DATA_HOME"), "/nonexistent")
        env = {**nowhere, "CLAUDE_CONFIG_DIR": str(self.config), "XDG_CONFIG_HOME": str(self.temp / "c"),
               "XDG_STATE_HOME": str(self.temp / "s")}
        results = []
        for arguments in (["doctor"], ["doctor", "--json"]):
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as out:
                results.append((cli.main(arguments), out.getvalue()))
        self.assertIn("Start it with `stintd service install`", results[0][1])
        self.assertEqual((results[0][0], results[1][0], json.loads(results[1][1])["ok"]), (0, 0, True))


if __name__ == "__main__":
    unittest.main()
