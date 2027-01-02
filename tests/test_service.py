import contextlib
import io
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import test_sync
import isolated  # noqa: F401
import managing
import stintd
from stintd import claude_transcript, cli, feed, installing, platforms, service, store, systemd
from stintd.claude_transcript import Claude, Follower, find, parse, read
from stintd.events import without_content
from stintd.settings import Settings
from stintd.sync import Collector, open_store
from test_sync import AFTER, HOUR, SyncCase, attributes

SECOND = 1_000_000_000


def reply(message_id, when="2026-01-02T12:00:00Z"):
    return json.dumps({
        "type": "assistant", "timestamp": when,
        "message": {"id": message_id, "model": "claude-opus-5-6", "stop_reason": "end_turn", "content": [],
                    "usage": {"output_tokens": 1}},
    }) + "\n"


class Following(SyncCase):
    def setUp(self):
        super().setUp()
        self.path = self.config / "projects" / "demo" / "session-main.jsonl"

    def test_any_split_gives_the_same_events(self):
        for path in find(self.config):
            whole = path.read_bytes()
            expected = [without_content(e) for e in read(path).events()]
            for size in (1, 97, 1000):
                with self.subTest(path=path.name, size=size):
                    path.write_bytes(b"")
                    follower = Follower(path)
                    with path.open("ab") as handle:
                        for i in range(0, len(whole), size):
                            handle.write(whole[i : i + size])
                            handle.flush()
                            if size > 1 or i % 50 == 0:
                                follower.update()
                    self.assertEqual(follower.update().events(), expected)

    def test_only_new_lines_are_parsed(self):
        follower = Follower(self.path)
        self.path.write_bytes(self.path.read_bytes().rpartition(b"\n")[0] + b"\n")
        follower.update()
        with self.path.open("a") as handle:
            handle.write(reply("new"))
        with mock.patch.object(claude_transcript.json, "loads", wraps=json.loads) as loads:
            transcript = follower.update()
        self.assertEqual(loads.call_count, 1)
        self.assertIn("new", [c.id for c in transcript.model_calls])

    def test_forgetting_saved_events_changes_nothing(self):
        """Feed every fixture a line at a time, saving as it goes."""
        self.install()
        whole = {p: p.read_bytes().splitlines(keepends=True) for p in find(self.config)}
        for path in whole:
            path.write_bytes(b"")
        saved = open_store(self.state, self.now)
        self.addCleanup(saved.close)
        collector = Collector(saved, [Claude(self.config)])
        for path, lines in sorted(whole.items(), key=lambda item: "a-fork" in item[0].name):
            for line in lines:
                with path.open("ab") as handle:
                    handle.write(line)
                written = re.search(rb'"timestamp": "([^"]+)"', line)
                now = test_sync.parse_time(written[1].decode()) if written else now
                collector.collect(now, {path})
        for _ in range(2):
            collector.collect(self.now)
        in_steps = sorted(saved.db.execute("SELECT * FROM seen")), saved.counters()
        other = open_store(self.state / "other", test_sync.BEFORE)
        other.close()
        other = open_store(self.state / "other", self.now)
        self.addCleanup(other.close)
        Collector(other, [Claude(self.config)]).collect(self.now)
        self.assertEqual(in_steps[0], sorted(other.db.execute("SELECT * FROM seen")))
        totals = [{(c.name, *c.labels.values()): c.value for c in counters} for counters in (in_steps[1], other.counters())]
        self.assertEqual(*totals)
        main = collector.followers[self.path][0].parser
        self.assertLessEqual(len(main.calls), 2)

    def test_a_replaced_or_rewritten_file_is_read_again(self):
        def replace(text):
            new = self.path.with_suffix(".new")
            new.write_text(text)
            os.replace(new, self.path)

        same_size = reply("aaaa") + reply("bbbb")
        for name, change in (
            ("replaced", lambda: replace(same_size + reply("cccc"))),
            ("shorter", lambda: self.path.write_text(reply("dddd"))),
            ("same size", lambda: self.path.write_text(reply("eeee") + reply("ffff"))),
        ):
            with self.subTest(name):
                self.path.write_text(same_size)
                follower = Follower(self.path)
                follower.update()
                change()
                self.assertEqual(follower.update().events(), [without_content(e) for e in read(self.path).events()])

    def test_a_reply_is_not_finished_before_its_tool_call_appears(self):
        row = json.loads(reply("m"))
        row["message"]["stop_reason"] = "tool_use"
        self.assertFalse(parse([json.dumps(row)], "s").model_calls[0].complete)

    def test_a_late_description_of_a_subagent(self):
        path = self.config / "projects/demo/session-main/subagents/agent-left.jsonl"
        meta = path.with_suffix(".meta.json")
        text = meta.read_text()
        meta.unlink()
        follower = Follower(path)
        self.assertIsNone(follower.update().model_calls[0].parent_tool_id)
        meta.write_text(text)
        self.assertEqual(follower.update().model_calls[0].parent_tool_id, "t2")


