"""The Antigravity and Grok Build desktop apps, with made-up sessions."""

import contextlib
import io
import json
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import cli, live, store
from stintd.antigravity import AntigravityApp
from stintd.grok_app import GrokApp
from stintd.otlp import span
from stintd.settings import expanded_directory
from stintd.source import config_home, home_dir
from stintd.sources import default_directory, expand_directory, source_for
from stintd.store import SECOND, Store
from stintd.sync import Collector
from test_agents import BASE, MS, AgyHome, files_under
from test_live import Live

T0 = BASE // MS


class Antigravity(Live):
    def test_the_same_files_in_another_folder(self):
        home = AgyHome(self.temp / "antigravity")
        home.source = AntigravityApp(self.temp / "antigravity")
        home.ask("main", 0, 0)
        home.model("main", 1, 5, model="gemini-4-hydrogen-tiered-high")
        path = home.log("main")
        out = home.source.read(path)
        self.assertEqual([e.client for e in out.events()], ["app", "app"])
        self.assertIsNotNone(out.model_calls[0].cost_nano_usd)
        self.assertIsInstance(source_for(path)[0], AntigravityApp)
        self.hold(home.root / "presence" / "main.lock")
        self.assertEqual([(s.client, s.state) for s in live.antigravity_app(home.root, self.proc)], [("app", "unknown")])


