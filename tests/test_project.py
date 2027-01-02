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

import isolated  # noqa: F401
from stintd import cli, doctor, otlp, platforms, sender, service
from stintd import store as store_module
from stintd.claude_transcript import Claude, encode_folder
from stintd.events import ModelCall, Tokens, ToolCall, Turn
from stintd.settings import Settings, file_stamp
from stintd.sync import open_store, sync
from test_sync import AFTER, HOUR, SyncCase, attributes

MARKER = "synthproj9xq"
PROJECT = f"/work/{MARKER}"
HOME_USER = "synthuser9xq"
HOME = f"/home/{HOME_USER}"
READY = AFTER + HOUR

# Default traces from the base branch, when project_path is unset.
# Paths are sorted so the digest does not depend on directory order.
DEFAULT_TRACE_HASHES = {
    "metadata_only": "fd5da271ffa277087ae0c7f295b5d80b48af3fcb20b5cb3ba5a33c86ec1680eb",
    "no_tool_content": "9e526740279d2b0631b7ff150468d31f86a5ea5c1fc235e23d5191d29d8f825a",
    "full": "a7e4aab85d1e6bed86891c0846d4ef6aa4742389cad7be3d9792f30d37c544cd",
}
SYNTHETIC_DEFAULT = "3b27d161b14ae42855c9e3d135509ab0371819b944e89594f7f15597f7e4c7bb"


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
            dotted = attributes(otlp.span(turn(f"{HOME}/."), project_path="folder"))
            self.assertEqual(dotted["stintd.project.name"], "~")
            self.assertNotIn(HOME_USER, json.dumps(dotted))

    def test_home_symlink_uses_the_resolved_folder(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # On macOS, the folder for temporary files is behind a link itself.
        top = Path(temp.name).resolve()
        real = top / HOME_USER
        real.mkdir()
        link = top / "home-link"
        link.symlink_to(real)
        with mock.patch.dict(os.environ, HOME=str(link)):
            recorded = attributes(otlp.span(turn(str(real)), project_path="folder"))
            self.assertEqual(recorded["stintd.project.name"], "~")
            self.assertNotIn(HOME_USER, json.dumps(recorded))
            via_link = attributes(otlp.span(turn(str(link)), project_path="folder"))
            self.assertEqual(via_link["stintd.project.name"], "~")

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
        for path in sorted((fixtures / "projects" / "demo").rglob("*.jsonl")):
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

    def test_metrics_never_include_the_project(self):
        settings = Settings(self.state / "settings")
        settings.set_url("metrics", f"{self.backend.url}/v1/metrics")
        for content in ("metadata_only", "no_tool_content", "full"):
            for project_path in ("none", "folder", "full"):
                with self.subTest(content=content, project_path=project_path):
                    self.backend.metrics.clear()
                    self.backend.requests.clear()
                    saved = self.store(f"{content}-{project_path}")
                    self.queue(saved, content=content, project_path=project_path)
                    self.assertTrue(saved.counters())
                    sender.send_metrics(saved, settings.backend("metrics"), lambda: READY)
                    self.assertTrue(self.backend.metrics)
                    for request in self.backend.requests:
                        self.assertNotIn(b"stintd.project", request["body"])
                        self.assertNotIn(PROJECT.encode(), request["body"])
                        self.assertNotIn(MARKER.encode(), request["body"])
                    encoded = json.dumps(self.backend.metrics)
                    self.assertNotIn("stintd.project", encoded)
                    self.assertNotIn(PROJECT, encoded)
                    self.assertNotIn(MARKER, encoded)

    def test_queued_downgrade_keeps_ids_and_counts(self):
        saved = self.store()
        self.queue(saved, content="metadata_only", project_path="full")
        before = json.loads(saved.next_trace(READY)[1])
        ids = [item["spanId"] for item in before["resourceSpans"][0]["scopeSpans"][0]["spans"]]
        count = saved.waiting_spans()
        saved.rewrite_waiting("metadata_only", "folder", saved.host, saved.attributes, READY)
        folder = saved.next_trace(READY)[1]
        self.assertIn(b"stintd.project.name", folder)
        self.assertNotIn(b"stintd.project.path", folder)
        self.assertNotIn(PROJECT.encode(), folder)
        saved.rewrite_waiting("metadata_only", "none", saved.host, saved.attributes, READY)
        none = saved.next_trace(READY)[1]
        self.assertNotIn(b"stintd.project", none)
        after = json.loads(none)
        self.assertEqual([item["spanId"] for item in after["resourceSpans"][0]["scopeSpans"][0]["spans"]], ids)
        self.assertEqual(saved.waiting_spans(), count)
        saved.rewrite_waiting("metadata_only", "full", saved.host, saved.attributes, READY)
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
                    watcher = platforms.watcher()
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
        watcher = platforms.watcher()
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

    def test_full_queue_keeps_the_allowed_project(self):
        saved = self.store()
        tools = [
            ToolCall("claude", "s", "t", f"x{i}", "m", "Bash", AFTER, AFTER, False,
                     input="in" * 9000, output="é" * 16_000)
            for i in range(60)
        ]
        with mock.patch.object(store_module, "MAX_OUTBOX_BYTES", 2_000_000):
            saved.record(
                [("f", (1, 1), [turn(), call(), *tools])], READY, content="full", project_path="folder",
            )
        bodies = [body for body, in saved.db.execute("SELECT body FROM outbox ORDER BY id")]
        self.assertTrue(bodies)
        self.assertLessEqual(sum(map(len, bodies)), 2_000_000)
        self.assertEqual(saved.dropped_spans, 0)
        joined = b"".join(bodies)
        self.assertIn(b"stintd.project.name", joined)
        self.assertIn(MARKER.encode(), joined)
        self.assertNotIn(PROJECT.encode(), joined)
        self.assertNotIn(b"A TITLE", bodies[0])
        self.assertNotIn(b"gen_ai.tool.call.result", bodies[0])

    def test_too_large_span_keeps_the_allowed_project(self):
        saved = self.store()
        huge = turn(prompt="x" * 80_000, title="A TITLE")
        saved.record([("f", (1, 1), [huge])], READY, content="full", project_path="folder")
        row_id, body, spans, _ = saved.next_trace(READY)
        self.assertEqual(spans, 1)
        self.assertIn(b"A TITLE", body)
        self.assertTrue(saved.trace_too_large(row_id, body))
        smaller = saved.next_trace(READY)[1]
        self.assertIn(b"stintd.project.name", smaller)
        self.assertIn(MARKER.encode(), smaller)
        self.assertNotIn(PROJECT.encode(), smaller)
        self.assertNotIn(b"A TITLE", smaller)

    def test_identity_content_and_project_change_together(self):
        saved = self.store()
        self.queue(saved, content="full", project_path="full")
        saved.rewrite_waiting("metadata_only", "none", "new-host", {"team": "synth"}, READY)
        body = saved.next_trace(READY)[1]
        payload = json.loads(body)
        keys = {
            item["key"]: item["value"]["stringValue"]
            for item in payload["resourceSpans"][0]["resource"]["attributes"]
        }
        self.assertEqual(keys["host.name"], "new-host")
        self.assertEqual(keys["team"], "synth")
        self.assertNotIn(b"A TITLE", body)
        self.assertNotIn(b"stintd.project", body)
        self.assertNotIn(PROJECT.encode(), body)
        self.assertEqual(saved.host, "new-host")

    def test_sync_stop_leaves_waiting_data(self):
        settings = Settings(self.state / "settings")
        settings.set_url("traces", f"{self.backend.url}/v1/traces")
        settings.set_url("metrics", f"{self.backend.url}/v1/metrics")
        saved = self.store()
        self.queue(saved, content="metadata_only", project_path="none")
        waiting = saved.waiting_spans()
        self.assertGreater(waiting, 0)
        self.assertTrue(saved.counters())
        saved.close()
        new, left, problems = sync(
            [], settings.backend("traces"), settings.backend("metrics"),
            self.state / "state", lambda: READY, stop=lambda: True,
        )
        self.assertEqual((new, problems), (0, []))
        self.assertEqual(left, waiting)
        self.assertEqual(self.backend.traces, [])
        self.assertEqual(self.backend.metrics, [])

    def test_send_early_pauses_then_resumes(self):
        settings = Settings(self.state / "settings")
        settings.set_url("traces", f"{self.backend.url}/v1/traces")
        settings.set_project_path("full")
        saved = self.store()
        self.queue(saved, content="metadata_only", project_path="full")
        watcher = platforms.watcher()
        self.addCleanup(watcher.close)
        running = service.Service([], settings, saved, watcher, lambda: READY, [].append)
        settings.set_project_path("none")
        running.send_early()
        self.assertEqual(self.backend.traces, [])
        self.assertGreater(saved.waiting_spans(), 0)
        running.load_settings()
        running.send_early()
        self.assertTrue(self.backend.traces)
        sent = json.dumps(self.backend.traces)
        self.assertNotIn(PROJECT, sent)
        self.assertNotIn("stintd.project", sent)

    def test_change_during_loading_is_seen(self):
        settings = Settings(self.state / "settings")
        settings.set_url("traces", f"{self.backend.url}/v1/traces")
        settings.set_project_path("full")
        saved = self.store()
        self.queue(saved, content="metadata_only", project_path="full")
        watcher = platforms.watcher()
        self.addCleanup(watcher.close)
        running = service.Service([], settings, saved, watcher, lambda: READY, [].append)
        original = settings.load

        def load():
            config = original()
            settings.set_project_path("none")
            return config

        with mock.patch.object(settings, "load", load):
            running.load_settings()
        self.assertTrue(running.settings_changed())
        self.assertEqual(running.config.project_path, "full")
        running.send(READY)
        self.assertTrue(self.backend.traces)
        sent = json.dumps(self.backend.traces)
        self.assertNotIn(PROJECT, sent)
        self.assertNotIn("stintd.project.path", sent)
        self.assertFalse(running.settings_changed())

    def test_metrics_follow_an_address_changed_while_sending(self):
        other = type(self.backend)()
        self.addCleanup(other.close)
        settings = Settings(self.state / "settings")
        settings.set_url("traces", f"{self.backend.url}/v1/traces")
        settings.set_url("metrics", f"{self.backend.url}/v1/metrics")
        saved = self.store()
        self.queue(saved, content="metadata_only", project_path="none")
        watcher = platforms.watcher()
        self.addCleanup(watcher.close)
        running = service.Service([], settings, saved, watcher, lambda: READY, [].append)
        original = sender.post

        def post(backend, body):
            if b"resourceSpans" in body:
                settings.set_url("metrics", f"{other.url}/v1/metrics")
            return original(backend, body)

        with mock.patch("stintd.sender.post", post):
            running.send(READY)
        self.assertTrue(self.backend.traces)
        self.assertEqual(self.backend.metrics, [])
        self.assertTrue(other.metrics)
        encoded = json.dumps(other.metrics)
        self.assertNotIn("stintd.project", encoded)
        self.assertNotIn(PROJECT, encoded)

    def test_unreadable_settings_count_as_a_change(self):
        self.state.mkdir(parents=True, exist_ok=True)
        folder = self.state / "locked"
        folder.mkdir()
        path = folder / "config.json"
        path.write_text("{}", encoding="utf-8")
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o700)
        stamp = file_stamp(path)
        self.assertEqual(stamp[0], "error")
        self.assertIsInstance(stamp[1], int)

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
        self.assertIn("Project folder name (folder) will be sent to", err)
        self.assertIn("https://tempo.example/v1/traces", err)
        self.assertEqual(Settings(self.state / "stintd").project_path(), "folder")
        code, _, err = self.cli("set", "project-path", "full")
        self.assertEqual(code, 0)
        self.assertIn("Project path (full) will be sent to", err)
        code, _, err = self.cli("set", "project-path", "path")
        self.assertEqual(code, 1)
        self.assertIn("project-path must be one of", err)
        code, _, err = self.cli("set", "content", "full")
        self.assertEqual(code, 0)
        self.assertIn("can still contain paths", err)
        code, _, err = self.cli("set", "traces-url", "https://tempo.example/v1/traces")
        self.assertEqual(code, 0)
        self.assertIn("can still contain paths", err)
        code, _, err = self.cli("set", "project-path", "folder")
        self.assertEqual(code, 0)
        self.assertIn("Project folder name (folder) will be sent to", err)
        self.assertIn("can still contain paths", err)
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

    def test_sync_says_when_settings_changed(self):
        config = self.state / "stintd"
        settings = Settings(config)
        settings.set_url("traces", f"{self.backend.url}/v1/traces")
        settings.set_url("metrics", f"{self.backend.url}/v1/metrics")
        config.joinpath("config.json").write_text(json.dumps({
            "traces_url": f"{self.backend.url}/v1/traces",
            "metrics_url": f"{self.backend.url}/v1/metrics",
            "sources": {name: {"enabled": False} for name in
                        ("claude", "claude-cowork", "antigravity", "antigravity-app", "antigravity-acp",
                         "grok", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")},
        }))
        state = self.state / "xdg-state" / "stintd"
        saved = open_store(state, AFTER)
        saved.record([("f", (1, 1), events())], READY, content="metadata_only", project_path="none")
        saved.close()
        original = sender.post

        def post(backend, body):
            settings.set_project_path("folder")
            return original(backend, body)

        out, err = io.StringIO(), io.StringIO()
        env = {"XDG_CONFIG_HOME": str(self.state), "XDG_STATE_HOME": str(self.state / "xdg-state")}
        with mock.patch.dict(os.environ, env), mock.patch("stintd.sender.post", post):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["sync"])
        self.assertEqual(code, 1)
        self.assertIn("settings changed, so some data was not sent", err.getvalue())
        self.assertIn("stintd sync", err.getvalue())


if __name__ == "__main__":
    unittest.main()