class Loop(SyncCase):
    def setUp(self):
        super().setUp()
        self.install()
        self.settings = Settings(self.state / "settings")
        self.settings.set_url("traces", f"{self.backend.url}/v1/traces")
        self.settings.set_url("metrics", f"{self.backend.url}/v1/metrics")
        self.logged = []
        self.store = open_store(self.state, AFTER)
        self.addCleanup(self.store.close)
        self.watcher = platforms.watcher()
        self.addCleanup(self.watcher.close)
        self.service = service.Service(
            [Claude(self.config)], self.settings, self.store, self.watcher, lambda: self.now, self.logged.append
        )
        self.path = self.config / "projects" / "demo" / "session-main.jsonl"

    def step(self):
        """Do what is due now, then deliver any file events."""
        self.service.work()
        if select.select([self.watcher], [], [], 0)[0]:
            self.service.file_events()

    def run_until(self, end):
        """Move the clock like select() would, and count the wakeups."""
        steps = 0
        while (when := self.service.next_ns()) <= end:
            self.now = max(self.now, when)
            self.step()
            steps += 1
            self.assertLess(steps, 2000, "the service is spinning")
        self.now = end
        return steps

    def ids(self):
        return [attributes(s).get("gen_ai.response.id") for s in self.backend.spans()]

    def test_a_change_is_sent_soon(self):
        self.step()
        with self.path.open("a") as handle:
            handle.write("\n" + reply("fresh"))
        self.step()
        self.run_until(self.now + 2 * SECOND)
        self.assertEqual(self.ids().count("fresh"), 1)

    def test_idle_means_asleep(self):
        self.step()
        self.run_until(self.now + 60 * SECOND)
        # Once a minute for metrics, and a full look every five minutes.
        self.assertLessEqual(self.run_until(self.now + HOUR), 60 + 12)

    def test_a_new_project_is_found(self):
        self.step()
        folder = self.config / "projects" / "other"
        folder.mkdir()
        (folder / "session-new.jsonl").write_text(reply("elsewhere"))
        self.step()
        self.run_until(self.now + 2 * SECOND)
        self.assertIn("elsewhere", self.ids())

    def test_files_that_vanish_or_cannot_be_read_do_not_make_it_spin(self):
        self.now = test_sync.parse_time("2026-01-02T03:03:22Z")
        self.step()
        self.assertTrue(self.store.due())
        self.path.unlink()
        with mock.patch.object(Follower, "update", side_effect=PermissionError(13, "Permission denied")):
            self.run_until(self.now + HOUR)
        self.assertIn("Permission denied", "".join(self.logged))

    def test_new_settings_are_used_at_once(self):
        self.settings.set_url("traces", "http://127.0.0.1:1/")
        self.service.file_events()
        self.step()
        self.assertEqual(self.backend.traces, [])
        self.settings.set_url("traces", f"{self.backend.url}/v1/traces")
        self.service.file_events()
        self.step()
        self.assertIn("m1", self.ids())
        self.assertIn("traces: working again", self.logged)

    def test_broken_settings_keep_the_old_ones(self):
        (self.settings.directory / "config.json").write_text("{")
        os.replace(self.settings.directory / "config.json", self.settings.directory / "x")
        os.replace(self.settings.directory / "x", self.settings.directory / "config.json")
        self.service.file_events()
        self.step()
        self.assertIn("m1", self.ids())
        self.assertIn("not valid JSON", self.logged[0])

    def test_a_repeated_problem_is_logged_once(self):
        self.backend.answers = [401] * 20
        self.step()
        self.run_until(self.now + 300 * SECOND)
        self.assertEqual(len([m for m in self.logged if m.startswith("metrics: will")]), 1)


