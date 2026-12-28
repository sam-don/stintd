"""Project path export privacy. Every path here is made up."""

import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stintd import cli, doctor, otlp, sender, service
from stintd.claude_transcript import Claude, encode_folder
from stintd.events import ModelCall, Tokens, ToolCall, Turn
from stintd.settings import Settings
from stintd.store import Store
from stintd.sync import open_store, sync
from stintd.watcher import Watcher
from test_sync import AFTER, HOUR, SyncCase, attributes

MARKER = "synthproj9xq"
PROJECT = f"/work/{MARKER}"
HOME_USER = "synthuser9xq"
HOME = f"/home/{HOME_USER}"
READY = AFTER + HOUR

# Default traces from the base branch, when project_path is unset.
DEFAULT_TRACE_HASHES = {
    "metadata_only": "20218edaba52976e1ef15264cb82c40d29d41e92d5cf196b10c0d31b80d4d467",
    "no_tool_content": "8d59862abad90d5a74d650c44491b2e9b49a97dc304c197c79ceeab77ddd3569",
    "full": "fb93b4acf7465168cfa2bea64946b13f73301dec8789019718a3d6962167efef",
}
SYNTHETIC_DEFAULT = "1e6698dda34847016873f73f371a0d3ed4ec2365fb77b61aade1abbbe56f38e6"


def turn(project=PROJECT, **more):
    values = dict(agent="claude", session_id="s", id="t", origin="human", start_ns=AFTER, end_ns=AFTER,
                  outcome="completed", project=project, title="A TITLE", prompt=f"open {PROJECT}")
    values.update(more)
    return Turn(**values)


def call(project=PROJECT, **more):
    values = dict(agent="claude", session_id="s", turn_id="t", id="m", model="opus", start_ns=AFTER, end_ns=AFTER,
                  complete=True, error=False, stop_reason="end_turn", tokens=Tokens(input=1, output=1),
                  project=project, output=f"in {PROJECT}")
    values.update(more)
    return ModelCall(**values)


def tool():
    return ToolCall("claude", "s", "t", "x", "m", "Bash", AFTER, AFTER, False,
                    input=f'{{"path":"{PROJECT}"}}', output=PROJECT)


def events(project=PROJECT):
    return [turn(project), call(project), tool()]


def span_attrs(body):
    payload = json.loads(body)
    found = []
    for resource in payload["resourceSpans"]:
        for scope in resource["scopeSpans"]:
            for item in scope["spans"]:
                found.append((item["spanId"], attributes(item), item))
    return found


