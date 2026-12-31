"""Antigravity's ACP server in the folders T3 Code gives it, with made-up sessions."""

import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import cli, doctor, live, service
from stintd.antigravity import LOG, Antigravity, AntigravityAcp, AntigravityApp
from stintd.events import to_json
from stintd.orchestrator import Origin
from stintd.pricing import use as use_prices
from stintd.settings import Settings, SourceConfig
from stintd.sources import default_directory, inner_folder_hint, open_sources, source_for
from stintd.store import SECOND, Store
from stintd.sync import Collector, open_store
from stintd.watcher import Watcher
from test_agents import BASE, AgyHome

FIXTURES = Path(__file__).parent / "fixtures" / "antigravity-acp"
LATER = BASE + 3600 * SECOND


class Fixtures(unittest.TestCase):
    """The facts a reader would check by hand, apart from expected.jsonl."""

    @classmethod
    def setUpClass(cls):
        use_prices(None)
        source = AntigravityAcp(FIXTURES)
        cls.transcripts = [source.read(path) for path in source.find()]
        cls.events = [event for transcript in cls.transcripts for event in transcript.events()]

    def test_matches_the_expected_events(self):
        written = "".join(to_json(event) + "\n" for event in self.events)
        self.assertEqual(written.encode(), (FIXTURES / "expected.jsonl").read_bytes())

    def test_the_model_comes_from_each_step(self):
        self.assertEqual({e.id: e.model for e in self.events if e.type == "model_call"}, {
            "acp-main/1": "gemini-4-neon-high", "acp-main/4": None, "acp-main/5": "gemini-4-neon-high",
            "acp-main/8": "claude-opus-5-5-high", "acp-main/11": "made-up-model", "acp-helper/1": "gemini-4-neon-high",
            "acp-helper/3": "gemini-4-neon-high", "acp-other/1": "gemini-4-neon-high"})

    def test_who_ran_it(self):
        self.assertEqual({e.agent for e in self.events}, {"antigravity"})
        labelled = [e for e in self.events if e.type != "tool_call"]
        self.assertEqual({(e.client, e.orchestrator) for e in labelled}, {("acp", None)}, "a parser does not fill it in")
        hints = {key: name for transcript in self.transcripts for key, name in transcript.hints.items()}
        self.assertEqual(hints, {(e.type, e.id): "t3code" for e in labelled})

    def test_a_subagent_belongs_to_the_turn_that_launched_it(self):
        calls = [e for e in self.events if e.type == "model_call" and e.id.startswith("acp-helper")]
        self.assertEqual({(c.session_id, c.turn_id, c.parent_tool_id, c.subagent_name) for c in calls},
                         {("acp-main", "acp-main/7", "acp-main/9", "research")})


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        patch = mock.patch.dict(os.environ, {
            "HOME": str(self.temp), "T3CODE_HOME": str(self.temp / "t3"), "XDG_CONFIG_HOME": str(self.temp / "config"),
            "XDG_STATE_HOME": str(self.temp / "state"), "XDG_DATA_HOME": str(self.temp / "data")})
        patch.start()
        self.addCleanup(patch.stop)
        self.root = self.temp / "t3" / "userdata" / "providers" / "antigravity"
        self.cli = AgyHome(self.temp / ".gemini" / "antigravity-cli")
        self.app = AgyHome(self.temp / ".gemini" / "antigravity")

    def instance(self, name, root=None):
        """A data folder of T3 Code's. It has the same files as the CLI's."""
        return AgyHome((root or self.root) / name / "antigravity-acp")

    def talk(self, home, conversation, at=0):
        home.ask(conversation, 0, at)
        home.model(conversation, 1, at + 1)
        return home.log(conversation)

    def store(self, name="state.db"):
        store = Store(self.temp / name, "host", 0)
        self.addCleanup(store.close)
        return store

    def saved(self, store):
        """{(session, client, orchestrator)} of the saved turns and model calls."""
        return {tuple(row) for table in ("turns", "model_calls")
                for row in store.db.execute(f"SELECT session_id, client, orchestrator FROM {table}")}


