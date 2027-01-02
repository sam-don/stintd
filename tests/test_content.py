"""Optional content export, secret masking, and content extraction across agents."""

import contextlib
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import cli, doctor, mask, otlp, platforms, sender, service
from stintd.claude_transcript import Claude, parse as parse_claude
from stintd.events import ModelCall, Tokens, ToolCall, Turn, filter_content
from stintd.settings import Settings
from stintd.sync import open_store, sync
from stintd import store as store_module, sync as sync_module
from stintd.transcript import as_json_text
from test_agents import AgyHome, GrokHome, answered, used
from test_apps import GrokBuild
from test_opencode_cowork import OpenCodeCase, tool as oc_tool
from test_sync import AFTER, SyncCase, attributes


class SecretMasking(unittest.TestCase):
    def test_known_provider_tokens_and_keys(self):
        secrets = [
            "sk-ant-api03-1234567890abcdefABCDEF",
            "sk-proj-1234567890abcdefghijKLMN",
            "sk-1234567890abcdef1234567890abcdef",
            "xai-1234567890abcdefghijKLMN",
            "ghp_1234567890abcdefghijKLMN",
            "github_pat_1234567890abcdefghijKLMN",
            "glpat-1234567890abcdefghij",
            "AKIA1234567890ABCDEF",
            "AIzaSyA1234567890abcdefghijklmnopqrstuv",
            "ya29.a0AfH6SMBx1234567890abcdefghij",
            "xoxb-1234567890-1234567890-abcdef",
            "https://hooks.slack.com/services/T12345/B67890/abcdefghij12345",
            "sk_live_1234567890abcdef1234",
            "whsec_1234567890abcdef1234",
            "glsa_1234567890abcdefghij_1234",
            "npm_1234567890abcdefghij1234",
            "pypi-1234567890abcdefghij1234",
            "hf_1234567890abcdefghij1234",
            "SG.1234567890abcdef.1234567890abcdef",
            "lin_api_1234567890abcdefghij1234",
            "tskey-auth-1234567890abcdef",
            "hvs.1234567890abcdefghij1234",
            "dop_v1_" + "a" * 64,
            "AGE-SECRET-KEY-1QQQQQQQQQQQQQQQQQQQQQQQ",
            "stintd_otlp_" + "a1-_" * 11,
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature12345",
        ]
        for secret in secrets:
            with self.subTest(secret=secret[:16]):
                masked = mask.mask(f"found {secret} here")
                self.assertNotIn(secret, masked)
                self.assertEqual(masked, "found [REDACTED] here")

    def test_the_receivers_token_after_percent_encoding(self):
        # Each of these ends in a letter or digit, right before the token.
        token = "stintd_otlp_" + "a1-_" * 11
        for before in ("foo%20", "Authorization%3DBearer%20", "token%3D", "token%3A", "%22", "%2C"):
            with self.subTest(before=before):
                self.assertEqual(mask.mask(f"{before}{token} here"), f"{before}[REDACTED] here")

    def test_pem_private_keys_whole_and_truncated(self):
        pem = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmU=\n-----END OPENSSH PRIVATE KEY-----"
        self.assertEqual(mask.mask(f"key:\n{pem}\ndone"), "key:\n[REDACTED]\ndone")
        truncated = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA1234567890abcdef"
        self.assertEqual(mask.mask(truncated), "[REDACTED]")

    def test_urls_headers_and_assignments(self):
        self.assertEqual(
            mask.mask("postgres://admin:supersecret@db.internal:5432/app"),
            "postgres://admin:[REDACTED]@db.internal:5432/app",
        )
        # Normal URLs with ports are left alone.
        self.assertEqual(mask.mask("http://localhost:4318/v1/traces"), "http://localhost:4318/v1/traces")
        self.assertEqual(mask.mask("Authorization: Bearer my-secret-bearer-token-1234"), "Authorization: Bearer [REDACTED]")
        self.assertEqual(mask.mask("OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer%20my-token"),
                         "OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer%20[REDACTED]")
        self.assertEqual(mask.mask("Authorization: Basic dXNlcjpwYXNzMTIzNA=="), "Authorization: Basic [REDACTED]")
        self.assertEqual(mask.mask("X-API-Key: mysecretapikey99"), "X-API-Key: [REDACTED]")
        # JSON stays valid JSON after masking.
        raw = json.dumps({"api_key": "topsecretvalue", "model": "opus", "output_tokens": 500})
        cleaned = json.loads(mask.mask(raw))
        self.assertEqual(cleaned, {"api_key": "[REDACTED]", "model": "opus", "output_tokens": 500})
        self.assertEqual(mask.mask("DATABASE_PASSWORD=hunter2\nexport CLIENT_SECRET='abc123def'\n"),
                         "DATABASE_PASSWORD=[REDACTED]\nexport CLIENT_SECRET='[REDACTED]'\n")
        self.assertEqual(mask.mask("curl --password hunter2 --token=mysecret99 https://example.com"),
                         "curl --password [REDACTED] --token=[REDACTED] https://example.com")

    def test_normal_code_and_placeholders_are_preserved(self):
        safe = [
            "output_tokens = 1234",
            "password = None",
            "api_key: string",
            'const secret = process.env.API_SECRET',
            "DATABASE_PASSWORD=$DB_PASS",
            '{"password": "<your-password>", "enabled": true}',
            "token_count = 42",
            "password = getpass.getpass()",
            'password = read("db")',
            'password = "${DB_PASS}"',
            'password = "$db_pass"',
            "Basic understanding of basic authentication",
        ]
        for line in safe:
            with self.subTest(line=line):
                self.assertEqual(mask.mask(line), line)

    def test_truncation_masks_secrets_straddling_the_cut(self):
        secret = "sk-ant-api03-secretvalue1234567890"
        text = "a" * 100 + " " + secret + " " + "b" * 100
        prepared = mask.prepare(text, limit=110)
        self.assertNotIn("secretvalue", prepared)
        self.assertNotIn("sk-ant-", prepared)
        self.assertTrue(prepared.endswith(mask.TRUNCATED))

    def test_tool_data_is_masked_inside_json(self):
        secret = "hunter2secret"
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA1234567890\nABCDEF"
        for value in (
            f'export DB_PASSWORD="{secret}"',
            f'echo "DB_PASSWORD={secret}"',
            f"A=1\nDB_PASSWORD={secret}\nB=2",
            json.dumps({"password": secret}),
            "echo " + json.dumps(json.dumps({"password": secret})),
            f'mysql --password "{secret}"',
            f'curl -H "Authorization: Bearer {secret}" https://x.example',
            f'curl -H "X-Api-Key: {secret}" https://x.example',
            f'curl -u "bob:{secret}" https://x.example',
            pem,
        ):
            with self.subTest(value=value):
                encoded = json.dumps({"command": value, "edits": [{"text": value}]}, ensure_ascii=False)
                cleaned = mask.prepare_data(encoded)
                for hidden in (secret, "MIIEpA", "ABCDEF"):
                    self.assertNotIn(hidden, cleaned)
                found = json.loads(cleaned)
                self.assertIn("[REDACTED]", found["command"])
                self.assertEqual(found["command"], found["edits"][0]["text"])
                # Also when it cannot be decoded, such as JSON after other text.
                loose = mask.prepare_data("log: " + encoded)
                for hidden in (secret, "MIIEpA", "ABCDEF"):
                    self.assertNotIn(hidden, loose)

    def test_tool_data_fields_and_formatting(self):
        fields = {"token": "abcdef", "Cookie": "a=bcdef", "passwords": 2, "password": ["abcdef"], "max_tokens": "many"}
        self.assertEqual(json.loads(mask.prepare_data(json.dumps(fields))), {
            "token": "[REDACTED]", "Cookie": "[REDACTED]", "passwords": 2, "password": ["[REDACTED]"], "max_tokens": "many",
        })
        for untouched in ('{\n  "b": 1.50,\n  "a": "x"\n}', "[not json", "plain", '{"a": ""}'):
            self.assertEqual(mask.prepare_data(untouched), untouched)
        self.assertIsNone(mask.prepare_data(None))
        long = mask.prepare_data(json.dumps({"password": "hunter2secret", "z": "y" * 50_000}))
        self.assertNotIn("hunter2secret", long)
        self.assertEqual(len(long), mask.MAX_CONTENT_CHARS + len(mask.TRUNCATED))

    def test_more_shapes_of_secrets(self):
        for text, expected in (
            ("redis://:hunter2@cache:6379", "redis://:[REDACTED]@cache:6379"),
            ("TOKEN=abcdef123", "TOKEN=[REDACTED]"),
            ("VAULT_TOKEN: abcdef123456", "VAULT_TOKEN: [REDACTED]"),
            ("password=84619273", "password=[REDACTED]"),
            ('{"password":"$ecretPass99"}', '{"password":"[REDACTED]"}'),
            ("password=Zx(9kqwerty", "password=[REDACTED]"),
            ("--password 'my pass word'", "--password '[REDACTED]'"),
            ("sent Basic dXNlcjpwYXNzMTIzNA== to it", "sent Basic [REDACTED] to it"),
            ("MY_TOKEN=abcdef123", "MY_TOKEN=[REDACTED]"),
            ('{"token": "abcdef123"}', '{"token": "[REDACTED]"}'),
            ('{"password": "it\'s-hunter2"}', '{"password": "[REDACTED]"}'),
            (r'{"password": "ab\"cdefg"}', '{"password": "[REDACTED]"}'),
            ('password="hunter2\nnext', 'password="[REDACTED]\nnext'),
            ("curl -s -u bob:hunter2 https://x.example", "curl -s -u bob:[REDACTED] https://x.example"),
            ("Cookie: session=abcdef; id=5\nHost: x", "Cookie: [REDACTED]\nHost: x"),
        ):
            with self.subTest(text=text):
                self.assertEqual(mask.mask(text), expected)

    def test_no_half_secret_when_masking_shortens_the_text(self):
        pem = "-----BEGIN PRIVATE KEY-----\n" + "A" * 6000 + "\n-----END PRIVATE KEY-----\n"
        secret = "ghp_" + "Z9" * 18
        # The part that is read ends in the middle of the secret.
        padding = mask.MAX_CONTENT_CHARS + mask.SCAN_MARGIN - len(pem) - 12
        text = pem + ("x " * padding)[:padding - 1] + " " + secret + " tail" * 2000
        self.assertNotIn("ghp_", mask.prepare(text))

    def test_linear_time_on_repetitive_input(self):
        nasty = "password=" + "a" * 50_000 + "\n" + "Bearer " + "x" * 50_000
        start = time.monotonic()
        mask.prepare(nasty)
        self.assertLess(time.monotonic() - start, 0.5)
        for piece in ("\\", '\\"', "curl ", "curl -u a", 'password="', "password=\\", "token", "a.", "cookie: a="):
            with self.subTest(piece=piece):
                start = time.monotonic()
                mask.prepare(piece * (30_000 // len(piece)))
                self.assertLess(time.monotonic() - start, 0.5)


class PrivacyModesAndExport(SyncCase):
    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, XDG_CONFIG_HOME=str(self.state)):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                return cli.main(["config", *args]), out.getvalue(), err.getvalue()

    def test_config_content_modes_and_warnings(self):
        code, out, _ = self.cli()
        self.assertEqual(code, 0)
        self.assertIn("content      metadata_only", out)
        self.cli("set", "traces-url", "https://tempo.example/v1/traces")
        code, _, err = self.cli("set", "content", "no_tool_content")
        self.assertEqual(code, 0)
        self.assertIn("https://tempo.example/v1/traces", err)
        self.assertIn("no_tool_content", err)
        self.assertEqual(Settings(self.state / "stintd").content(), "no_tool_content")
        # Changing traces-url while content is enabled reminds the user.
        code, _, err = self.cli("set", "traces-url", "https://other.example/v1/traces")
        self.assertEqual(code, 0)
        self.assertIn("https://other.example/v1/traces", err)
        self.assertEqual(self.cli("unset", "content")[0], 0)
        self.assertEqual(Settings(self.state / "stintd").content(), "metadata_only")

    def test_otlp_modes_and_secret_masking(self):
        turn = Turn("claude", "s1", "t1", "human", 1, 2, "completed",
                    title="Fix sk-ant-api03-1234567890abcdef",
                    prompt="Use postgres://u:hunter2@db/app")
        call = ModelCall("claude", "s1", "t1", "m1", "claude-opus-5-6", 1, 2, True, False, "end_turn",
                         Tokens(input=1, output=1), output="Token is ghp_1234567890abcdefghijKLMN")
        tool = ToolCall("claude", "s1", "t1", "x1", "m1", "Bash", 1, 2, False,
                        input='{"command":"echo x","api_key":"supersecret123"}',
                        output="Authorization: Bearer verysecrettoken123456")

        # metadata_only strips all content.
        for event in (turn, call, tool):
            attrs = attributes(otlp.span(event, content="metadata_only"))
            for key in ("stintd.session.title", "gen_ai.input.messages", "gen_ai.output.messages",
                        "gen_ai.tool.call.arguments", "gen_ai.tool.call.result"):
                self.assertNotIn(key, attrs)

        # no_tool_content sends title, prompt, reply (all masked), never tool data.
        t_attrs = attributes(otlp.span(turn, content="no_tool_content"))
        self.assertEqual(t_attrs["stintd.session.title"], "Fix [REDACTED]")
        self.assertEqual(json.loads(t_attrs["gen_ai.input.messages"]),
                         [{"role": "user", "parts": [{"type": "text", "content": "Use postgres://u:[REDACTED]@db/app"}]}])
        c_attrs = attributes(otlp.span(call, content="no_tool_content"))
        self.assertEqual(json.loads(c_attrs["gen_ai.output.messages"]),
                         [{"role": "assistant", "parts": [{"type": "text", "content": "Token is [REDACTED]"}]}])
        x_attrs = attributes(otlp.span(tool, content="no_tool_content"))
        self.assertNotIn("gen_ai.tool.call.arguments", x_attrs)
        self.assertNotIn("gen_ai.tool.call.result", x_attrs)

        # full also sends masked tool arguments and result.
        x_full = attributes(otlp.span(tool, content="full"))
        self.assertEqual(json.loads(x_full["gen_ai.tool.call.arguments"]),
                         {"command": "echo x", "api_key": "[REDACTED]"})
        self.assertEqual(x_full["gen_ai.tool.call.result"], "Authorization: Bearer [REDACTED]")
        with self.assertRaises(ValueError):
            filter_content(turn, "invalid")

    def test_sync_respects_content_modes(self):
        for mode, expect_prompt, expect_tool in (
            ("metadata_only", False, False),
            ("no_tool_content", True, False),
            ("full", True, True),
        ):
            with self.subTest(mode=mode):
                state = self.state / mode
                self.backend.traces.clear()
                sync([Claude(self.config)],
                     otlp_backend := Settings(state).backend("traces", f"{self.backend.url}/v1/traces"),
                     None, state, lambda: self.now, content=mode)
                self.assertIsNotNone(otlp_backend)
                sent = json.dumps(self.backend.traces, ensure_ascii=False)
                self.assertEqual("Main session" in sent, expect_prompt)
                self.assertEqual("Größe prüfen" in sent, expect_prompt)
                self.assertEqual("I will look." in sent, expect_prompt)
                self.assertEqual("wc -c a.txt" in sent, expect_tool)
                self.assertEqual("gen_ai.tool.call.arguments" in sent, expect_tool)
                self.assertEqual("gen_ai.tool.call.result" in sent, expect_tool)

    def test_service_reloads_content_mode_live(self):
        settings = Settings(self.state / "settings")
        settings.set_url("traces", f"{self.backend.url}/v1/traces")
        store = open_store(self.state, AFTER)
        self.addCleanup(store.close)
        watcher = platforms.watcher()
        self.addCleanup(watcher.close)
        running = service.Service([Claude(self.config)], settings, store, watcher, lambda: self.now, [].append)
        running.work()
        self.assertEqual(running.collector.content, "metadata_only")
        self.assertNotIn("I will look.", json.dumps(self.backend.traces))
        settings.set_content("full")
        running.file_events()
        self.assertEqual(running.collector.content, "full")
        path = self.config / "projects" / "demo" / "session-main.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write("\n" + json.dumps({
                "type": "assistant", "timestamp": "2026-01-02T12:00:00Z",
                "message": {"id": "after-toggle", "model": "claude-opus-5-6", "stop_reason": "end_turn",
                            "content": [{"type": "text", "text": "Reply with sk-ant-api03-1234567890abcdef"}],
                            "usage": {"output_tokens": 5}},
            }) + "\n")
        self.now += 2 * 1_000_000_000
        running.file_events()
        self.now += 2 * 1_000_000_000
        running.work()
        sent = json.dumps(self.backend.traces)
        self.assertIn("Reply with [REDACTED]", sent)
        self.assertNotIn("sk-ant-api03", sent)

    def queue_content(self, store):
        store.record([("f", (1, 1), [
            Turn("claude", "s", "t", "human", 1, 2, "completed", title="A TITLE", prompt="A PROMPT"),
            ModelCall("claude", "s", "t", "m", "opus", 1, 2, True, False, "end_turn", None, output="A REPLY"),
            ToolCall("claude", "s", "t", "x", "m", "Bash", 1, 2, False, input="AN INPUT", output="A RESULT"),
        ])], AFTER, content="full")

    def test_stricter_mode_applies_to_waiting_traces(self):
        messages, tools = ("A TITLE", "A PROMPT", "A REPLY"), ("AN INPUT", "A RESULT")
        settings = Settings(self.state / "settings")
        settings.set_content("full")
        store = open_store(self.state, AFTER)
        self.addCleanup(store.close)
        watcher = platforms.watcher()
        self.addCleanup(watcher.close)
        self.queue_content(store)
        running = service.Service([], settings, store, watcher, lambda: AFTER, [].append)
        before = json.loads(store.next_trace(AFTER)[1])
        for mode, kept, gone in (
            ("full", messages + tools, ()),
            ("no_tool_content", messages, tools),
            (None, (), messages + tools),
        ):
            with self.subTest(mode=mode):
                settings.set_content(mode)
                running.file_events()
                body = store.next_trace(AFTER)[1].decode()
                for text in kept:
                    self.assertIn(text, body)
                for text in gone:
                    self.assertNotIn(text, body)
        spans = lambda payload: payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual([s["spanId"] for s in spans(json.loads(body))], [s["spanId"] for s in spans(before)])
        self.assertIn("gen_ai.tool.name", body)
        self.assertEqual(store.waiting_spans(), 3)

    def test_mode_changed_while_stopped_applies_to_waiting_traces(self):
        for start in ("sync", "service"):
            with self.subTest(start=start):
                state = self.state / start
                store = open_store(state, AFTER)
                self.queue_content(store)
                if start == "sync":
                    store.close()
                    sync([], None, None, state, lambda: AFTER)
                    store = open_store(state, AFTER)
                else:
                    watcher = platforms.watcher()
                    self.addCleanup(watcher.close)
                    service.Service([], Settings(state / "settings"), store, watcher, lambda: AFTER, [].append)
                self.addCleanup(store.close)
                body = store.next_trace(AFTER)[1]
                self.assertNotIn(b"A PROMPT", body)
                self.assertNotIn(b"A RESULT", body)

    def big_tools(self, count, letter="x"):
        return [ToolCall("claude", "s", "t", f"{letter}{i}", "m", "Bash", 1, 2, False, input="in" * 9000, output="é" * 16_000)
                for i in range(count)]

    def backend_address(self):
        settings = Settings(self.state / "address")
        settings.set_url("traces", f"{self.backend.url}/v1/traces")
        return settings.backend("traces")

    def test_requests_are_split_by_size(self):
        store = open_store(self.state, AFTER)
        self.addCleanup(store.close)
        store.record([("f", (1, 1), self.big_tools(30))], AFTER, content="full")
        rows = store.db.execute("SELECT body, spans FROM outbox").fetchall()
        self.assertGreater(len(rows), 2)
        self.assertLess(max(len(body) for body, _ in rows), 1_000_000)
        ids = []
        for body, count in rows:
            spans = json.loads(body)["resourceSpans"][0]["scopeSpans"][0]["spans"]
            self.assertEqual(len(spans), count)
            ids += [s["spanId"] for s in spans]
        self.assertEqual(len(set(ids)), 30)

    def test_a_request_that_is_too_large_is_sent_in_parts(self):
        store = open_store(self.state, AFTER)
        self.addCleanup(store.close)
        store.record([("f", (1, 1), self.big_tools(5))], AFTER, content="full")
        self.backend.answers = [413]
        self.assertEqual(sender.send_traces(store, self.backend_address(), lambda: AFTER), [])
        self.assertEqual([len(t["resourceSpans"][0]["scopeSpans"][0]["spans"]) for t in self.backend.traces], [2, 3])
        self.assertIn("gen_ai.tool.call.result", json.dumps(self.backend.traces))
        self.assertEqual((store.waiting_spans(), store.dropped_spans), (0, 0))
        # One span that is too large by itself loses its content, and only then is given up.
        self.backend.traces.clear()
        store.record([("g", (1, 1), self.big_tools(1, "y"))], AFTER, content="full")
        self.backend.answers = [413]
        self.assertEqual(sender.send_traces(store, self.backend_address(), lambda: AFTER), [])
        self.assertNotIn("gen_ai.tool.call.result", json.dumps(self.backend.traces))
        store.record([("h", (1, 1), self.big_tools(1, "z"))], AFTER, content="full")
        self.backend.answers = [413, 413]
        self.assertIn("dropped 1", sender.send_traces(store, self.backend_address(), lambda: AFTER)[0])
        self.assertEqual((store.waiting_spans(), store.dropped_spans), (0, 1))

    def test_a_full_queue_loses_content_before_spans(self):
        store = open_store(self.state, AFTER)
        self.addCleanup(store.close)
        with mock.patch.object(store_module, "MAX_OUTBOX_BYTES", 2_000_000):
            store.record([("f", (1, 1), self.big_tools(60))], AFTER, content="full")
        self.assertEqual((store.waiting_spans(), store.dropped_spans), (60, 0))
        bodies = [b for b, in store.db.execute("SELECT body FROM outbox ORDER BY id")]
        self.assertLessEqual(sum(map(len, bodies)), 2_000_000)
        self.assertNotIn(b"gen_ai.tool.call.result", bodies[0])
        self.assertIn(b"gen_ai.tool.call.result", bodies[-1])

    def test_a_long_history_is_sent_while_it_is_saved(self):
        sync([Claude(self.config)], self.backend_address(), None, self.state / "once", lambda: self.now, content="full")
        once = {s["spanId"]: s for s in self.backend.spans()}
        for answers, early in (([], True), ([503], False)):
            with self.subTest(answers=answers):
                self.backend.traces.clear()
                self.backend.paths.clear()
                self.backend.answers = list(answers)
                directory = self.state / f"groups{early}"
                with mock.patch.object(sync_module, "GROUP_EVENTS", 1):
                    sync([Claude(self.config)], self.backend_address(), None, directory, lambda: self.now, content="full")
                if early:
                    self.assertGreater(len(self.backend.traces), 1)
                else:
                    # After a failure it does not wait for the backend at every group.
                    self.assertLessEqual(len(self.backend.paths), 1 + 10)
                    self.now += 3600 * 1_000_000_000
                    sync([Claude(self.config)], self.backend_address(), None, directory, lambda: self.now, content="full")
                self.assertEqual({s["spanId"]: s for s in self.backend.spans()}, once)
                self.assertEqual(len(self.backend.spans()), len(once))

    def test_doctor_checks_content_setting(self):
        settings = Settings(self.state / "settings")
        settings.set_url("traces", f"{self.backend.url}/v1/traces")
        settings.set_content("no_tool_content")
        checks = {c.name: c for c in doctor.examine([Claude(self.config)], settings, self.state, False, AFTER)}
        self.assertEqual(checks["traces"].status, "ok")
        self.assertIn("sending no_tool_content", checks["traces"].message)
        (settings.directory / "config.json").write_text(json.dumps({
            "traces_url": f"{self.backend.url}/v1/traces", "content": "bogus",
        }))
        checks = {c.name: c for c in doctor.examine([Claude(self.config)], settings, self.state, False, AFTER)}
        self.assertEqual(checks["traces"].status, "fail")


