"""Sources from other packages: how they are found, and that a broken one breaks nothing else.

Every package here is made up, and is installed by writing its files to a temporary folder.
"""

import contextlib
import importlib
import inspect
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import textwrap
import tomllib
import unittest
import urllib.request
from dataclasses import replace
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
import managing
import otlp_payloads as made
from stintd import (
    cli, doctor, feed, guard, history, init, live, platforms, receiver, registry, service, sync, watch,
)
from stintd.antigravity import AntigravityAcp, AntigravityApp
from stintd.claude_transcript import Claude, Cowork
from stintd.codex import Codex
from stintd.copilot import CopilotCli
from stintd.events import Turn, to_json
from stintd.gemini_cli import GeminiCli
from stintd.otlp_source import OtlpSource, spool_dir
from stintd.settings import Settings
from stintd.source import Source, SourceError
from stintd.sources import default_directory, inner_folder_hint, known_sources, open_sources, variables
from stintd.store import SECOND, Store
from stintd.sync import Collector
from stintd.transcript import parse_time
import test_agents
import test_apps
import test_codex
import test_copilot
import test_grok_sdk
import test_opencode_cowork
import test_otlp_in

ROOT = Path(__file__).parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
START = parse_time("2026-01-02T03:00:00Z")
LATER = START + 3600 * SECOND

# A good source. Each test replaces parts of it.
FAKE = '''
from pathlib import Path
from stintd.events import *
from stintd.session import Session
from stintd.source import Source, SourceError
from stintd.transcript import Subagent, Transcript

START = 1767322800 * 10**9
SECRET = "SECRET prompt"

def transcript(path, agent="fake"):
    out = Transcript(path.stem)
    about = {"agent": agent, "session_id": path.stem}
    out.turns.append(Turn(**about, id=f"{path.stem}-t", origin="human", start_ns=START, end_ns=START + 5, outcome="completed",
                          prompt=SECRET))
    out.model_calls.append(ModelCall(**about, turn_id=f"{path.stem}-t", id=f"{path.stem}-m", model="made-up", start_ns=START,
                                     end_ns=START + 5, complete=True, error=False, stop_reason=None,
                                     tokens=Tokens(input=3, output=4), output=SECRET))
    out.tool_calls.append(ToolCall(**about, turn_id=f"{path.stem}-t", id=f"{path.stem}-c", model_call_id=None, name="Look",
                                   start_ns=START, end_ns=START + 2, error=False, input=SECRET, output=SECRET))
    return out

class Follower:
    keep = False
    def __init__(self, path):
        self.path = path
    def update(self):
        self.path.read_bytes()
        return transcript(self.path)
    def forget(self, events):
        pass

class Fake(Source):
    id = agent = "fake"
    name = "fake agent"
    @classmethod
    def default_directory(cls, environ):
        return Path(environ["HOME"]) / ".fake"
    def source_of(self, path):
        return path if path.suffix == ".log" else None
    def find(self):
        return sorted(self.root.glob("*.log"))
    def follow(self, path, content="metadata_only"):
        return Follower(path)
    def live(self, proc=None):
        return [Session("fake", "live-1", "working", "native")]
    def live_folders(self):
        return [self.root]
'''


class PluginCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.home = self.temp / "home"
        environ = {"HOME": self.home, "XDG_CONFIG_HOME": self.temp / "config", "XDG_STATE_HOME": self.temp / "state",
                   "XDG_DATA_HOME": self.temp / "data", "XDG_RUNTIME_DIR": self.temp}
        patched = mock.patch.dict(os.environ, {name: str(path) for name, path in environ.items()})
        patched.start()
        self.addCleanup(patched.stop)
        self.count = 0
        self.addCleanup(self.uninstall)
        self.installed, self.modules = [], set()
        registry.forget()
        # Claude Code, which must always go on working.
        self.claude = self.home / ".claude" / "projects" / "demo" / "real.jsonl"
        self.claude.parent.mkdir(parents=True)
        self.claude.write_text((FIXTURES / "claude" / "projects" / "-work-cli" / "session-cli.jsonl").read_text())
        self.settings = Settings(self.temp / "config" / "stintd")

    def uninstall(self):
        for folder in self.installed:
            sys.path.remove(folder)
        self.installed.clear()
        for name in self.modules:
            sys.modules.pop(name, None)
        registry.forget()

    def install(self, code=FAKE, name="fake", value=None, module=None, package="stintd-fake"):
        """Install a package with one source, as pip would. Return its folder."""
        self.count += 1
        module = module or f"fake_plugin_{self.count}"
        folder = self.temp / f"site-{self.count}"
        about = folder / f"{package.replace('-', '_')}-1.0.dist-info"
        about.mkdir(parents=True)
        (folder / f"{module}.py").write_text(code, encoding="utf-8")
        (about / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {package}\nVersion: 1.0\n")
        (about / "entry_points.txt").write_text(f"[stintd.sources]\n{name} = {value or f'{module}:Fake'}\n")
        sys.path.insert(0, str(folder))
        self.installed.append(str(folder))
        self.modules.add(module)
        importlib.invalidate_caches()
        registry.forget()
        return folder

    def replace(self, *changes):
        """Install the fake with other methods or attributes."""
        self.uninstall()
        extra = textwrap.indent("\n".join(textwrap.dedent(change).strip("\n") for change in changes), "    ")
        self.install(FAKE + extra + "\n")

    def sessions(self, *names):
        folder = self.home / ".fake"
        folder.mkdir(exist_ok=True)
        for name in names or ("one", "two"):
            (folder / f"{name}.log").write_text("x")

    def store(self):
        self.count += 1
        store = Store(self.temp / f"db-{self.count}" / "state.db", "host", START - SECOND)
        self.addCleanup(store.close)
        return store

    def collect(self, store=None, now=LATER):
        """({agent: turns}, problems) after one look at everything."""
        store = store or self.store()
        _, problems = Collector(store, open_sources()).collect(now)
        return dict(store.db.execute("SELECT agent, count(*) FROM turns GROUP BY agent")), problems

    def checks(self, name="fake"):
        found = doctor.examine(None, self.settings, self.temp / "no-state", False, LATER)
        return [c for c in found if c.area == "agents" and c.name.startswith(name)]

    def run_cli(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(arguments))
        return code, out.getvalue(), err.getvalue()


class Contract(unittest.TestCase):
    def test_the_built_in_sources_follow_it(self):
        # The receiver has a setting of its own.
        self.assertNotIn("otlp", registry.source_ids())
        self.assertEqual({*registry.source_ids(), "otlp"}, set(registry.BUILT_IN_IDS))
        for source_id in registry.BUILT_IN_IDS:
            with self.subTest(source=source_id):
                registry.check_type(registry.source_type(source_id), source_id)

    def test_no_method_lets_an_error_out(self):
        """This also fails for a method that is added to the contract and not to the guard."""
        class Odd(BaseException):
            pass

        def fail(*_, **__):
            raise Odd("SECRET")

        methods = {name for name, value in vars(Source).items() if inspect.isfunction(value) and not name.startswith("_")}
        folder = FIXTURES / "claude"
        path = Claude(folder).find()[0]
        arguments = {"watches": (("x",),), "source_of": (path,), "find": (), "stat": (path,), "follow": (path,), "read": (path,),
                     "originals": ([],), "live": (), "live_folders": ()}
        self.assertEqual(methods, arguments.keys())
        for name, given in arguments.items():
            with self.subTest(method=name):
                source = guard.Guarded(type("Bad", (Claude,), {name: fail}), folder)
                try:
                    found = getattr(source, name)(*given)
                    if name == "follow":
                        found.update()
                except SourceError as error:
                    self.assertIn("Odd in", str(error))
                else:
                    self.assertEqual(len(source.problems), 1)

    def test_the_guard_changes_nothing_that_is_good(self):
        """Every built-in source, with the made-up sessions of its own tests."""
        used = set()
        for case, name, find in (
            (test_apps.GrokBuild, "test_a_turn", lambda c: c.source),
            (test_apps.GrokBuild, "test_live", lambda c: c.source),
            (test_apps.Antigravity, "test_the_same_files_in_another_folder", lambda c: AntigravityApp(c.temp / "antigravity")),
            (test_agents.AntigravityCase, "test_exact_times_come_from_the_database", lambda c: c.agy.source),
            (test_agents.GrokCase, "test_a_session", lambda c: c.grok.source),
            (test_opencode_cowork.OpenCodeCase, "test_a_turn", lambda c: c.source),
            (test_opencode_cowork.OpenCodeCase, "test_subagents", lambda c: c.source),
            (test_opencode_cowork.ClaudeDesktop, "test_cowork_sessions", lambda c: Cowork(c.temp / "Claude" / "local-agent-mode-sessions")),
            (test_grok_sdk.Fixtures, "test_tools", lambda c: c.source),
            (test_grok_sdk.State, "test_working_and_then_open", lambda c: c.source),
            (test_otlp_in.Traces, "test_one_trace_is_one_turn", lambda c: OtlpSource(c.root)),
            (None, "", lambda c: Claude(FIXTURES / "claude")),
            (None, "", lambda c: Codex(FIXTURES / "codex")),
            (None, "", lambda c: CopilotCli(FIXTURES / "copilot-cli")),
            (test_copilot.State, "test_it_waits_for_the_user", lambda c: CopilotCli(c.home)),
            (None, "", lambda c: GeminiCli(FIXTURES / "gemini-cli")),
            (test_codex.State, "test_an_editor_or_terminal_owns_its_process", lambda c: Codex(c.home)),
            (None, "", lambda c: AntigravityAcp(FIXTURES / "antigravity-acp" / "providers" / "antigravity")),
        ):
            with self.subTest(case=case, name=name):
                made = case(name) if case else None
                try:
                    if made:
                        made.setUp()
                        getattr(made, name)()
                    source = find(made)
                    self.compare(source, guard.Guarded(type(source), source.directory), getattr(made, "proc", Path("/none")))
                    used.add(source.id)
                finally:
                    if made:
                        made.doCleanups()
        self.assertEqual(used, set(registry.BUILT_IN_IDS))

    def compare(self, source, wrapped, proc):
        paths = source.find()
        self.assertTrue(paths)
        self.assertEqual(wrapped.find(), paths)
        self.assertEqual(wrapped.live_folders(), source.live_folders())
        if (proc / "locks").exists():
            sessions = source.live(proc)
            self.assertEqual(wrapped.live(proc), sessions if source.own_process else [replace(s, pid=None) for s in sessions])
        for path in paths:
            self.assertEqual(wrapped.stat(path), source.stat(path))
            for file in (path, path / "usage.json", Path(f"{path}-wal")):
                self.assertEqual(wrapped.source_of(file), source.source_of(file))
            for mode in ("metadata_only", "no_tool_content", "full"):
                self.assertEqual(wrapped.read(path, content=mode), source.read(path, content=mode))
            followers = wrapped.follow(path), source.follow(path)
            for _ in range(2):
                first, second = (follower.update() for follower in followers)
                self.assertEqual(first, second)
                for follower in followers:
                    follower.forget(first.events())
        saved = []
        # The source itself last, because what the receiver saved is removed once it is in a database.
        for one in (wrapped, source):
            with tempfile.TemporaryDirectory() as folder:
                store = Store(Path(folder) / "state.db", "host", 0)
                self.assertEqual(Collector(store, [one], origins=lambda _: {}).collect(LATER * 2)[1], [])
                saved.append([sorted(map(repr, store.db.execute(f"SELECT * FROM {table}")))
                              for table in ("turns", "model_calls", "tool_calls", "seen")] + [sorted(map(repr, store.counters()))])
                store.close()
        self.assertEqual(*saved)
        self.assertTrue(saved[0][0])
        self.assertEqual(wrapped.problems, [])

    def test_the_guard_keeps_the_input_and_the_agents_of_what_was_received(self):
        for case, name, chosen in ((test_otlp_in.Claude, "test_logs", "logs"), (test_otlp_in.OtherLogs, "test_codex", "logs"),
                                   (test_otlp_in.Metrics, "test_embeddings_do_not_wait_for_an_output", "metrics")):
            with self.subTest(case=case):
                made = case(name)
                try:
                    made.setUp()
                    getattr(made, name)()
                    source = OtlpSource(made.root)
                    path, = source.find()
                    found = guard.Guarded(OtlpSource, made.root).read(path)
                    self.assertEqual((found, found.input), (source.read(path), chosen))
                    self.assertTrue(found.events())
                finally:
                    made.doCleanups()

    def test_the_guard_keeps_what_the_fixtures_expect(self):
        for kind, folder, expected in ((Claude, FIXTURES / "claude", FIXTURES / "claude"),
                                       (Codex, FIXTURES / "codex", FIXTURES / "codex"),
                                       (CopilotCli, FIXTURES / "copilot-cli", FIXTURES / "copilot-cli"),
                                       (GeminiCli, FIXTURES / "gemini-cli", FIXTURES / "gemini-cli"),
                                       (AntigravityAcp, FIXTURES / "antigravity-acp" / "providers" / "antigravity",
                                        FIXTURES / "antigravity-acp")):
            source = guard.Guarded(kind, folder)
            pairs = source.originals([source.read(path) for path in source.find()])
            shown = sorted(to_json(event) for _, kept in pairs for event in kept.events())
            self.assertEqual(shown, sorted((expected / "expected.jsonl").read_text(encoding="utf-8").splitlines()))

    def test_hints_are_kept(self):
        source = guard.Guarded(AntigravityAcp, FIXTURES / "antigravity-acp" / "providers" / "antigravity")
        self.assertIn("t3code", source.read(source.find()[0]).hints.values())


class Discovery(PluginCase):
    def test_a_package_is_a_source_like_any_other(self):
        self.install()
        self.sessions()
        self.assertEqual(registry.source_ids(), (*registry.AGENT_IDS, "fake"))
        self.assertEqual(default_directory("fake"), self.home / ".fake")
        self.assertEqual([s.id for s in open_sources()][-1], "fake")
        self.assertEqual(self.collect(), ({"claude": 1, "fake": 2}, []))
        sessions, problems = live.read_all(sources=open_sources())
        self.assertEqual(([(s.agent, s.session_id) for s in sessions], problems), ([("fake", "live-1")], []))
        self.assertIn(self.home / ".fake", live.folders(open_sources()))
        self.assertEqual([(c.name, c.status) for c in self.checks()], [("fake agent", "ok")])
        code, out, _ = self.run_cli("sessions", "--json")
        self.assertEqual((code, {s["agent"] for s in json.loads(out)["sessions"]}), (0, {"claude", "fake"}))
        code, out, _ = self.run_cli("events", str(self.home / ".fake" / "one.log"))
        self.assertEqual((code, [json.loads(line)["agent"] for line in out.splitlines()]), (0, ["fake"] * 3))
        self.assertEqual(json.loads(self.run_cli("status", "--json")[1])["sessions"][0]["agent"], "fake")

    def test_the_service_reads_it(self):
        self.install()
        self.sessions()
        watcher, store, logged = platforms.watcher(), self.store(), []
        self.addCleanup(watcher.close)
        now = [LATER]
        running = service.Service(None, self.settings, store, watcher, lambda: now[0], logged.append)
        running.work()
        turns = lambda: dict(store.db.execute("SELECT agent, count(*) FROM turns GROUP BY agent"))
        self.assertEqual(turns(), {"claude": 1, "fake": 2})
        self.sessions("three")
        running.file_events()
        now[0] += 2 * SECOND
        running.work()
        self.assertEqual(turns(), {"claude": 1, "fake": 3})
        self.assertEqual(logged, [])

    def test_settings(self):
        self.install()
        other = self.temp / "elsewhere"
        other.mkdir()
        (other / "three.log").write_text("x")
        self.assertEqual(self.run_cli("config", "source", "add-dir", "fake", str(other))[0], 0)
        self.assertEqual(self.settings.load().warnings, ())
        self.assertEqual([s.directory for s in open_sources(self.settings.load()) if s.id == "fake"], [self.home / ".fake", other])
        listed = json.loads(self.run_cli("config", "source", "list", "--json")[1])["sources"]
        self.assertEqual([row["directory"] for row in listed if row["source"] == "fake"], [str(self.home / ".fake"), str(other)])
        # The settings stay when the package is gone.
        self.uninstall()
        self.assertEqual(self.settings.load().warnings, ("unknown source fake",))
        self.assertEqual(self.run_cli("config", "source", "reset", "fake")[0], 0)

    def test_a_folder_that_is_not_written_in_the_shortest_way(self):
        self.install()
        self.sessions()
        self.settings.set_source_directories("fake", [str(self.home / "x" / ".." / ".fake")])
        (self.home / "x").mkdir()
        self.assertEqual(Collector(self.store(), open_sources(self.settings.load())).collect(LATER), (8, []))

    def test_the_code_of_a_source_that_is_off_never_runs(self):
        ran = self.temp / "ran"
        self.install(f"open({str(ran)!r}, 'w').close()\n" + FAKE)
        self.sessions()
        folder = self.temp / "logs"
        folder.mkdir()
        self.settings.set_source_enabled("fake", False)
        config = self.settings.load()
        self.assertNotIn("fake", [s.id for s in open_sources(config, include_disabled=True)])
        self.assertNotIn("fake", [s.id for s in known_sources(config)])
        self.assertEqual([(c.status, c.message) for c in self.checks()], [("off", "disabled in settings")])
        variables(config)
        for command in (("config", "source", "list"), ("config", "source", "add-dir", "fake", str(folder)),
                        ("config", "source", "remove-dir", "fake", "default"), ("config", "source", "set-dirs", "fake", str(folder)),
                        ("status",), ("sessions",), ("config", "source", "disable", "fake"), ("watch", "--once")):
            with self.subTest(command=command):
                code, _, err = self.run_cli(*command)
                self.assertEqual(code, 0, err)
                self.assertFalse(ran.exists())
        self.assertEqual(self.run_cli("config", "source", "enable", "fake")[0], 0)
        open_sources(self.settings.load())
        self.assertTrue(ran.exists())

    def test_a_folder_of_a_package_that_is_gone_can_be_removed(self):
        self.install()
        self.settings.set_source_directories("fake", ["default", "/data/one"])
        self.uninstall()
        self.assertEqual(self.run_cli("config", "source", "remove-dir", "fake", "/data/one")[0], 0)
        self.assertEqual(self.settings.source_entry("fake"), {"directories": ["default"]})

    @managing.needs_a_real_one
    def test_its_variables(self):
        self.replace('environment = ("FAKE_HOME",)', 'inner = ("logs",)')
        self.assertEqual(variables(self.settings.load())["FAKE_HOME"], "fake")
        self.assertEqual(inner_folder_hint("fake", "/x/logs"), Path("/x"))
        managing.tool(self, self.temp)
        with mock.patch.dict(os.environ, FAKE_HOME="/data/fake"):
            platforms.service_manager().install()
            self.assertEqual(platforms.service_manager().environment()["FAKE_HOME"], "/data/fake")
            found = lambda: [c.message for c in doctor.check_environment(self.settings.load()) if c.name == "FAKE_HOME"]
            self.assertEqual(found(), [])
            os.environ["FAKE_HOME"] = "/data/other"
            self.assertEqual(found(), ["the service and this shell disagree"])

    def test_it_is_not_part_of_an_old_database(self):
        self.install()
        self.assertNotIn("fake", [s.id for s in known_sources(None, extra=open_sources())])


class CannotLoad(PluginCase):
    def expect(self, problem, name="fake"):
        """The reason is in doctor, the log, and the list of sources, and Claude Code still works."""
        self.sessions()
        self.assertEqual(self.collect(), ({"claude": 1}, []))
        self.assertEqual(live.read_all(sources=open_sources())[1], [])
        found = self.checks(name)
        self.assertEqual([c.status for c in found], ["fail"])
        self.assertIn(problem, found[0].message)
        self.assertNotIn("SECRET", found[0].message)
        self.assertIn("another package", found[0].hint)
        self.assertEqual([c.status for c in self.checks("claude")], ["ok", "off"])
        watcher, logged = platforms.watcher(), []
        self.addCleanup(watcher.close)
        running = service.Service(None, self.settings, self.store(), watcher, lambda: LATER, logged.append)
        for _ in range(2):
            running.work()
            running.load_settings()
        self.assertEqual(len([line for line in logged if problem in line]), 1, logged)
        code, out, _ = self.run_cli("config", "source", "list")
        self.assertEqual(code, 0)
        self.assertIn(problem, out)

    def test_code_that_cannot_be_used(self):
        def without(text):
            self.assertIn(text, FAKE)
            return FAKE.replace(text, "")

        for code, problem in (
            ("import not_installed_anywhere\n", "ModuleNotFoundError"),
            ("raise SystemExit('SECRET')\n", "SystemExit in fake_plugin"),
            ("\nraise OSError(13, 'SECRET')\n", ":2"),
            ("raise BaseException('SECRET')\n", "BaseException in fake_plugin"),
            ("import asyncio\nraise asyncio.CancelledError('SECRET')\n", "CancelledError in fake_plugin"),
            ("\nclass Fake(  # SECRET\n", "SyntaxError in fake_plugin"),
            ("class Other: pass\n", "AttributeError"),
            ("class Bad(Exception):\n    def __str__(self): raise self\nraise Bad\n", "Bad"),
            ("Fake = 3\n", "not a class based on"),
            ("class Fake: id = agent = name = 'fake'\n", "not a class based on"),
            (FAKE.replace('id = agent = "fake"', 'id = "other"; agent = "fake"'), "its id must be fake"),
            (FAKE.replace('id = agent = "fake"', 'id = "fake"; agent = "claude"'), "claude belongs to a built-in source"),
            (FAKE.replace('"fake agent"', '"claude"'), "its name claude belongs to a built-in source"),
            (FAKE.replace('"fake agent"', '"a\\x1b[2Jb"'), "its name must be"),
            (FAKE.replace('id = agent = "fake"', 'id = "fake"; agent = "Fake\\n"'), "its agent must be"),
            (FAKE + "    environment = ['A']\n", "its environment must be"),
            (FAKE + "    environment = ('A B',)\n", "its environment must be"),
            (FAKE + "    inner = 'logs'\n", "its inner must be"),
            (FAKE + "    own_process = 1\n", "its own_process must be"),
            (without('    def find(self):\n        return sorted(self.root.glob("*.log"))\n'), "does not define find"),
        ):
            with self.subTest(problem=problem):
                self.uninstall()
                self.install(code)
                self.expect(problem)
                self.assertIn("stintd-fake 1.0", self.checks()[0].message)

    def test_code_that_fails_when_it_is_opened(self):
        for change, problem in (
            ("@classmethod\ndef default_directory(cls, environ): return environ['NOT_SET']", "default_directory failed: KeyError in"),
            ("@classmethod\ndef default_directory(cls, environ): return '/x'", "a path is not an absolute Path"),
            ("def __init__(self, directory): raise SystemExit", "SystemExit in fake_plugin"),
            ("def __init__(self, directory): raise BaseException('SECRET')", "BaseException in fake_plugin"),
            ("@classmethod\ndef default_directory(cls, environ): raise BaseException('SECRET')", "BaseException in fake_plugin"),
            ("def __init__(self, directory): pass", "root failed: AttributeError"),
            ("root = property(lambda self: Path('/etc'), lambda self, value: None)", "outside its own folder"),
        ):
            with self.subTest(problem=problem):
                self.replace(change)
                self.expect(problem)

    def test_every_command_says_so(self):
        self.install("raise ValueError('SECRET')\n")
        self.sessions()
        self.settings.set_url("traces", "http://127.0.0.1:9/v1/traces")
        for command, code in ((("status",), 1), (("status", "--json"), 1), (("usage",), 1), (("sessions",), 1),
                              (("show", "session-cli"), 1), (("show", "real"), 1), (("sync",), 1),
                              # A source that works has this file.
                              (("events", str(self.claude)), 0)):
            with self.subTest(command=command):
                found, _, err = self.run_cli(*command)
                self.assertIn("stintd: fake: cannot load stintd-fake 1.0", err)
                self.assertEqual(found, code, err)
                self.assertNotIn("SECRET", err)
        # Also when everything else could be sent.
        with mock.patch.object(cli, "sync", return_value=(1, 0, [])):
            self.assertEqual(self.run_cli("sync")[0], 1)
        found, out, _ = self.run_cli("watch", "--once")
        self.assertIn("fake: cannot load stintd-fake 1.0", out)
        self.assertEqual(found, 1)
        self.assertIn("fake: cannot load stintd-fake 1.0", watch.poll_snapshot()["problems"][0])

    def test_a_file_that_no_working_source_reads(self):
        """Another reader would find nothing in it, which looks like a session without events."""
        self.sessions()
        mine, claude = str(self.home / ".fake" / "one.log"), str(self.claude)
        loose = self.temp / "loose.jsonl"
        loose.write_text(self.claude.read_text())
        _, good, _ = self.run_cli("events", claude)
        self.assertTrue(good)
        # While every source works, a file outside all folders is read as before.
        self.assertEqual(self.run_cli("events", str(loose))[:2], (0, good.replace('"real"', '"loose"')))
        outside = ((str(loose),), "")
        for code, more in (("raise ValueError('SECRET')\n", [outside]),
                           (FAKE + f"    def __init__(self, directory): {RAISE}\n", [outside]),
                           # This one is only asked about files in its own folder.
                           (FAKE + f"    def source_of(self, path): {RAISE}\n", [])):
            with self.subTest(code=code[-60:]):
                self.uninstall()
                self.install(code)
                for files, shown in (((mine,), ""), ((mine, claude), good), ((claude, mine), good), *more):
                    found, out, err = self.run_cli("events", *files)
                    self.assertEqual((found, out), (1, shown))
                    self.assertIn(f"cannot read {loose if str(loose) in files else mine}: no source that works has this file", err)
                    self.assertIn("ValueError in" if code.startswith("raise") else "KeyError in", err)
                    self.assertNotIn("SECRET", err)
                self.assertEqual(self.run_cli("events", claude)[:2], (0, good))

    def test_the_live_view_says_so(self):
        self.install("raise ValueError\n")
        view = feed.Feed(self.temp / "test.sock", lambda: None, lambda _: None)
        self.addCleanup(view.close)
        watcher = platforms.watcher()
        self.addCleanup(watcher.close)
        running = service.Service(None, self.settings, self.store(), watcher, lambda: LATER, lambda _: None, view=view)
        view.look()
        self.assertIn("fake: cannot load stintd-fake 1.0", view.shown["problems"][0])
        # Turning it off is a way to solve it.
        self.settings.set_source_enabled("fake", False)
        running.load_settings()
        view.look()
        self.assertEqual(view.shown["problems"], [])

    def test_setup_says_so(self):
        self.install("raise ValueError\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            init.Wizard.list_sources(mock.Mock(draft=self.settings))
        self.assertIn("cannot load stintd-fake 1.0", out.getvalue())

    def test_names(self):
        for name, problem in (("claude", "belongs to a built-in source"), ("Fake_1", "lowercase letters")):
            with self.subTest(name=name):
                self.uninstall()
                self.install(name=name)
                self.assertEqual(registry.source_ids(), registry.AGENT_IDS)
                self.assertEqual(type(open_sources()[0]), Claude)
                found = [c for c in self.checks(name) if c.status == "fail"]
                self.assertEqual(len(found), 1)
                self.assertIn(problem, found[0].message)
                self.assertEqual(self.collect()[0], {"claude": 1})

    def test_two_packages_with_the_same_name(self):
        self.sessions()
        self.install(module="fake_b", package="stintd-b")
        self.install(module="fake_a", package="stintd-a")
        self.assertEqual(self.collect(), ({"claude": 1, "fake": 2}, []))
        self.assertEqual({(c.status, c.message.partition(":")[0]) for c in self.checks() if c.status == "fail"},
                         {("fail", "stintd-b 1.0 is ignored")})

    def test_one_that_cannot_be_loaded_does_not_stop_another(self):
        self.sessions()
        self.install("raise ValueError('odd')\n", name="broken", package="stintd-broken")
        self.install()
        self.assertEqual(self.collect(), ({"claude": 1, "fake": 2}, []))
        self.assertEqual([c.status for c in self.checks("broken")], ["fail"])

    def test_the_list_of_packages_cannot_be_read(self):
        with mock.patch.object(registry, "entry_points", side_effect=TypeError("odd metadata")):
            registry.forget()
            self.assertEqual(self.collect(), ({"claude": 1}, []))
            self.assertIn("cannot list the installed plugins: TypeError in ", self.checks("plugins")[0].message)

    def test_it_cannot_have_the_folder_of_another(self):
        own = lambda path: f"@classmethod\ndef default_directory(cls, environ): return Path({str(path)!r})"
        for path in (self.claude.parents[1], self.claude.parent, self.home):
            with self.subTest(path=path):
                self.replace(own(path))
                self.expect("overlaps the folder of claude")
        # A source that is off reads nothing, so nothing can be taken from it.
        self.settings.set_source_enabled("claude", False)
        self.replace(own(self.claude.parent))
        self.assertIn("fake", [s.id for s in open_sources(self.settings.load())])


RAISE = "raise KeyError('SECRET prompt')"


class Fails(PluginCase):
    """A package that loads, and then fails while it is used."""

    def setUp(self):
        super().setUp()
        self.sessions()

    def look(self, problem, saved=0, reading=True, reported=None):
        """Use the source everywhere. Claude Code must work, and the problem must be shown without content."""
        turns, problems = self.collect()
        self.assertEqual(turns, {"claude": 1, **({"fake": saved} if saved else {})})
        self.assertEqual(any(problem in p for p in problems), reading, problems)
        sources = open_sources()
        with history.open_history(sources, now_ns=LATER, directory=self.temp / "none") as report:
            agents = {row["agent"] for row in history.session_rows(report, history.parse_range(None, None))}
        self.assertEqual(agents, {"claude", "fake"} if saved or reported else {"claude"})
        watcher, logged = platforms.watcher(), []
        self.addCleanup(watcher.close)
        store, now = self.store(), [LATER]
        running = service.Service(None, self.settings, store, watcher, lambda: now[0], logged.append)
        for name in ("one", "three"):
            self.sessions(name)
            running.work()
            running.file_events()
            now[0] += 2 * SECOND
        running.work()
        self.assertGreater(running.next_ns(), now[0], "it must not try again at once")
        self.assertEqual(store.db.execute("SELECT count(*) FROM turns WHERE agent = 'claude'").fetchone()[0], 1)
        (self.home / ".fake" / "three.log").unlink()
        found = self.checks()
        self.assertEqual([c.status for c in found], ["fail"])
        self.assertIn(problem, found[0].message)
        for text in (*problems, *logged, found[0].message):
            self.assertNotIn("SECRET", text)
        return logged

    def test_finding_and_reading(self):
        for change, problem in (
            (f"def find(self): {RAISE}", "find failed: KeyError in fake_plugin"),
            (f"def find(self):\n    yield self.root / 'one.log'\n    {RAISE}", "find failed: KeyError"),
            ("def find(self): return None", "find failed: TypeError"),
            ("def find(self): return ['one.log']", "not an absolute Path"),
            ("def find(self): return [Path('/etc/hostname')]", "outside its own folder"),
            ("def find(self): return [self.root / '..' / '.claude' / 'x']", "outside its own folder"),
            ("def find(self): raise SystemExit", "SystemExit"),
            ("def find(self): raise RecursionError", "RecursionError"),
            ("def find(self): raise OSError('SECRET')", "OSError in fake_plugin"),
            ("def find(self): raise PermissionError(13, 'Permission denied')", "find failed: Permission denied"),
            ("def find(self): raise PermissionError(13, 'SECRET')", "find failed: PermissionError in fake_plugin"),
            ("def find(self): raise FileNotFoundError(2, 'SECRET')", "find failed: FileNotFoundError in fake_plugin"),
            ("def find(self): raise OSError('SECRET', 'SECRET')", "find failed: OSError in fake_plugin"),
            ("def find(self):\n    import sqlite3\n    raise sqlite3.OperationalError('SECRET')", "find failed: OperationalError in fake_plugin"),
            ("def find(self): raise SourceError(3)", "find failed: SourceError in fake_plugin"),
            ("def find(self): raise BaseException('SECRET')", "find failed: BaseException in fake_plugin"),
            ("def follow(self, path, content=None): raise FileNotFoundError(2, 'SECRET')", "failed: FileNotFoundError in fake"),
            ("def follow(self, path, content=None):\n    import sqlite3\n    raise sqlite3.DatabaseError('SECRET')",
             "failed: DatabaseError in fake_plugin"),
            ("def follow(self, path, content=None): raise BaseException('SECRET')", "failed: BaseException in fake_plugin"),
            (f"def stat(self, path): {RAISE}", "stat failed: KeyError"),
            ("def stat(self, path): return path.stat()", "stat failed: the answer is not two whole numbers"),
            ("def stat(self, path): return 1.5, 2", "stat failed"),
            ("def stat(self, path): return 1 << 80, 2", "stat failed"),
            (f"def follow(self, path, content=None): {RAISE}", "failed: KeyError"),
            ("def follow(self, path): return Follower(path)", "failed: TypeError"),
            ("def follow(self, path, content=None): return None", "failed: AttributeError"),
            ("def follow(self, path, content=None): raise ValueError('SECRET')", "failed: ValueError in fake_plugin"),
            ("def follow(self, path, content=None): raise SourceError('it is locked')", "failed: it is locked"),
            ("def follow(self, path, content=None): open('/no/such/SECRET')", "failed: No such file or directory"),
            ("def originals(self, transcripts): " + RAISE, "originals failed: KeyError"),
            ("def originals(self, transcripts): return None", "originals failed: TypeError"),
            ("def originals(self, transcripts): return []", "does not have every session once"),
            ("def originals(self, transcripts): return [(t, None) for t in transcripts]", "not a Transcript"),
            ("def originals(self, transcripts): return [(transcript(Path('/x')), t) for t in transcripts]", "every session once"),
        ):
            with self.subTest(change=change):
                self.replace(change)
                # Without a database, a report reads everything and does not ask what changed.
                self.look(problem, reported="stat" in problem)

    def test_one_session(self):
        self.sessions("bad")
        self.replace(f"def follow(self, path, content=None):\n    if path.stem == 'bad': {RAISE}\n    return Follower(path)")
        turns, problems = self.collect()
        self.assertEqual((turns, len(problems)), ({"claude": 1, "fake": 2}, 1))
        self.assertIn("bad.log: follow failed: KeyError", problems[0])

    def test_parts_that_cannot_stop_anything(self):
        for change, problem in (
            (f"def watches(self, parts): {RAISE}", "watches failed: KeyError"),
            ("def watches(self, parts): raise BaseException('SECRET')", "watches failed: BaseException"),
            ("def watches(self, parts): return None", "watches failed: the answer is not True or False"),
            (f"def source_of(self, path): {RAISE}", "source_of failed: KeyError"),
            ("def source_of(self, path): return str(path)", "source_of failed: a path"),
            ("def source_of(self, path): return Path('/etc/hostname')", "source_of failed: a path"),
            ("def follow(self, path, content=None):\n    found = Follower(path)\n    found.forget = None\n    return found",
             "forget failed: TypeError"),
            ("def follow(self, path, content=None):\n    found = Follower(path)\n    found.keep = 'yes'\n    return found",
             "keep failed: the answer"),
            (f"def live_folders(self): {RAISE}", "live_folders failed: KeyError"),
            ("def live_folders(self): return ['\\0']", "live_folders failed: a path"),
        ):
            with self.subTest(change=change):
                self.replace(change)
                (self.home / ".fake" / "folder").mkdir(exist_ok=True)
                logged = self.look(problem, saved=2, reading=False)
                # The live view asks for its folders, and `keep` matters only after an hour.
                if "live_folders" not in change and "keep" not in change:
                    self.assertEqual(len([line for line in logged if problem in line]), 1, logged)
                live.folders(open_sources())

    def test_live_state(self):
        self.replace(f"def live(self, proc=None): {RAISE}")
        (self.home / ".claude" / "sessions").mkdir()
        (self.home / ".claude" / "sessions" / f"{os.getpid()}.json").write_text(json.dumps(
            {"sessionId": "real", "status": "busy", "startedAt": time.time_ns() // 1_000_000}))
        for change, problem in (
            (RAISE, "KeyError"), ("return None", "TypeError"), ("return ['x']", "is a str, not a Session"),
            ("raise SystemExit", "SystemExit"), ("raise BaseException('SECRET')", "BaseException in fake_plugin"),
            ("raise PermissionError(13, 'SECRET')", "PermissionError in fake_plugin"),
            # 7. A Session checks these itself, but only when it is made.
            *((f"\n    found = Session('fake', 's', 'idle', 'native')\n    object.__setattr__(found, {name!r}, {value})\n    return [found]",
               f"wrong {name}") for name, value in (("state", "'made up'"), ("state", "None"), ("state", "['idle']"),
                                                    ("reason", "'made up'"), ("reason", "3"))),
            *((f"return [Session(**{{**dict(agent='fake', session_id='s', state='idle', state_source='native'), {name!r}: {value}}})]",
               f"wrong {name}")
              for name, value in (("agent", "'claude'"), ("session_id", "3"), ("session_id", "''"), ("state_source", "'herdr'"),
                                  ("pid", "1 << 40"), ("pid", "-1"), ("pid", "True"), ("since_ms", "1.5"), ("cwd", "Path('/x')"),
                                  ("client", "{}"), ("parent_session", "3"), ("orchestrator", "'t3code'"))),
            ("return [Session('fake', 's', 'made up', 'native')]", "ValueError"),
        ):
            with self.subTest(change=change):
                self.replace(f"def live(self, proc=None): {change}", "own_process = True")
                sources = open_sources()
                sessions, problems = live.read_all(sources=sources)
                self.assertEqual([(s.agent, s.session_id) for s in sessions], [("claude", "real")])
                self.assertEqual(len(problems), 1)
                self.assertIn("cannot read fake agent sessions: live failed", problems[0])
                self.assertIn(problem, problems[0])
                self.assertNotIn("SECRET", problems[0])
                live.origins(sources)
                self.assertIn(problem, self.checks()[0].message)
                self.assertEqual(self.collect()[0], {"claude": 1, "fake": 2})

    def test_a_shared_process_says_nothing_about_a_session(self):
        for own, pid in ((True, 7), (False, None)):
            self.replace(f"own_process = {own}", "def live(self, proc=None): return [Session('fake', 's', 'idle', 'native', pid=7)]")
            self.assertEqual(open_sources()[-1].live()[0].pid, pid)

    def test_wrong_values(self):
        for part, change in (
            *((("turns", f"{name}={value}") for name, value in (
                ("agent", "'claude'"), ("type", "'model_call'"), ("id", "''"), ("id", "3"), ("id", "'x' * 5000"),
                ("origin", "'robot'"), ("outcome", "'fine'"), ("start_ns", "1.5"), ("start_ns", "-1"),
                ("start_ns", "START + 9"), ("end_ns", "None"), ("end_ns", "1 << 63"), ("client", "3"), ("project", "Path('/x')"),
                ("title", "b'x'"), ("prompt", "['SECRET']"), ("orchestrator", "'herdr'")))),
            *((("model_calls", f"{name}={value}") for name, value in (
                ("turn_id", "3"), ("model", "3"), ("complete", "1"), ("error", "None"), ("stop_reason", "3"), ("tokens", "7"),
                ("tokens", "Tokens(input=-1)"), ("tokens", "Tokens(input=1.5)"), ("tokens", "Tokens(output=1 << 62)"),
                ("tokens", "Tokens(input=None)"), ("tokens", "Tokens(reasoning='x')"), ("calls", "0"), ("calls", "True"),
                ("cost_nano_usd", "0.1"), ("cost_nano_usd", "1 << 62"), ("provider", "3")))),
            *((("tool_calls", f"{name}={value}") for name, value in (
                ("name", "None"), ("model_call_id", "3"), ("end_ns", "'x'"), ("input", "{'a': 1}")))),
        ):
            with self.subTest(part=part, change=change):
                self.replace("def follow(self, path, content=None):\n    found = Follower(path)\n    found.update = self.odd(path)\n"
                             "    return found",
                             "def odd(self, path):\n    from dataclasses import replace\n    out = transcript(path)\n"
                             f"    out.{part} = [replace(out.{part}[0], {change})]\n    return lambda: out")
                turns, problems = self.collect()
                self.assertEqual(turns, {"claude": 1})
                self.assertEqual(len(problems), 2)
                self.assertRegex(problems[0], rf"follow failed: a {part[:-1]} (has a wrong {change.partition('=')[0]}|ends before)")
                self.assertNotIn("SECRET", problems[0])

    OTHER = ("def follow(self, path, content=None):\n    found, out = Follower(path), transcript(path)\n"
             "    out.{part} = [replace(event, session_id='other') for event in out.{part}]\n"
             "    found.update = lambda: out\n    return found")

    def test_an_event_of_another_session(self):
        for part in ("turns", "model_calls", "tool_calls"):
            with self.subTest(part=part):
                self.replace("from dataclasses import replace\nglobals()['replace'] = replace", self.OTHER.format(part=part))
                turns, problems = self.collect()
                self.assertEqual(turns, {"claude": 1})
                self.assertIn(f"follow failed: a {part[:-1]} has the session_id of another session", problems[0])

    def test_many_sessions_in_one_file(self):
        self.sessions("one")
        (self.home / ".fake" / "two.log").unlink()
        self.replace("from dataclasses import replace\nglobals()['replace'] = replace", "many_sessions = True", self.OTHER.format(part="turns"))
        store = self.store()
        self.assertEqual(self.collect(store), ({"claude": 1, "fake": 1}, []))
        self.assertEqual(store.db.execute("SELECT session_id FROM turns WHERE agent = 'fake'").fetchall(), [("other",)])

    def shared(self, *more):
        """Two sessions, of which the first one by name begins with a copy of the other."""
        for path in (self.home / ".fake").iterdir():
            path.unlink()
        self.sessions("a-copy", "z-original")
        self.replace("def follow(self, path, content=None):\n    from dataclasses import replace\n"
                     "    found, out = Follower(path), transcript(path)\n    out.fork = path.stem == 'a-copy'\n"
                     "    out.turns += [replace(out.turns[0], id='shared')]\n    found.update = lambda: out\n    return found", *more)

    def test_a_shared_turn_belongs_to_the_original(self):
        for more in ((), ("def originals(self, transcripts): return [(t, t) for t in sorted(transcripts, key=lambda t: t.session_id)]",)):
            with self.subTest(more=more):
                self.shared(*more)
                store = self.store()
                self.assertEqual(self.collect(store), ({"claude": 1, "fake": 3}, []))
                self.assertEqual(store.db.execute("SELECT session_id FROM turns WHERE id = 'shared'").fetchall(), [("z-original",)])
                with history.open_history(open_sources(), now_ns=LATER, directory=self.temp / "none") as report:
                    rows = report.db.execute("SELECT session_id FROM turns WHERE id = 'shared'").fetchall()
                    self.assertEqual([tuple(row) for row in rows], [("z-original",)])
                source = open_sources()[-1]
                pairs = source.originals([source.read(path) for path in source.find()])
                self.assertEqual([[t.id for t in kept.turns] for _, kept in pairs], [["z-original-t", "shared"], ["a-copy-t"]])

    def test_a_copied_profile_counts_once(self):
        """docs/events.md promises this, so a session that is there twice is not an error."""
        self.install()
        copy = self.temp / "profile"
        copy.mkdir()
        (copy / "one.log").write_text("x")
        self.settings.set_source_directories("fake", ["default", str(copy)])
        store = self.store()
        self.assertEqual(Collector(store, open_sources(self.settings.load())).collect(LATER), (8, []))

    def test_wrong_transcripts(self):
        for change, problem in (
            ("out = None", "a session is a NoneType"), ("out.turns = None", "TypeError"), ("out.turns = [3]", "a turn is a int"),
            ("out.turns = out.tool_calls", "a turn is a ToolCall"), ("out.session_id = 3", "wrong session_id"),
            ("out.fork = None", "wrong session_id, fork"), ("out.subagent = 'x'", "wrong subagent"),
            ("out.subagent = Subagent(3)", "wrong subagent"), ("out.hints = []", "wrong hints"),
            ("out.hints = {('turn', 'x'): 'other'}", "wrong hints"),
        ):
            with self.subTest(change=change):
                self.replace("def follow(self, path, content=None):\n    found = Follower(path)\n    out = transcript(path)\n"
                             f"    {change}\n    found.update = lambda: out\n    return found")
                turns, problems = self.collect()
                self.assertEqual(turns, {"claude": 1})
                self.assertIn(problem, problems[0])

    def test_nothing_is_lost_by_a_failure(self):
        self.replace("fail = True", "def originals(self, transcripts):\n    if Fake.fail: raise KeyError\n"
                     "    return super().originals(transcripts)")
        store, sources = self.store(), open_sources()
        collector = Collector(store, sources)
        self.assertEqual(len(collector.collect(LATER)[1]), 1)
        type(sources[-1].source).fail = False
        self.assertEqual(collector.collect(LATER + SECOND), (6, []))

    def test_a_session_that_is_due_is_not_tried_again_at_once(self):
        self.replace("fail = False", "def originals(self, transcripts):\n    if Fake.fail: raise KeyError\n"
                     "    return super().originals(transcripts)")
        store, sources = self.store(), open_sources()
        collector = Collector(store, sources)
        # The turn has only just ended, so it is saved a little later.
        collector.collect(START + 10)
        path = str(self.home / ".fake" / "one.log")
        due = store.due()[path]
        type(sources[-1].source).fail = True
        self.assertEqual(len(collector.collect(due, {Path(path)})[1]), 1)
        self.assertGreater(store.due()[path], due)

    def test_a_deleted_session_is_not_a_problem(self):
        self.install()
        store = self.store()
        collector = Collector(store, open_sources())
        collector.collect(LATER)
        gone = self.home / ".fake" / "one.log"
        gone.unlink()
        self.assertEqual(collector.collect(LATER, {gone}), (0, []))
        self.assertNotIn(str(gone), [path for path, in store.db.execute("SELECT path FROM files")])

    def test_a_deleted_session_does_not_show_its_content(self):
        self.replace("def follow(self, path, content=None):\n    path.unlink()\n    raise FileNotFoundError(2, 'SECRET')")
        for path in open_sources()[-1].find():
            code, _, err = self.run_cli("events", str(path))
            self.assertEqual(code, 1)
            self.assertIn("No such file or directory", err)
            self.assertNotIn("SECRET", err)

    def test_ctrl_c_still_works(self):
        for name, use in (("find", lambda source: source.find()), ("source_of", lambda source: source.source_of(source.root / "x")),
                          ("live", lambda source: source.live())):
            for stop in (KeyboardInterrupt, GeneratorExit):
                self.replace(f"def {name}(self, *_): raise {stop.__name__}")
                with self.assertRaises(stop):
                    use(open_sources()[-1])
        self.uninstall()
        self.install("raise KeyboardInterrupt\n")
        with self.assertRaises(KeyboardInterrupt):
            open_sources()

    def test_a_file_name_that_is_not_text(self):
        self.install()
        with contextlib.suppress(OSError):
            (self.home / ".fake" / os.fsdecode(b"\xff.log")).write_text("x")
            self.assertEqual(self.collect(), ({"claude": 1, "fake": 2}, []))
            self.assertIn("find failed: a file name is not UTF-8", self.checks()[0].message)

    def test_other_files_are_none_of_its_business(self):
        self.replace("def source_of(self, path): return self.root / 'one.log'")
        source = open_sources()[-1]
        self.assertIsNone(source.source_of(self.claude))
        self.assertEqual(source.source_of(self.home / ".fake" / "x"), self.home / ".fake" / "one.log")


class Content(PluginCase):
    def test_a_package_cannot_turn_it_on(self):
        self.install()
        self.sessions("one")
        source = open_sources()[-1]
        path, = source.find()
        for read in (lambda mode: source.read(path, content=mode), lambda mode: source.follow(path, content=mode).update()):
            shown = {mode: repr(read(mode)).count("SECRET") for mode in ("metadata_only", "no_tool_content", "full")}
            self.assertEqual(shown, {"metadata_only": 0, "no_tool_content": 2, "full": 4})
        self.assertNotIn("SECRET", repr(source.follow(path).update()))
        self.assertNotIn("SECRET", self.run_cli("events", str(path))[1])

    def test_originals_cannot_bring_it_back(self):
        self.replace("def originals(self, transcripts): return [(t, transcript(self.root / 'one.log')) for t in transcripts]")
        self.sessions("one")
        source = open_sources()[-1]
        (_, kept), = source.originals([source.read(source.find()[0], content="metadata_only")])
        self.assertEqual(len(kept.events()), 3)
        self.assertNotIn("SECRET", repr(kept))

    def test_long_content_is_cut(self):
        event = Turn("fake", "s", "t", "human", 1, 2, prompt="x" * 10**6)
        self.assertLess(len(guard.check_event(event, Turn, "fake").prompt), 10**5)


class Received(PluginCase):
    """An agent whose files a package reads, and which also sends telemetry to stintd."""

    def setUp(self):
        super().setUp()
        self.settings.set_receiver(True)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.settings.set_receiver_port(self.port)
        self.now, self.logged = made.NOON, []

    def add_package(self):
        # Each session is one request, at the second that its file has.
        self.install(FAKE.replace("    out = Transcript(path.stem)\n", "    out = Transcript(path.stem)\n"
                                  f"    START = {made.NOON} + int(path.read_text()) * 10**9\n"))

    def start(self):
        opened, watcher = sync.open_store(platforms.state_dir(), self.now, known_sources()), platforms.watcher()
        self.receiver = receiver.Receiver(self.logged.append, clock=lambda: self.now)
        self.service = service.Service(None, self.settings, opened, watcher, clock=lambda: self.now, log=self.logged.append,
                                       receiver=self.receiver)
        self.service.collector.origins = lambda sources: {}
        self.stop = contextlib.ExitStack()
        for close in (opened.close, watcher.close, self.receiver.stop):
            self.stop.callback(close)
        self.addCleanup(self.stop.close)
        self.look()

    def look(self):
        self.service.look_at = 0
        self.service.work()

    def file(self, at):
        folder = self.home / ".fake"
        folder.mkdir(exist_ok=True)
        (folder / f"at-{at}.log").write_text(str(at))

    def send(self, at):
        """One request as a span. Return what the receiver says about it."""
        body = made.to_json(made.traces(made.chat(1, trace=at, start=at, end=at + 1), service="fake"))
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}/v1/traces", body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as answer:
            return answer.read().decode()

    def request(self, at):
        """The same request in both."""
        self.now = made.NOON + (at + 2) * SECOND
        self.file(at)
        said = self.send(at)
        self.look()
        return said

    def times(self):
        """When the saved calls began, which reports must say too."""
        saved = [(start - made.NOON) // SECOND for start, in self.service.store.db.execute(
            "SELECT start_ns FROM model_calls WHERE agent = 'fake' ORDER BY start_ns")]
        self.assertEqual(self.reported(), saved)
        return saved

    def reported(self):
        with history.open_history(open_sources(self.settings.load()), self.now, platforms.state_dir()) as report:
            return [(start - made.NOON) // SECOND for start, in report.db.execute(
                "SELECT start_ns FROM model_calls WHERE agent = 'fake' ORDER BY start_ns")]

    def test_files_count_and_telemetry_does_not(self):
        self.add_package()
        self.start()
        self.assertIn("fake is counted from its files", self.request(10))
        self.assertEqual(self.times(), [10])
        # The choice of the user still wins.
        self.now = made.NOON + 15 * SECOND
        self.assertEqual(self.run_cli("config", "input", "set", "fake", "traces")[0], 0)
        self.service.load_settings()
        self.assertEqual(self.request(20), "{}")
        self.assertEqual(self.times(), [10, 20])
        self.now = made.NOON + 25 * SECOND
        self.assertEqual(self.run_cli("config", "input", "set", "fake", "files")[0], 0)
        self.service.load_settings()
        self.assertIn("counted from its files", self.request(30))
        self.assertEqual(self.times(), [10, 20, 30])
        self.assertRegex(self.run_cli("config", "input", "list")[1], r"fake +files +\(chosen\)")

    def test_a_package_that_comes_after_telemetry(self):
        self.start()
        self.file(5)
        for at in (10, 20):
            self.assertEqual(self.request(at), "{}")
        self.assertEqual(self.times(), [10, 20])
        self.stop.close()
        self.add_package()
        self.now = made.NOON + 25 * SECOND
        # From the files, only what is from before the telemetry. Reports know that before the service does.
        self.assertEqual(self.reported(), [5, 10, 20])
        self.start()
        self.assertEqual(self.times(), [5, 10, 20])
        self.assertIn("counted from its files", self.request(30))
        self.assertEqual(self.times(), [5, 10, 20, 30])

    def test_a_package_that_is_turned_off_or_removed(self):
        self.add_package()
        self.start()
        self.request(10)
        self.now = made.NOON + 15 * SECOND
        self.settings.set_source_enabled("fake", False)
        self.service.load_settings()
        # Its files are read when it is on again, so telemetry must not count in between.
        self.assertIn("counted from its files", self.request(20))
        self.assertEqual(self.times(), [10])
        self.assertEqual(self.listed(), ("files", ""))
        self.settings.set_source_enabled("fake", True)
        self.service.load_settings()
        self.look()
        self.assertEqual(self.times(), [10, 20])
        self.stop.close()
        self.uninstall()
        self.assertEqual(self.listed(), ("files", ""))
        self.settings.set_input("fake", "files")
        self.assertEqual(self.listed(), ("files", "(chosen)"))
        self.start()
        self.assertIn("counted from its files", self.request(30))
        self.assertIn("cannot read files of fake", self.run_cli("config", "input", "set", "fake", "files")[2])

    def listed(self):
        """The input of the agent and the note beside it, as `stintd config input list` shows them."""
        code, out, _ = self.run_cli("config", "input", "list")
        row = next((line.split(None, 2) for line in out.splitlines() if line.startswith("fake ")), None)
        shown = json.loads(self.run_cli("config", "input", "list", "--json")[1])["inputs"].get("fake")
        self.assertEqual((code, row and row[1]), (0, shown))
        return row and (row[1], "".join(row[2:]))

    def test_the_list_of_inputs_without_saved_periods(self):
        self.assertIsNone(self.listed())
        self.settings.set_input("fake", "files")
        # The receiver is on, and still nothing can read these files.
        self.assertEqual(self.listed(), ("traces", "(files cannot be read)"))
        self.settings.set_input("fake", "logs")
        self.assertEqual(self.listed(), ("logs", "(chosen)"))
        self.settings.set_receiver(False)
        self.assertEqual(self.listed(), ("traces", "(logs when otlp-receiver is on)"))
        platforms.state_dir().mkdir(parents=True)
        (platforms.state_dir() / sync.STATE).write_text("not a database")
        self.assertIn("cannot read the saved state", self.run_cli("config", "input", "list")[2])
        self.assertEqual(self.listed(), ("traces", "(logs when otlp-receiver is on)"))

    def test_a_package_cannot_pass_for_the_receiver(self):
        spool_dir().mkdir(parents=True)
        for change, problem in (
            ("many_agents = True", "only a built-in source can have many agents"),
            ("agent = 'otlp'", "belongs to a built-in source"),
            (f"@classmethod\ndef default_directory(cls, environ): return Path({str(spool_dir().parent)!r})",
             "overlaps the folder of otlp"),
        ):
            with self.subTest(change=change):
                self.replace(change)
                problems = []
                self.assertNotIn("fake", [s.id for s in open_sources(self.settings.load(), problems=problems)])
                self.assertIn(problem, str(problems))
        self.uninstall()
        self.install(name="otlp")
        self.assertIn("belongs to a built-in source", str(registry.problems()))
        for code in (FAKE.replace("out = Transcript(path.stem)", "out = Transcript(path.stem, input='traces')"),
                     FAKE.replace('id=f"{path.stem}-m"', 'id=f"otlp:{path.stem}"')):
            self.uninstall()
            self.install(code)
            self.sessions("one")
            counted, problems = self.collect()
            self.assertEqual((counted, len(problems)), ({"claude": 1}, 1))


class Guide(PluginCase):
    """The code in docs/adding-an-agent.md must work as it is."""

    def setUp(self):
        super().setUp()
        text = (ROOT / "docs" / "adding-an-agent.md").read_text(encoding="utf-8")
        self.files = dict(re.findall(r"^```\w+ file=(\S+)\n(.*?)^```$", text, re.M | re.S))
        self.work = self.temp / "work"
        for name, code in self.files.items():
            path = self.work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(code, encoding="utf-8")
        points = tomllib.loads(self.files["pyproject.toml"])["project"]["entry-points"][registry.GROUP]
        (name, value), = points.items()
        self.folder = self.install(self.files["stintd_example.py"], name, value, "stintd_example", "stintd-example")
        self.environ = {**os.environ, "PYTHONPATH": os.pathsep.join((str(self.folder), str(ROOT / "src")))}

    def python(self, *arguments, **more):
        done = subprocess.run([sys.executable, *arguments], cwd=self.work, env={**self.environ, **more}, capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def test_the_fixture_and_its_test(self):
        self.python("tests/make_fixtures.py")
        expected = (self.work / "tests" / "fixtures" / "example" / "expected.jsonl").read_text(encoding="utf-8")
        events = [json.loads(line) for line in expected.splitlines()]
        self.assertEqual([(e["type"], e["id"]) for e in events],
                         [("turn", "t1"), ("model_call", "m1"), ("model_call", "m2"), ("turn", "t2")])
        self.assertEqual(events[1]["tokens"], {"input": 100, "cache_read": 1000, "cache_write_5m": 0, "cache_write_1h": 0,
                                               "output": 50, "reasoning": None})
        # The price of a made-up model is unknown, not zero.
        self.assertGreater(events[1]["cost_nano_usd"], 0)
        self.assertIsNone(events[2]["cost_nano_usd"])
        self.python("-m", "unittest", "discover", "-s", "tests")

    def test_the_source_in_use(self):
        self.python("tests/make_fixtures.py")
        home = self.home / ".example-agent"
        (self.work / "tests" / "fixtures" / "example").rename(home)
        (home / "running").mkdir()
        for name, pid, status in (("a", os.getpid(), "busy"), ("b", os.getpid(), "new word"), ("gone", 1 << 22, "busy")):
            (home / "running" / f"{name}.json").write_text(json.dumps({"pid": pid, "status": status, "folder": "/work/demo"}))
        self.assertEqual(self.collect(now=LATER), ({"claude": 1, "example": 1}, []))
        sessions, problems = live.read_all(sources=open_sources())
        self.assertEqual(({s.session_id: s.state for s in sessions}, problems), ({"a": "working", "b": "unknown"}, []))
        self.assertEqual([c.status for c in self.checks("example")], ["ok"])

    @managing.needs_a_real_one
    def test_the_canary(self):
        agent = self.temp / "bin" / "example-agent"
        agent.parent.mkdir()
        agent.write_text(f"#!{sys.executable}\n" + textwrap.dedent('''
            import json, os, sys
            from pathlib import Path
            path = Path(os.environ["HOME"], ".example-agent", "sessions", "s.jsonl")
            path.parent.mkdir(parents=True)
            path.write_text("".join(json.dumps(row) + "\\n" for row in (
                {"kind": "prompt", "id": "t", "time": "2026-01-02T03:00:00Z", "text": sys.argv[1]},
                {"kind": "reply", "id": "m", "prompt": "t", "time": "2026-01-02T03:00:01Z", "model": "made-up",
                 "input_tokens": 1, "output_tokens": 2, "last": True})))
        '''))
        agent.chmod(0o700)
        self.assertEqual(self.python("canary.py", PATH=str(agent.parent)), "ok\n")

    def test_every_file_it_names_exists(self):
        text = (ROOT / "docs" / "adding-an-agent.md").read_text(encoding="utf-8")
        for link in re.findall(r"\]\(([^)#]+)[^)]*\)", text):
            self.assertTrue((ROOT / "docs" / link).exists(), link)


if __name__ == "__main__":
    unittest.main()