class Discovery(Case):
    def test_every_instance_is_found(self):
        paths = [self.talk(self.instance(name), f"in-{name}") for name in ("aa", "bb")]
        # None of these is an instance's own conversation.
        self.talk(AgyHome(self.root / "aa" / "config"), "other")
        self.talk(AgyHome(self.root / "antigravity-acp"), "too-high")
        self.talk(AgyHome(self.root.parent / "claude" / "aa" / "antigravity-acp"), "other-agent")
        (self.root / "aa" / "GEMINI.md").touch()
        self.assertEqual(AntigravityAcp().find(), paths)

    def test_the_folder_follows_t3code_home(self):
        self.assertEqual(default_directory("antigravity-acp", {"T3CODE_HOME": "/data/t3", "HOME": "/h"}),
                         Path("/data/t3/userdata/providers/antigravity"))
        self.assertEqual(default_directory("antigravity-acp", {"T3CODE_HOME": " ", "HOME": "/h"}),
                         Path("/h/.t3/userdata/providers/antigravity"))
        self.assertEqual(AntigravityAcp().root, self.root)
        path = self.talk(self.instance("aa"), "main")
        usual = self.talk(self.instance("bb", self.temp / ".t3" / "userdata" / "providers" / "antigravity"), "usual")
        find = lambda: next(s for s in open_sources() if s.id == "antigravity-acp").find()
        self.assertEqual(find(), [path])
        with mock.patch.dict(os.environ):
            del os.environ["T3CODE_HOME"]
            self.assertEqual(find(), [usual])

    def test_which_file_belongs_to_a_conversation(self):
        source, path = AntigravityAcp(), self.instance("aa").log("main")
        self.assertEqual(source.source_of(path), path)
        for other in (path.with_name("transcript_full.jsonl"), self.cli.log("main"), self.root.joinpath("aa", *LOG),
                      self.root.joinpath("aa", "config", "brain", "main", *LOG),
                      self.root.joinpath("aa", "antigravity-acp", "implicit", "main", *LOG),
                      self.root.joinpath("x", "aa", "antigravity-acp", "brain", "main", *LOG)):
            self.assertIsNone(source.source_of(other), other)

    def test_which_folders_are_watched(self):
        watches = lambda path: AntigravityAcp().watches(Path(path).parts)
        brain = "aa/antigravity-acp/brain"
        for path in ("", "aa", "aa/antigravity-acp", brain, f"{brain}/c", f"{brain}/c/.system_generated",
                     f"{brain}/c/.system_generated/logs"):
            self.assertTrue(watches(path), path)
        for path in ("aa/config", "aa/antigravity-acp/conversations", "aa/config/brain", f"{brain}/c/files",
                     f"{brain}/c/.system_generated/steps", f"{brain}/c/.system_generated/logs/chunks"):
            self.assertFalse(watches(path), path)

    def test_the_source_is_chosen_from_the_path(self):
        path = self.talk(self.instance("aa"), "main")
        for sources in (None, open_sources()):
            source, found = source_for(path, sources)
            self.assertEqual((source.id, source.root, found), ("antigravity-acp", self.root, path))
        # The name alone does not show that T3 Code made the folder.
        for other in (AgyHome(self.temp / "antigravity-acp"), AgyHome(self.temp / "x" / "y" / "z" / "antigravity-acp")):
            self.assertEqual(source_for(other.log("main"))[0].id, "antigravity")

    def test_an_inner_folder_is_noticed(self):
        self.assertEqual(inner_folder_hint("antigravity-acp", self.root / "aa" / "antigravity-acp"), self.root)
        self.assertIsNone(inner_folder_hint("antigravity-acp", self.root))
        self.assertIsNone(inner_folder_hint("antigravity", self.root / "aa" / "antigravity-acp"))


class Saving(Case):
    def test_client_and_orchestrator(self):
        """They are known without T3 Code's database, and the other two sources stay as they were."""
        self.talk(self.instance("aa"), "acp")
        self.talk(self.cli, "cli")
        self.talk(self.app, "app")
        store = self.store()
        self.assertEqual(Collector(store, open_sources()).collect(LATER), (6, []))
        self.assertEqual(self.saved(store), {("acp", "acp", "t3code"), ("cli", "cli", None), ("app", "app", None)})
        turns = [c.labels for c in store.counters() if c.name == "stintd.turns"]
        self.assertEqual(sorted((c["client"], c.get("orchestrator")) for c in turns),
                         [("acp", "t3code"), ("app", None), ("cli", None)])

    def test_the_other_sources_are_unchanged(self):
        self.talk(self.instance("aa"), "acp")
        for home, kind, client in ((self.cli, Antigravity, "cli"), (self.app, AntigravityApp, "app")):
            path = self.talk(home, "main")
            source = kind()
            self.assertEqual((source.root, source.find()), (home.source.root, [path]))
            out = source.read(path)
            self.assertEqual(({e.client for e in out.events()}, out.hints), ({client}, {}))
            self.assertEqual(source_for(path)[0].id, source.id)

    def test_what_was_seen_wins_over_the_folder(self):
        """The same order as for the entrypoint that Claude writes (decision 12)."""
        for conversation in ("plain", "terminal", "unseen"):
            self.talk(self.instance("aa"), conversation)
        seen = {("antigravity", "plain"): Origin(None), ("antigravity", "terminal"): Origin("herdr")}
        store = self.store()
        Collector(store, [AntigravityAcp()], origins=lambda sources: seen).collect(LATER)
        self.assertEqual(self.saved(store), {("plain", "acp", None), ("terminal", "acp", "herdr"), ("unseen", "acp", "t3code")})

    def test_its_process_says_nothing_about_a_session(self):
        """One server runs every session, so looking at processes never overrules the folder."""
        self.talk(self.instance("aa"), "main")
        with mock.patch("stintd.live._live_one", side_effect=AssertionError("looked")):
            self.assertEqual(live.origins([AntigravityAcp()]), {})

    def test_a_report_without_the_service(self):
        self.talk(self.instance("aa"), "main")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["sessions", "--json"]), 0)
        self.assertIn('"client": "acp"', out.getvalue())
        self.assertIn('"orchestrator": "t3code"', out.getvalue())

    def test_a_folder_that_the_user_added_to_the_cli_is_counted_once(self):
        home = self.instance("aa")
        self.talk(home, "main")
        config = mock.Mock(sources={"antigravity": SourceConfig(directories=("default", str(home.root)))})
        store = self.store()
        self.assertEqual(Collector(store, open_sources(config)).collect(LATER), (2, []))
        self.assertEqual({row[1] for row in self.saved(store)}, {"cli"})

    def test_older_usage_is_not_new_after_an_upgrade(self):
        """Versions without this source did not count it, so it starts when it is first read."""
        path = self.temp / "stintd"
        open_store(path, 5).close()
        with closing(sqlite3.connect(path / "state.db")) as db, db:
            db.execute("DROP TABLE roots")
            db.execute("DELETE FROM meta WHERE key IN ('identity', 'roots_ready')")
            db.execute("PRAGMA user_version = 2")
        sources = open_sources()
        store = open_store(path, 100, sources)
        self.addCleanup(store.close)
        store.ensure_roots(sources, 100)
        since = {name: at for name, at in store.db.execute("SELECT source, since_ns FROM roots")}
        self.assertEqual((since["antigravity"], since["antigravity-app"], since["antigravity-acp"]), (5, 5, 100))