class AgentContentExtraction(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)

    def test_claude_titles_and_content_modes(self):
        rows = [
            {"type": "summary", "summary": "Fallback summary"},
            {"type": "ai-title", "aiTitle": "AI title"},
            {"type": "custom-title", "customTitle": "Renamed title"},
            {"type": "user", "timestamp": "2026-01-02T03:00:00Z", "promptId": "p1", "turnOrigin": "human",
             "message": {"content": "Hello"}},
            {"type": "assistant", "timestamp": "2026-01-02T03:00:01Z",
             "message": {"id": "m1", "model": "claude-opus-5-6", "stop_reason": "tool_use",
                         "content": [{"type": "text", "text": "Running"},
                                     {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}],
                         "usage": {"output_tokens": 5}}},
            {"type": "user", "timestamp": "2026-01-02T03:00:02Z", "promptId": "p1",
             "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "file.py"}]}},
        ]
        lines = [json.dumps(r) for r in rows]
        full = parse_claude(lines, "s", content="full")
        self.assertEqual((full.turns[0].title, full.turns[0].prompt), ("Renamed title", "Hello"))
        self.assertEqual(full.model_calls[0].output, "Running")
        self.assertEqual((full.tool_calls[0].input, full.tool_calls[0].output), ('{"command":"ls"}', "file.py"))
        no_tools = parse_claude(lines, "s", content="no_tool_content")
        self.assertEqual((no_tools.turns[0].title, no_tools.turns[0].prompt, no_tools.model_calls[0].output),
                         ("Renamed title", "Hello", "Running"))
        self.assertEqual((no_tools.tool_calls[0].input, no_tools.tool_calls[0].output), (None, None))
        meta = parse_claude(lines, "s", content="metadata_only")
        self.assertIsNone(meta.turns[0].title)
        self.assertIsNone(meta.turns[0].prompt)
        self.assertIsNone(meta.model_calls[0].output)
        self.assertIsNone(meta.tool_calls[0].input)

    def test_long_content_is_cut_when_read(self):
        long = "word " * 100_000
        rows = [
            {"type": "user", "timestamp": "2026-01-02T03:00:00Z", "promptId": "p1", "turnOrigin": "human",
             "message": {"content": long}},
            {"type": "assistant", "timestamp": "2026-01-02T03:00:01Z",
             "message": {"id": "m1", "model": "claude-opus-5-6", "stop_reason": "tool_use",
                         "content": [{"type": "text", "text": long},
                                     {"type": "tool_use", "id": "t1", "name": "Write", "input": {
                                         "content": long, "a": {"password": "hunter2secret"}, "more": [[]] * 50_000}}],
                         "usage": {"output_tokens": 5}}},
            {"type": "user", "timestamp": "2026-01-02T03:00:02Z", "promptId": "p1",
             "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": long}]}},
        ]
        found = parse_claude([json.dumps(r) for r in rows], "s", content="full")
        tool = found.tool_calls[0]
        for text in (found.turns[0].prompt, found.model_calls[0].output, tool.output):
            self.assertEqual(text, long[:mask.READ_CHARS])
            # What is sent is the same as if all of it had been read.
            self.assertEqual(mask.prepare(text), mask.prepare(long))
        self.assertLess(len(tool.input), mask.READ_CHARS + 100)
        self.assertEqual(json.loads(tool.input)["a"], {"password": "hunter2secret"})
        sent = mask.prepare_data(tool.input)
        self.assertNotIn("hunter2secret", sent)
        self.assertTrue(sent.endswith(mask.TRUNCATED))
        self.assertLess(len(as_json_text([[]] * 100_000)), 4 * mask.READ_CHARS)

    def test_antigravity_content_and_isolation(self):
        agy = AgyHome(self.temp / "agy")
        agy.ask("main", 0, 0, text="Check build")
        agy.model("main", 1, 1, ["run_command", "read_file"])
        agy.add("main", 2, "GENERIC", 2, content="ok output")
        agy.add("main", 3, "GENERIC", 3, status="ERROR", error="missing file")
        path = agy.log("main")

        full = agy.source.read(path, content="full")
        self.assertEqual(full.turns[0].prompt, "Check build")
        self.assertEqual(full.model_calls[0].output, "SECRET reply")
        self.assertEqual([(t.input, t.output) for t in full.tool_calls],
                         [('{"x":"SECRET"}', "ok output"), ('{"x":"SECRET"}', "missing file")])

        no_tools = agy.source.follow(path, content="no_tool_content")
        out = no_tools.update()
        self.assertEqual((out.turns[0].prompt, out.model_calls[0].output), ("Check build", "SECRET reply"))
        self.assertEqual([(t.input, t.output) for t in out.tool_calls], [(None, None), (None, None)])
        self.assertNotIn("ok output", repr(vars(no_tools)))
        self.assertNotIn("missing file", repr(vars(no_tools)))

    def test_grok_cli_content_and_title(self):
        grok = GrokHome(self.temp / "grok")
        folder = grok.save(
            "s1",
            [("t1", 1000, [("a", 2000, 3000)])],
            messages=[used("a", "Shell"), answered("a", "Shell")],
            usage=[("t1", 10, 1, 100, 0, 10)],
        )
        (folder / "meta.json").write_text(json.dumps({"title": "Fix tests"}))

        full = grok.source.read(folder, content="full")
        self.assertEqual((full.turns[0].title, full.turns[0].prompt), ("Fix tests", "SECRET"))
        self.assertEqual(full.model_calls[0].output, "SECRET")
        self.assertEqual((full.tool_calls[0].input, full.tool_calls[0].output), ("SECRET", "SECRET"))

        no_tools = grok.source.follow(folder, content="no_tool_content")
        out = no_tools.update()
        self.assertEqual((out.turns[0].title, out.turns[0].prompt, out.model_calls[0].output),
                         ("Fix tests", "SECRET", "SECRET"))
        self.assertEqual((out.tool_calls[0].input, out.tool_calls[0].output), (None, None))
        # Forgetting drops content from memory.
        no_tools.forget(out.events())
        self.assertEqual(no_tools.turns[next(iter(no_tools.turns))].prompt, None)

        # CLI `stintd events --content` works for Grok too.
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(cli.main(["events", "--content", str(folder)]), 0)
        self.assertIn("Fix tests", stdout.getvalue())
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(cli.main(["events", str(folder)]), 0)
        self.assertNotIn("Fix tests", stdout.getvalue())
        self.assertNotIn("SECRET", stdout.getvalue())

    def test_grok_app_content_and_title(self):
        case = GrokBuild()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.ask("a", "q", 1000, text="Inspect logs")
        case.tool("a", "t1", 2000, 3000, "read_file_v2")
        case.message("a", "end", 4000, text="All clear", turnDurationMs=4000)
        case.about("a")

        full = case.source.read(case.path, content="full")
        self.assertEqual((full.turns[0].title, full.turns[0].prompt), ("SECRET", "Inspect logs"))
        self.assertEqual(full.model_calls[0].output, "All clear")
        self.assertEqual((full.tool_calls[0].input, full.tool_calls[0].output), ("SECRET", "SECRET"))

        no_tools = case.source.read(case.path, content="no_tool_content")
        self.assertEqual((no_tools.turns[0].title, no_tools.turns[0].prompt, no_tools.model_calls[0].output),
                         ("SECRET", "Inspect logs", "All clear"))
        self.assertEqual((no_tools.tool_calls[0].input, no_tools.tool_calls[0].output), (None, None))

    def test_opencode_content_and_title(self):
        case = OpenCodeCase()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.session("a")
        with closing(sqlite3.connect(case.path)) as db, db:
            db.execute("ALTER TABLE session_v2 ADD COLUMN title text")
            db.execute("UPDATE session_v2 SET title = 'Refactor parser' WHERE id = 'a'")
        case.ask("a", 0)
        part = oc_tool("c1", "shell", 200, 300, "completed")
        part["state"]["content"] = [
            {"type": "text", "text": "all passed"}, {"type": "file", "uri": "data:SECRET"}, {"type": "text", "text": "in 2s"},
        ]
        err_part = oc_tool("c2", "read", 400, 500, "error")
        case.reply("a", 100, 600, "stop", parts=[part, err_part])
        case.row("a", "compaction", 700, 800, status="completed", model={"id": "qwen"}, summary="Summary text",
                 tokens={"input": 5, "output": 2, "cache": {}})
        case.idle("a", 900)

        full = case.source.read(case.path, content="full")
        self.assertEqual((full.turns[0].title, full.turns[0].prompt), ("Refactor parser", "SECRET"))
        self.assertEqual([c.output for c in full.model_calls], ["SECRET", "Summary text"])
        self.assertEqual([(t.input, t.output) for t in full.tool_calls],
                         [('{"x":"SECRET"}', "all passed\nin 2s"), ('{"x":"SECRET"}', "SECRET")])

        no_tools = case.source.read(case.path, content="no_tool_content")
        self.assertEqual((no_tools.turns[0].title, no_tools.turns[0].prompt), ("Refactor parser", "SECRET"))
        self.assertEqual([(t.input, t.output) for t in no_tools.tool_calls], [(None, None), (None, None)])


if __name__ == "__main__":
    unittest.main()