class SettingsFiles(SyncCase):
    def cli(self, *args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, XDG_CONFIG_HOME=str(self.state)), mock.patch("sys.stdin", io.StringIO(stdin)):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                return cli.main(["config", *args]), out.getvalue() + err.getvalue()

    def test_a_password_is_private_and_stays_with_its_server(self):
        self.cli("set", "traces-url", "https://one.example/v1/traces")
        self.assertEqual(self.cli("login", "traces", "--user", "me", stdin="hunter2\n")[0], 0)
        settings = Settings(self.state / "stintd")
        self.assertEqual((settings.directory / "credentials.json").stat().st_mode & 0o777, 0o600)
        backend = settings.backend("traces")
        self.assertEqual(backend.authorization, "Basic bWU6aHVudGVyMg==")
        self.assertNotIn(backend.authorization, repr(backend))
        shown = self.cli()[1]
        self.assertIn("with a password", shown)
        self.assertNotIn("bWU6", shown)
        self.assertEqual(settings.backend("traces", "https://one.example/other").authorization, backend.authorization)
        for other in ("https://two.example/", "http://one.example/", "https://one.example:8443/"):
            self.assertIsNone(settings.backend("traces", other).authorization)
        self.assertIn("another server", self.cli("set", "traces-url", "https://two.example/")[1])
        self.assertIsNone(settings.backend("traces").authorization)

    def test_the_password_is_sent(self):
        seen = []
        settings = Settings(self.state / "stintd")
        settings.set_url("metrics", f"{self.backend.url}/v1/metrics")
        self.assertIn("not encrypted", self.cli("login", "metrics", stdin="secret\n")[1])
        handler = self.backend.server.RequestHandlerClass
        original = handler.do_POST
        with mock.patch.object(handler, "do_POST", lambda h: (seen.append(h.headers["Authorization"]), original(h))):
            self.install()
            test_sync.sync([Claude(self.config)], None, settings.backend("metrics"), self.state, lambda: self.now)
        self.assertEqual(seen, ["Bearer secret"])

    def test_mistakes(self):
        self.assertEqual(self.cli("login", "traces", stdin="x\n")[0], 1)
        self.cli("set", "traces-url", "https://one.example/")
        self.assertEqual(self.cli("login", "traces", stdin="\n")[0], 1)
        self.assertEqual(self.cli("login", "traces", stdin="a\x1bb\n")[0], 1)
        code, output = self.cli("set", "traces-url", "https://me:hunter2@one.example/")
        self.assertEqual(code, 1)
        self.assertNotIn("hunter2", output)
        self.assertEqual(self.cli("set", "content", "everything")[0], 1)