class ProjectExport(unittest.TestCase):
    def test_modes_on_turn_spans_only(self):
        item = turn()
        none = attributes(otlp.span(item, project_path="none"))
        folder = attributes(otlp.span(item, project_path="folder"))
        full = attributes(otlp.span(item, project_path="full"))
        self.assertNotIn("stintd.project.name", none)
        self.assertNotIn("stintd.project.path", none)
        self.assertEqual(folder["stintd.project.name"], MARKER)
        self.assertNotIn("stintd.project.path", folder)
        self.assertEqual(full["stintd.project.name"], MARKER)
        self.assertEqual(full["stintd.project.path"], PROJECT)
        for event in (call(), tool()):
            attrs = attributes(otlp.span(event, content="full", project_path="full"))
            self.assertNotIn("stintd.project.name", attrs)
            self.assertNotIn("stintd.project.path", attrs)
        self.assertEqual(otlp.span(item)["spanId"], otlp.span(item, project_path="full")["spanId"])
        self.assertEqual(otlp.span(item)["traceId"], otlp.span(item, project_path="full")["traceId"])

    def test_unknown_project_stays_unknown(self):
        attrs = attributes(otlp.span(turn(project=None), project_path="full"))
        self.assertNotIn("stintd.project.name", attrs)
        self.assertNotIn("stintd.project.path", attrs)

    def test_home_folder_and_root(self):
        with mock.patch.dict(os.environ, HOME=HOME):
            home = attributes(otlp.span(turn(HOME), project_path="folder"))
            self.assertEqual(home["stintd.project.name"], "~")
            self.assertNotIn(HOME_USER, json.dumps(home))
            root = attributes(otlp.span(turn("/"), project_path="folder"))
            self.assertNotIn("stintd.project.name", root)
            full_root = attributes(otlp.span(turn("/"), project_path="full"))
            self.assertNotIn("stintd.project.name", full_root)
            self.assertEqual(full_root["stintd.project.path"], "/")
            under = attributes(otlp.span(turn(f"{HOME}/{MARKER}"), project_path="folder"))
            self.assertEqual(under["stintd.project.name"], MARKER)
            self.assertNotIn(HOME_USER, json.dumps(under))

    def test_values_are_masked(self):
        secret = "sk-ant-api03-1234567890abcdef"
        path = f"/work/{secret}"
        attrs = attributes(otlp.span(turn(path), project_path="full"))
        self.assertEqual(attrs["stintd.project.name"], "[REDACTED]")
        self.assertNotIn(secret, attrs["stintd.project.path"])

    def test_default_traces_match_the_base_branch(self):
        from stintd.claude_transcript import Claude
        from stintd.store import ready_at

        fixtures = Path(__file__).parent / "fixtures" / "claude"
        found = []
        for path in (fixtures / "projects" / "demo").rglob("*.jsonl"):
            found.extend(Claude(fixtures).read(path, content="full").events())
        found = [event for event in found if ready_at(event) is not None]
        for content, expected in DEFAULT_TRACE_HASHES.items():
            digest = hashlib.sha256()
            for body, count in otlp.traces(found, "host", content=content):
                digest.update(body)
                digest.update(str(count).encode())
            self.assertEqual(digest.hexdigest(), expected, content)
        synthetic = [
            Turn("claude", "s1", "t1", "human", 1, 2, "completed", project=PROJECT),
            ModelCall("claude", "s1", "t1", "m1", "opus", 1, 2, True, False, "end_turn",
                      Tokens(input=1, output=1), project=PROJECT),
            ToolCall("claude", "s1", "t1", "x1", "m1", "Bash", 1, 2, False),
        ]
        body, _ = next(otlp.traces(synthetic, "host"))
        self.assertEqual(hashlib.sha256(body).hexdigest(), SYNTHETIC_DEFAULT)
        self.assertNotIn(b"stintd.project", body)
        self.assertNotIn(PROJECT.encode(), body)
        self.assertNotIn(MARKER.encode(), body)