class Running(Case):
    """The service, with real notifications from Linux."""

    def start(self):
        self.now = LATER
        self.state, self.watcher = self.store(), Watcher()
        self.addCleanup(self.watcher.close)
        self.service = service.Service([AntigravityAcp()], Settings(self.temp / "settings"), self.state, self.watcher,
                                       lambda: self.now, [].append)
        self.service.work()

    def settle(self):
        """A few seconds of running, which is less than the wait for a full look."""
        for _ in range(4):
            self.service.file_events()
            self.now += 2 * SECOND
            self.service.work()

    def sessions(self):
        return {session for session, in self.state.db.execute("SELECT session_id FROM turns")}

    def test_a_new_instance_is_noticed(self):
        self.talk(self.instance("aa"), "first")
        self.start()
        self.assertEqual(self.sessions(), {"first"})
        self.talk(self.instance("bb"), "second")
        self.settle()
        self.assertEqual(self.sessions(), {"first", "second"})
        # And then every change in it.
        self.assertIn(self.instance("bb").log("second").parent, {folder for folder, _ in self.watcher.folders.values()})
        self.talk(self.instance("bb"), "third")
        self.settle()
        self.assertEqual(self.saved(self.state), {(name, "acp", "t3code") for name in ("first", "second", "third")})

    def test_an_instance_that_is_made_step_by_step(self):
        self.root.mkdir(parents=True)
        self.start()
        folder = self.instance("aa").log("main").parent
        for path in [*reversed(folder.relative_to(self.root).parents), folder.relative_to(self.root)][1:]:
            (self.root / path).mkdir()
            self.settle()
        self.talk(self.instance("aa"), "main")
        self.service.file_events()
        self.assertEqual(self.service.changed, {self.instance("aa").log("main")})

    def test_t3_code_that_first_uses_antigravity_later(self):
        """A missing folder is not a problem, and is looked for again like that of any other agent."""
        self.start()
        self.assertGreater(self.service.next_ns(), self.now + 60 * SECOND)
        self.talk(self.instance("aa"), "main")
        self.now += service.LOOK_EVERY_NS
        self.service.work()
        self.assertEqual(self.sessions(), {"main"})
        self.talk(self.instance("bb"), "second")
        self.settle()
        self.assertEqual(self.sessions(), {"main", "second"})


class Doctor(Case):
    def examine(self):
        checks = doctor.examine(None, Settings(self.temp / "settings"), self.temp / "state", False, LATER)
        return next(c for c in checks if c.name == "antigravity acp")

    def test_it_is_listed(self):
        self.assertEqual((self.examine().status, self.examine().message), ("off", "not found"))
        self.root.mkdir(parents=True)
        self.assertEqual((self.examine().status, self.examine().message), ("off", "no sessions yet"))
        self.talk(self.instance("aa"), "main")
        found = self.examine()
        self.assertEqual((found.status, found.directory), ("ok", str(self.root)))

    def test_it_can_be_turned_off(self):
        self.talk(self.instance("aa"), "main")
        with contextlib.redirect_stdout(io.StringIO()):
            Settings(self.temp / "settings").set_source_enabled("antigravity-acp", False)
        self.assertEqual(self.examine().message, "disabled in settings")
        self.assertEqual(json.loads((self.temp / "settings" / "config.json").read_text())["sources"],
                         {"antigravity-acp": {"enabled": False}})


if __name__ == "__main__":
    unittest.main()