class Process(SyncCase):
    def test_it_starts_sends_and_stops(self):
        settings = Settings(self.state / "config" / "stintd")
        settings.set_url("traces", f"{self.backend.url}/v1/traces")
        env = os.environ | {"CLAUDE_CONFIG_DIR": str(self.config), "XDG_CONFIG_HOME": str(self.state / "config"),
                            "XDG_STATE_HOME": str(self.state / "state"), "XDG_RUNTIME_DIR": str(self.state)}
        process = subprocess.Popen([sys.executable, "-m", "stintd", "run"], env=env, stderr=subprocess.PIPE, text=True)
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 10
        while not self.backend.traces and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.backend.traces)
        with socket.socket(socket.AF_UNIX) as bar:
            bar.settimeout(5)
            bar.connect(str(self.state / "stintd.sock"))
            with bar.makefile() as lines:
                self.assertEqual(json.loads(lines.readline())["protocol"], 1)
        # Written just before stopping, so it is not lost.
        with (self.config / "projects/demo/session-old.jsonl").open("a") as handle:
            handle.write(reply("last"))
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(10), 0)
        self.assertFalse((self.state / "stintd.sock").exists())
        self.assertIn("last", [attributes(s).get("gen_ai.response.id") for s in self.backend.spans()])

    def test_with_only_a_home_folder(self):
        """Nothing is set up and no service is installed. What it makes is in the usual folders of this system."""
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        # A short name, because macOS has the socket there too.
        home = Path(temp.name).resolve()
        shutil.copytree(self.config, home / ".claude")
        env = {"HOME": str(home), "PATH": os.environ["PATH"], "PYTHONPATH": str(Path(stintd.__file__).parent.parent)}
        command = [sys.executable, "-m", "stintd"]
        process = subprocess.Popen([*command, "run"], env=env, stderr=subprocess.PIPE, text=True)
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.kill)
        logged = []
        # Written after every source was found, and after the live view was started.
        while not logged or not logged[-1].startswith("content: "):
            logged.append(line := process.stderr.readline())
            self.assertTrue(line, logged)
        state, socket_path = platforms.state_dir(env), feed.socket_path(env)
        self.assertTrue((state / "state.db").exists())
        if socket_path:
            self.assertIn(f"live view: {socket_path}\n", logged)
            self.assertEqual([p.stat().st_mode & 0o777 for p in (state, socket_path.parent, socket_path)], [0o700, 0o700, 0o600])
        for options, shown in ((["status", "--json"], '"sessions"'), (["watch", "--once"], "feed" if socket_path else "standalone"),
                               (["usage", "--json"], '"claude"')):
            done = subprocess.run([*command, *options], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(shown, done.stdout)
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(10), 0)
        self.assertFalse(socket_path and socket_path.exists())
        # Everything is where the system says, and nothing is next to it.
        made = {p for p in home.rglob("*") if p.is_file() and not p.is_relative_to(home / ".claude")}
        self.assertTrue(made)
        self.assertEqual([p for p in made if not p.is_relative_to(state)], [])


class Installing(unittest.TestCase):
    def test_where_t3_code_is(self):
        for value, kept in (("/data/t3", True), ("/home/me/.t3", False), ("/home/me/.t3/", False), (" ", False)):
            environ = {"HOME": "/home/me", "T3CODE_HOME": value}
            self.assertEqual("T3CODE_HOME" in installing.passed_on(environ), kept, value)

    def test_it_runs_the_program_that_was_started(self):
        """Another one can be first on the PATH. `python3 -m stintd` has another name, so it is looked up."""
        for started, program in (("/opt/a/stintd", "/opt/a/stintd"), ("/opt/a/stintd/__main__.py", "/opt/b/stintd")):
            with mock.patch("sys.argv", [started, "service", "install"]):
                self.assertEqual(installing.resolve_program(which=lambda name: f"/opt/b/{name}"), Path(program))
        with mock.patch("sys.argv", ["/opt/a/stintd/__main__.py"]), self.assertRaisesRegex(RuntimeError, "install stintd first"):
            installing.resolve_program(which=lambda name: None)

    def test_refuses_ephemeral_runner_paths(self):
        for path in (
            "/home/me/.cache/uv/archive-v0/abc/bin/stintd",
            "/home/me/.cache/uv/environments-v2/stintd-123/bin/stintd",
            "/home/me/.local/share/pipx/.cache/abc/bin/stintd",
            "/data/cache/archive-v0/abc/bin/stintd",
            "/tmp/stintd-venv/bin/stintd",
            "/var/tmp/stintd-venv/bin/stintd",
            "/elsewhere/stintd-venv/bin/stintd",
        ):
            with self.subTest(path=path), self.assertRaises(RuntimeError):
                with mock.patch("tempfile.gettempdir", return_value="/elsewhere"):
                    installing.resolve_program(path)
        for path in (
            "/home/me/.local/bin/stintd",
            "/home/me/.local/share/uv/tools/stintd/bin/stintd",
            "/home/me/.local/share/pipx/venvs/stintd/bin/stintd",
        ):
            with self.subTest(path=path), mock.patch("tempfile.gettempdir", return_value="/elsewhere"):
                self.assertEqual(installing.resolve_program(path), Path(path))