class ProjectQueueAndSend(SyncCase):
    def store(self, name="state"):
        saved = open_store(self.state / name, AFTER)
        self.addCleanup(saved.close)
        return saved

    def queue(self, saved, content="full", project_path="full", project=PROJECT):
        saved.record([("f", (1, 1), events(project))], READY, content=content, project_path=project_path)

    def raw_requests(self):
        return [item["body"] for item in self.backend.requests]

    def test_none_and_metadata_only_never_send_the_project(self):
        settings = Settings(self.state / "settings")
        settings.set_url("traces", f"{self.backend.url}/v1/traces")
        settings.set_url("metrics", f"{self.backend.url}/v1/metrics")
        saved = self.store()
        self.queue(saved, content="metadata_only", project_path="none")
        sender.send_traces(saved, settings.backend("traces"), lambda: READY)
        sender.send_metrics(saved, settings.backend("metrics"), lambda: READY)
        self.assertTrue(self.backend.requests)
        encoded = encode_folder(PROJECT).encode()
        for body in self.raw_requests():
            self.assertNotIn(PROJECT.encode(), body)
            self.assertNotIn(MARKER.encode(), body)
            self.assertNotIn(encoded, body)
            self.assertNotIn(b"stintd.project", body)

    def test_all_content_and_project_combinations(self):
        for content in ("metadata_only", "no_tool_content", "full"):
            for project_path in ("none", "folder", "full"):
                with self.subTest(content=content, project_path=project_path):
                    body, _ = next(otlp.traces(events(), "host", content=content, project_path=project_path))
                    spans = span_attrs(body)
                    turn_attrs = next(attrs for _, attrs, item in spans if item["name"].startswith("invoke_agent"))
                    others = [attrs for _, attrs, item in spans if not item["name"].startswith("invoke_agent")]
                    self.assertEqual("stintd.project.name" in turn_attrs, project_path != "none")
                    self.assertEqual("stintd.project.path" in turn_attrs, project_path == "full")
                    if project_path != "none":
                        self.assertEqual(turn_attrs["stintd.project.name"], MARKER)
                    if project_path == "full":
                        self.assertEqual(turn_attrs["stintd.project.path"], PROJECT)
                    for attrs in others:
                        self.assertNotIn("stintd.project.name", attrs)
                        self.assertNotIn("stintd.project.path", attrs)
                    text = body.decode()
                    self.assertEqual("A TITLE" in text, content != "metadata_only")
                    self.assertEqual("gen_ai.tool.call.arguments" in text, content == "full")
                    metrics = otlp.metrics([], "host", READY)
                    self.assertNotIn(b"stintd.project", metrics)
                    self.assertNotIn(PROJECT.encode(), metrics)

    def test_queued_downgrade_keeps_ids_and_counts(self):
        saved = self.store()
        self.queue(saved, content="metadata_only", project_path="full")
        before = json.loads(saved.next_trace(READY)[1])
        ids = [item["spanId"] for item in before["resourceSpans"][0]["scopeSpans"][0]["spans"]]
        count = saved.waiting_spans()
        saved.limit("metadata_only", "folder")
        folder = saved.next_trace(READY)[1]
        self.assertIn(b"stintd.project.name", folder)
        self.assertNotIn(b"stintd.project.path", folder)
        self.assertNotIn(PROJECT.encode(), folder)
        saved.limit("metadata_only", "none")
        none = saved.next_trace(READY)[1]
        self.assertNotIn(b"stintd.project", none)
        after = json.loads(none)
        self.assertEqual([item["spanId"] for item in after["resourceSpans"][0]["scopeSpans"][0]["spans"]], ids)
        self.assertEqual(saved.waiting_spans(), count)
        saved.limit("metadata_only", "full")
        self.assertNotIn(b"stintd.project", saved.next_trace(READY)[1])

    def test_change_while_stopped_applies_through_sync_and_service(self):
        for start in ("sync", "service"):
            with self.subTest(start=start):
                state = self.state / start
                saved = open_store(state, AFTER)
                self.queue(saved, content="metadata_only", project_path="full")
                settings = Settings(state / "settings")
                settings.set_project_path("none")
                if start == "sync":
                    saved.close()
                    sync([], None, None, state, lambda: READY, project_path="none")
                    saved = open_store(state, AFTER)
                else:
                    watcher = Watcher()
                    self.addCleanup(watcher.close)
                    service.Service([], settings, saved, watcher, lambda: READY, [].append)
                self.addCleanup(saved.close)
                body = saved.next_trace(READY)[1]
                self.assertNotIn(b"stintd.project", body)
                self.assertNotIn(PROJECT.encode(), body)

    def test_change_during_a_multi_request_send(self):
        settings = Settings(self.state / "settings")
        settings.set_url("traces", f"{self.backend.url}/v1/traces")
        settings.set_project_path("full")
        saved = self.store()
        with mock.patch("stintd.store.SPANS_PER_REQUEST", 1):
            saved.record([("f", (1, 1), [
                turn(id="t1"), call(id="m1", turn_id="t1"),
                turn(id="t2"), call(id="m2", turn_id="t2"),
                turn(id="t3"), call(id="m3", turn_id="t3"),
            ])], READY, content="metadata_only", project_path="full")
        self.assertGreater(saved.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)
        watcher = Watcher()
        self.addCleanup(watcher.close)
        running = service.Service([], settings, saved, watcher, lambda: READY, [].append)
        original = sender.post
        seen = []

        def post(backend, body):
            seen.append(body)
            if len(seen) == 1:
                settings.set_project_path("none")
            return original(backend, body)

        with mock.patch("stintd.sender.post", post):
            running.send(READY)
        self.assertGreaterEqual(len(seen), 2)
        self.assertIn(PROJECT.encode(), seen[0])
        for body in seen[1:]:
            self.assertNotIn(PROJECT.encode(), body)
            self.assertNotIn(b"stintd.project.path", body)
            self.assertNotIn(b"stintd.project.name", body)

    def test_full_queue_and_too_large_keep_the_allowed_project(self):
        saved = self.store()
        self.queue(saved, content="full", project_path="folder")
        saved.limit_content("metadata_only")
        body = saved.next_trace(READY)[1]
        self.assertIn(b"stintd.project.name", body)
        self.assertNotIn(b"A TITLE", body)
        limited = otlp.smaller(body)
        self.assertTrue(limited)
        # A single span that is still too large loses content, not the allowed project.
        one, _ = next(otlp.traces([turn()], "host", content="full", project_path="folder"))
        stripped = otlp.limit_content(one, "metadata_only")
        self.assertIn(b"stintd.project.name", stripped)
        self.assertNotIn(b"A TITLE", stripped)

    def test_local_history_keeps_the_full_path(self):
        saved = self.store()
        self.queue(saved, content="metadata_only", project_path="none")
        row = saved.db.execute("SELECT project FROM turns WHERE id = 't'").fetchone()
        self.assertEqual(row[0], PROJECT)
        self.assertNotIn(PROJECT.encode(), saved.next_trace(READY)[1])