class GrokBuild(Live):
    def setUp(self):
        super().setUp()
        self.source = GrokApp(self.temp / "Cursor")
        self.path = self.source.root / "state.vscdb"
        self.source.root.mkdir(parents=True)
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("CREATE TABLE cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
        self.db.execute("CREATE TABLE composerHeaders (composerId TEXT PRIMARY KEY, value TEXT)")
        self.put("composerData:broken", "{")
        self.put("composerData:null", None)
        self.lists, self.created = {}, 0

    def put(self, key, value):
        self.db.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", (key, value if value is None or isinstance(value, str) else json.dumps(value)))

    def about(self, session, status="completed", updated=0, split=True, parent=None, model="grok-4.7"):
        """Describe a session. The message list is split off, as newer versions do."""
        headers = self.lists.setdefault(session, [])
        self.created += 1
        data = {"composerId": session, "status": status, "lastUpdatedAt": T0 + updated, "createdAt": T0 + self.created,
                "modelConfig": {"modelName": model}, "name": "SECRET"}
        if parent:
            data["subagentInfo"] = {"parentComposerId": parent, "subagentTypeName": "explore"}
        if split:
            data |= {"headerLog": {"chunkSize": 2}, "fullConversationHeadersOnly": []}
            for n in range(0, len(headers), 2):
                self.put(f"composerConvHeaders:{session}:{n // 2:06}", headers[n : n + 2])
        else:
            data["fullConversationHeadersOnly"] = headers
        self.put(f"composerData:{session}", data)
        self.db.execute("INSERT OR REPLACE INTO composerHeaders VALUES (?, ?)", (session, json.dumps(
            {"workspaceIdentifier": {"uri": {"fsPath": "/work/app"}}})))

    def message(self, session, name, at, end=None, kind=2, **data):
        header = {"bubbleId": name, "type": kind, "startedAtMs": T0 + at, **({"completedAtMs": T0 + end} if end else {})}
        headers = self.lists.setdefault(session, [])
        headers[:] = [h for h in headers if h["bubbleId"] != name] + [header]
        self.put(f"bubbleId:{session}:{name}", {"type": kind, "text": "SECRET", "tokenCount": {"inputTokens": 0, "outputTokens": 0}, **data})

    def ask(self, session, name, at, **data):
        self.message(session, name, at, at, 1, **data)

    def tool(self, session, name, at, end=None, tool="read_file_v2", status="completed", **more):
        self.message(session, name, at, end, toolFormerData={
            "name": tool, "status": status, "params": "SECRET", "result": "SECRET", "additionalData": more})

    def read(self):
        return self.source.read(self.path)

    def outcomes(self):
        return [(t.outcome, (t.end_ns - BASE) // MS) for t in self.read().turns]

    def test_a_turn(self):
        self.ask("a", "q", 1000, modelInfo={"modelName": "grok-4.6"})
        self.message("a", "think", 2000)
        self.tool("a", "t1", 3000, 4000)
        self.tool("a", "t2", 3000, 3500, "run_terminal_command_v2", status="error")
        self.tool("a", "t3", 3000, 3600, "run_terminal_command_v2", **{"status": "completed"})
        self.message("a", "end", 5000, turnDurationMs=5500)
        for split in (True, False):
            self.about("a", split=split)
            out = self.read()
            turn, call = out.turns[0], out.model_calls[0]
            self.assertEqual((turn.id, turn.origin, turn.outcome, turn.client, turn.agent), ("q", "human", "completed", "app", "grok"))
            self.assertEqual((turn.start_ns - BASE, turn.end_ns - BASE), (1000 * MS, 6500 * MS))
            self.assertEqual((call.model, call.tokens, call.cost_nano_usd, call.complete), ("grok-4.6", None, None, True))
            self.assertEqual([(t.name, t.error, t.end_ns - t.start_ns) for t in out.tool_calls],
                             [("read_file_v2", False, 1000 * MS), ("run_terminal_command_v2", True, 500 * MS),
                              ("run_terminal_command_v2", False, 600 * MS)])

    def test_unknown_tokens_are_not_zero(self):
        self.ask("a", "q", 0)
        self.message("a", "end", 1, turnDurationMs=2)
        self.about("a")
        out = self.read()
        self.assertEqual(store.counts(out.model_calls[0]), [])
        self.assertEqual(store.counts(out.turns[0])[0][0], "stintd.turns")
        keys = {a["key"] for a in span(out.model_calls[0])["attributes"]}
        self.assertFalse([k for k in keys if "usage" in k or "cost" in k])
        self.assertEqual(cli.usage_by_model([out]), {})

    def test_outcomes_as_they_were_seen(self):
        self.ask("a", "q1", 1000)
        # Just after it was asked, the app already writes "aborted".
        self.about("a", "aborted", updated=800)
        self.assertEqual(self.outcomes(), [(None, 1000)])
        self.message("a", "m1", 2000)
        self.about("a", "aborted", updated=9000)
        self.assertEqual(self.outcomes(), [("interrupted", 9000)])
        self.tool("a", "t1", 10_000, tool="ask_question", status="pending")
        self.about("a", "completed", updated=800)
        self.assertEqual(self.outcomes(), [(None, 10_000)])
        self.tool("a", "t1", 10_000, 11_000, tool="ask_question", status="submitted")
        self.about("a", "completed", updated=800)
        self.assertEqual(self.outcomes(), [(None, 11_000)])
        self.message("a", "m2", 12_000, turnDurationMs=12_000)
        self.ask("a", "q2", 20_000)
        self.ask("a", "q3", 30_000)
        self.message("a", "m3", 31_000)
        self.about("a", "completed", updated=29_800)
        self.assertEqual(self.outcomes(), [("completed", 13_000), ("interrupted", 20_000), ("completed", 31_000)])

    def test_a_fork_counts_only_what_is_new(self):
        self.ask("a", "q1", 0)
        self.tool("a", "t1", 1, 2)
        self.about("a")
        # Copied questions keep their ids. Copied replies do not.
        self.ask("b", "q1", 0)
        self.tool("b", "t1copy", 1, 2)
        self.ask("b", "q2", 5)
        self.tool("b", "t2", 6, 7)
        self.about("b")
        out = self.read()
        self.assertEqual([(t.session_id, t.id) for t in out.turns], [("a", "q1"), ("b", "q2")])
        self.assertEqual([t.id for t in out.tool_calls], ["t1", "t2"])

    def test_subagents(self):
        self.ask("c", "cq", 3)
        self.tool("c", "launch2", 4, 9, "task_v2", subagentComposerId="g")
        self.about("c", parent="a", model="composer-2.5")
        self.ask("g", "gq", 5)
        self.message("g", "gm", 6)
        self.about("g", parent="c")
        self.ask("a", "q", 0)
        self.about("a", "aborted")
        # Not sent until the launch is known.
        self.assertEqual({c.complete for c in self.read().model_calls}, {False})
        self.tool("a", "launch", 2, 10, "task_v2", subagentComposerId="c")
        self.about("a")
        out = self.read()
        self.assertEqual([t.id for t in out.turns], ["q"])
        calls = {c.subagent_id: c for c in out.model_calls}
        self.assertEqual({(c.session_id, c.turn_id, c.complete) for c in calls.values()}, {("a", "q", True)})
        self.assertEqual((calls["c"].parent_tool_id, calls["c"].subagent_name, calls["g"].parent_tool_id), ("launch", "explore", "launch2"))

    def test_step_by_step_gives_the_same_as_at_once(self):
        now = [BASE]
        steps = Collector(Store(self.temp / "steps.db", "h", 0), [self.source])
        self.addCleanup(steps.store.close)
        for action in (
            lambda: (self.ask("a", "q1", 0), self.about("a", "aborted")),
            lambda: (self.tool("a", "t1", 30_000, status="loading"), self.about("a", "aborted")),
            lambda: (self.tool("a", "t1", 30_000, 50_000, "task_v2", subagentComposerId="c"), self.about("a", "aborted")),
            lambda: (self.ask("c", "cq", 60_000), self.message("c", "cm", 61_000, turnDurationMs=2000), self.about("c", parent="a")),
            lambda: self.about("a"),
            # The end can be written after the description.
            lambda: self.message("a", "m1", 90_000, turnDurationMs=95_000),
            lambda: self.about("a"),
            lambda: (self.ask("a", "q2", 200_000), self.message("a", "m2", 201_000, turnDurationMs=2000), self.about("a")),
        ):
            action()
            now[0] += 40 * SECOND
            self.assertEqual(steps.collect(now[0])[1], [])
        now[0] = BASE + 3600 * SECOND
        steps.collect(now[0])
        once = Collector(Store(self.temp / "once.db", "h", 0), [self.source])
        self.addCleanup(once.store.close)
        once.collect(now[0])
        rows = [sorted(c.store.db.execute("SELECT * FROM seen")) for c in (steps, once)]
        self.assertEqual(*rows)
        self.assertEqual(len(rows[0]), 2 + 3 + 1)
        self.assertEqual([[(c.name, c.labels, c.value) for c in x.store.counters()] for x in (steps, once)],
                         [[("stintd.turns", {"agent": "grok", "client": "app", "origin": "human", "outcome": "completed"}, 2)]] * 2)
        sessions = steps.followers[self.path][0].sessions
        self.assertEqual({i: (s.saved, s.turns) for i, s in sessions.items()}, {"a": ({"q1", "q2"}, []), "c": ({"cq"}, [])})

    def test_nothing_private_is_kept_and_nothing_is_written(self):
        self.ask("a", "q", 0)
        self.tool("a", "t", 1, 2)
        self.about("a")
        before = files_under(self.temp)
        follower = self.source.follow(self.path)
        self.assertNotIn("SECRET", repr(follower.update()) + repr(vars(follower)))
        self.assertEqual(files_under(self.temp), before)
        self.assertIsInstance(source_for(self.path)[0], GrokApp)
        self.assertEqual(self.source.source_of(Path(f"{self.path}-wal")), self.path)
        self.db.execute("DROP TABLE cursorDiskKV")
        with self.assertRaisesRegex(ValueError, "cannot read"):
            self.read()

    def look(self, started=-1000, comm="cursor"):
        """The live sessions, with an app that started at this time."""
        self.hold(Path(f"{self.path}-shm"), 42, "POSIX", "128", comm)
        boot = BASE // SECOND - 1000
        ticks = (1_000_000 + started) * os.sysconf("SC_CLK_TCK") // 1000
        (self.proc / "stat").write_text(f"cpu 1\nbtime {boot}\n")
        (self.proc / "42" / "stat").write_text(f"42 (cursor) {' '.join(['S'] + ['0'] * 18)} {ticks} 0\n")
        return self.seen(live.grok_build(self.temp / "Cursor", self.proc))

    def test_live(self):
        self.assertEqual(self.look(), [])
        self.ask("a", "q", 1000)
        self.about("a", "aborted", updated=800)
        self.assertEqual(self.look(), [("a", "working", None, 1000)])
        session = live.grok_build(self.temp / "Cursor", self.proc)[0]
        self.assertEqual((session.agent, session.client, session.cwd, session.pid), ("grok", "app", "/work/app", 42))
        self.assertEqual(self.look(comm="python3"), [])
        # It was running when an earlier app crashed.
        self.assertEqual(self.look(started=5000), [])
        waits = lambda name, status: self.message(
            "a", "t", 2000, toolFormerData={"name": name, "additionalData": {"status": status}})
        waits("run_terminal_command_v2", "pending")
        self.about("a", "completed")
        self.assertEqual(self.look(), [("a", "blocked", "permission", 2000)])
        waits("ask_question", "pending")
        self.assertEqual(self.look(), [("a", "blocked", "question", 2000)])
        waits("ask_question", "submitted")
        self.message("a", "end", 3000, turnDurationMs=2500)
        self.about("a")
        self.assertEqual(self.look(), [])

    def test_a_subagent_that_asks_blocks_its_session(self):
        self.ask("a", "q", 1000)
        self.about("a", "aborted")
        self.ask("c", "cq", 2000)
        self.message("c", "ct", 2500, toolFormerData={"name": "shell", "additionalData": {"status": "pending"}})
        self.about("c", "aborted", parent="a")
        self.assertEqual(self.look(), [("a", "blocked", "permission", 2500)])

    def test_usage_says_what_is_missing(self):
        self.ask("a", "q", 0)
        self.message("a", "m", 1)
        self.about("a")
        nowhere = dict.fromkeys(("HOME", "CLAUDE_CONFIG_DIR", "GROK_HOME", "CODEX_HOME", "COPILOT_HOME", "GEMINI_CLI_HOME", "XDG_DATA_HOME"), "/nonexistent")
        # The folder for app data has another name on other systems.
        with mock.patch("sys.platform", "linux"), mock.patch.dict(os.environ, nowhere | {"XDG_CONFIG_HOME": str(self.temp)}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["usage"]), 0)
        self.assertIn("1 turns in the Grok Build app are not included", err.getvalue())


class Folders(unittest.TestCase):
    def test_where_each_system_keeps_the_data_of_apps(self):
        for platform, environ, folder in (
            ("linux", {"HOME": "/h"}, "/h/.config"),
            ("linux", {"HOME": "/h", "XDG_CONFIG_HOME": "/x", "APPDATA": "/a"}, "/x"),
            ("darwin", {"HOME": "/h"}, "/h/Library/Application Support"),
            # Apps on macOS do not look at it.
            ("darwin", {"HOME": "/h", "XDG_CONFIG_HOME": "/x"}, "/h/Library/Application Support"),
            ("win32", {"USERPROFILE": "/u", "APPDATA": "/a", "XDG_CONFIG_HOME": "/x"}, "/a"),
            ("win32", {"USERPROFILE": "/u", "HOME": "/h"}, "/u/AppData/Roaming"),
            ("win32", {"HOME": "/h"}, "/h/AppData/Roaming"),
        ):
            with self.subTest(platform=platform, environ=environ):
                self.assertEqual(config_home(environ, platform), Path(folder))
                with mock.patch("sys.platform", platform):
                    self.assertEqual(config_home(environ), Path(folder))

    def test_the_home_folder(self):
        for platform, environ, folder in (
            ("win32", {"USERPROFILE": "/u"}, Path("/u")), ("win32", {"USERPROFILE": "/u", "HOME": "/h"}, Path("/h")),
            ("linux", {"USERPROFILE": "/u"}, Path.home()),
        ):
            with self.subTest(platform=platform, environ=environ):
                self.assertEqual(home_dir(environ, platform), folder)
                with mock.patch("sys.platform", platform):
                    self.assertEqual(expand_directory("~/work", "claude", environ), folder / "work")
                    self.assertEqual(expanded_directory("~/work", environ), str(folder / "work"))

    def test_the_usual_folder_of_each_source(self):
        """Made-up environments. Nothing here has been tried on macOS or Windows."""
        inside = {
            "claude": ".claude", "antigravity": ".gemini/antigravity-cli", "antigravity-app": ".gemini/antigravity",
            "antigravity-acp": ".t3/userdata/providers/antigravity", "grok": ".grok", "grok-sdk": ".cursor",
            "opencode": ".local/share/opencode", "codex": ".codex", "copilot-cli": ".copilot", "gemini-cli": ".gemini"}
        for platform, environ, apps in (
            ("linux", {"HOME": "/h"}, "/h/.config"), ("darwin", {"HOME": "/h"}, "/h/Library/Application Support"),
            ("win32", {"USERPROFILE": "/h"}, "/h/AppData/Roaming"), ("win32", {"USERPROFILE": "/h", "APPDATA": "/a"}, "/a"),
        ):
            with self.subTest(platform=platform, environ=environ), mock.patch("sys.platform", platform):
                wanted = {name: Path("/h", path) for name, path in inside.items()} | {
                    "claude-cowork": Path(apps, "Claude", "local-agent-mode-sessions"), "grok-app": Path(apps, "Cursor")}
                self.assertEqual({name: default_directory(name, environ) for name in wanted}, wanted)


if __name__ == "__main__":
    unittest.main()