class Systemd(unittest.TestCase):
    def test_the_unit_file(self):
        """An update must not change what is installed already."""
        environ = {"HOME": "/home/me", "CODEX_HOME": "/data/codex", "XDG_STATE_HOME": "/data/state", "OTHER": "x", "FAKE_HOME": "/f"}
        self.assertEqual(systemd.unit_text("/home/me/.local/bin/stintd", environ, ("FAKE_HOME",)), """\
[Unit]
Description=Watch coding agents and send their usage to your own backends
Documentation=https://github.com/sam-don/stintd

[Service]
ExecStart="/home/me/.local/bin/stintd" run
Environment="CODEX_HOME=/data/codex"
Environment="XDG_STATE_HOME=/data/state"
Environment="FAKE_HOME=/f"
Restart=on-failure
RestartSec=10
NoNewPrivileges=yes
UMask=0077

[Install]
WantedBy=default.target
""")
        for more, path in (({}, "/home/me/.config"), ({"XDG_CONFIG_HOME": "/x"}, "/x")):
            with mock.patch.dict(os.environ, {"HOME": "/home/me", **more}, clear=True):
                self.assertEqual(systemd.unit_path(), Path(path, "systemd/user/stintd.service"))

    @unittest.skipUnless(sys.platform == "linux", "starts the made-up tool of this system")
    def test_what_systemctl_is_asked(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tools = managing.tool(self, temp.name)
        with mock.patch.dict(os.environ, XDG_CONFIG_HOME=temp.name):
            manager = systemd.Systemd()
            manager.install()
            # It starts again, so that an update is used at once.
            self.assertEqual((tools / "calls").read_text().splitlines(), [
                "--user daemon-reload", "--user enable stintd.service", "--user restart stintd.service"])
            (tools / "calls").unlink()
            manager.remove()
            self.assertEqual((tools / "calls").read_text().splitlines(), [
                "--user disable --now stintd.service", "--user daemon-reload"])

    @unittest.skipUnless(sys.platform == "linux", "starts the made-up tool of this system")
    def test_an_install_that_fails_after_it_is_enabled(self):
        """It starts at the next login, so it is installed."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tools = managing.tool(self, temp.name)
        with mock.patch.dict(os.environ, XDG_CONFIG_HOME=temp.name):
            for command, stays in (("enable", False), ("restart", True)):
                managing.fail(tools, command)
                manager = systemd.Systemd()
                self.assertRaisesRegex(RuntimeError, "made-up failure", manager.install)
                manager.forget_failed_install()
                self.assertEqual(manager.installed(), stays, command)

    def test_unusual_paths(self):
        text = systemd.unit_text('/a b/$x/50%/stintd', {"CLAUDE_CONFIG_DIR": '/c "d"\\e'})
        self.assertIn('ExecStart="/a b/$$x/50%%/stintd" run\n', text)
        self.assertIn('Environment="CLAUDE_CONFIG_DIR=/c \\"d\\"\\\\e"\n', text)
        self.assertEqual(systemd.unquote(systemd.quote('/c "d"\\e%')), '/c "d"\\e%')
        with self.assertRaises(ValueError):
            systemd.unit_text("/a\nExecStart=/evil", {})


if __name__ == "__main__":
    unittest.main()