class ProjectCommands(SyncCase):
    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, XDG_CONFIG_HOME=str(self.state)):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                return cli.main(["config", *args]), out.getvalue(), err.getvalue()

    def test_set_unset_invalid_and_listing(self):
        code, out, _ = self.cli()
        self.assertEqual(code, 0)
        self.assertIn("project-path none", out)
        self.cli("set", "traces-url", "https://tempo.example/v1/traces")
        code, _, err = self.cli("set", "project-path", "folder")
        self.assertEqual(code, 0)
        self.assertIn("https://tempo.example/v1/traces", err)
        self.assertEqual(Settings(self.state / "stintd").project_path(), "folder")
        code, _, err = self.cli("set", "project-path", "full")
        self.assertEqual(code, 0)
        self.assertIn("full", err)
        code, _, err = self.cli("set", "project-path", "path")
        self.assertEqual(code, 1)
        self.assertIn("project-path must be one of", err)
        self.cli("set", "content", "full")
        code, _, err = self.cli("set", "project-path", "none")
        self.assertEqual(code, 0)
        self.assertIn("can still contain paths", err)
        self.assertEqual(self.cli("unset", "project-path")[0], 0)
        self.assertEqual(Settings(self.state / "stintd").project_path(), "none")
        saved = json.loads((self.state / "stintd" / "config.json").read_text())
        self.assertNotIn("project_path", saved)

    def test_unknown_key_is_not_flagged(self):
        settings = Settings(self.state / "stintd")
        settings.set_project_path("folder")
        config = settings.load()
        self.assertEqual(config.project_path, "folder")
        self.assertFalse(any("project_path" in warning for warning in config.warnings))
        settings.directory.joinpath("config.json").write_text(json.dumps({"future": 1, "project_path": "full"}))
        config = settings.load()
        self.assertEqual(config.project_path, "full")
        self.assertIn("unknown setting future", config.warnings)
        self.assertFalse(any("project_path" in warning for warning in config.warnings))

    def test_doctor_shows_the_project_mode(self):
        settings = Settings(self.state / "settings")
        settings.set_url("traces", f"{self.backend.url}/v1/traces")
        settings.set_project_path("folder")
        checks = {c.name: c for c in doctor.examine([Claude(self.config)], settings, self.state, False, AFTER)}
        self.assertEqual(checks["project-path"].message, "folder")
        self.assertIn("project folder", checks["traces"].message)

    def test_events_without_content_keep_project_null(self):
        stdout = io.StringIO()
        path = self.config / "projects" / "demo" / "session-main.jsonl"
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(cli.main(["events", str(path)]), 0)
        for line in stdout.getvalue().splitlines():
            event = json.loads(line)
            if "project" in event:
                self.assertIsNone(event["project"])
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(cli.main(["events", "--content", str(path)]), 0)
        projects = {json.loads(line).get("project") for line in stdout.getvalue().splitlines() if '"project"' in line}
        self.assertIn("/work/demo", projects)


if __name__ == "__main__":
    unittest.main()
