"""Settings, sources, identity, and reload. Every record here is made up."""

import contextlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import cli, doctor, live, otlp, platforms, service
from stintd.claude_transcript import Claude, Cowork
from stintd.events import ModelCall, Tokens, Turn
from stintd.grok import Grok
from stintd.pricing import load_user
from stintd.settings import Settings
from stintd.sources import _realpath, open_sources, source_for
from stintd.store import SCHEMA_VERSION, Store
from stintd.sync import Collector, sync
from stintd import settings as settings_mod
from stintd import systemd
from test_sync import AFTER, BEFORE, HOUR, SyncCase, attributes


def write_config(directory, data):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "config.json").write_text(json.dumps(data), encoding="utf-8")


class SettingsLoad(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name) / "stintd"
        self.settings = Settings(self.directory)

    def test_defaults(self):
        config = self.settings.load()
        self.assertEqual(config.content, "metadata_only")
        self.assertEqual(config.project_path, "none")
        self.assertEqual(config.attributes, {})
        self.assertTrue(all(source.enabled and source.directories == ("default",) for source in config.sources.values()))

    def test_valid_snapshot(self):
        write_config(self.directory, {
            "host_name": "work-laptop",
            "resource_attributes": {"team": "platform"},
            "sources": {"claude": {"directories": ["default", "/tmp/claude-work"]}, "grok": {"enabled": False}},
        })
        config = self.settings.load()
        self.assertEqual((config.host, config.attributes["team"]), ("work-laptop", "platform"))
        self.assertEqual(config.sources["claude"].directories, ("default", "/tmp/claude-work"))
        self.assertFalse(config.sources["grok"].enabled)

    def test_invalid_values(self):
        cases = [
            {"host_name": ""},
            {"host_name": " padded"},
            {"host_name": "x" * 256},
            {"resource_attributes": {"Host.Name": "x"}},
            {"resource_attributes": {"service.name": "x"}},
            {"resource_attributes": {"stintd.x": "x"}},
            {"resource_attributes": {"stintd_project_path": "x"}},
            {"resource_attributes": {"stintd-project-path": "x"}},
            {"resource_attributes": {"host_name": "x"}},
            {"resource_attributes": {"service_name": "x"}},
            {"resource_attributes": {"job": "x"}},
            {"resource_attributes": {"team.name": "a", "team_name": "b"}},
            {"resource_attributes": {"token": "sk-ant-" + "a" * 20}},
            {"sources": {"claude": {"enable": False}}},
            {"sources": {"claude": {"directories": []}}},
            {"sources": {"claude": {"directories": ["relative"]}}},
            {"sources": {"claude": {"directories": ["$HOME/x"]}}},
            {"sources": {"claude": {"options": {}}}},
            {"sources": {"claude": {"enabled": "no"}}},
            {"project_path": "path"},
            {"project_path": ""},
        ]
        for data in cases:
            with self.subTest(data=data):
                write_config(self.directory, data)
                with self.assertRaises(ValueError):
                    self.settings.load()

    def test_snapshot_backends_carry_otlp_options(self):
        url = "https://otlp.example.invalid/v1/traces"
        write_config(self.directory, {
            "traces_url": url,
            "traces_encoding": "protobuf",
            "traces_compression": "gzip",
            "traces_headers": {"server": settings_mod.server(url), "values": {"x-scope-orgid": "team-a"}},
        })
        (self.directory / "credentials.json").write_text(json.dumps({
            "traces": {"server": settings_mod.server(url), "authorization": "Bearer made-up-token",
                       "headers": {"x-made-up-key": "made-up-value"}},
        }), encoding="utf-8")
        config = self.settings.load()
        backend = config.backends["traces"]
        self.assertEqual(backend, self.settings.backend("traces"))
        self.assertEqual((backend.encoding, backend.compression), ("protobuf", "gzip"))
        self.assertEqual(backend.headers, (("x-made-up-key", "made-up-value"), ("x-scope-orgid", "team-a")))
        self.assertIn("made-up-token", backend.secrets)
        self.assertEqual(config.warnings, ())

    def test_deeply_nested_json_is_invalid(self):
        with mock.patch.object(settings_mod.json, "loads", side_effect=RecursionError):
            with self.assertRaises(ValueError) as raised:
                settings_mod.loads("[]")
        self.assertIn("nested too deeply", str(raised.exception))

    def test_unknown_keys_are_kept(self):
        write_config(self.directory, {"future": 1, "sources": {"plugin": {"enabled": True}}})
        config = self.settings.load()
        self.assertIn("unknown setting future", config.warnings)
        self.assertIn("unknown source plugin", config.warnings)
        self.settings.set_host_name("box")
        saved = json.loads((self.directory / "config.json").read_text())
        self.assertEqual(saved["future"], 1)
        self.assertEqual(saved["sources"]["plugin"], {"enabled": True})

    def test_broken_prices_fail_the_snapshot(self):
        self.directory.mkdir(parents=True)
        (self.directory / "prices.json").write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.settings.load()

    def test_price_file_rules(self):
        self.directory.mkdir(parents=True)
        path = self.directory / "prices.json"
        path.write_text(json.dumps({"version": 1, "models": {"local": {"input": 0, "output": 0}}}), encoding="utf-8")
        table, warnings = load_user(self.directory)
        self.assertEqual(table["models"]["local"]["input"], 0)
        self.assertEqual(warnings, ())
        path.write_text(json.dumps({"models": {"local": {"input": 1}}}), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_user(self.directory)
        path.write_text('{"models": {"a": {"input": 1, "output": 1}}, "aliases": {"b": "missing"}}', encoding="utf-8")
        _, warnings = load_user(self.directory)
        self.assertTrue(warnings)


class Commands(SyncCase):
    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        env = {"XDG_CONFIG_HOME": str(self.state), "HOME": str(self.state / "home")}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return cli.main(["config", *args]), out.getvalue() + err.getvalue()

    def test_source_directories_and_reset(self):
        extra = self.state / "claude-work"
        extra.mkdir(parents=True)
        self.assertEqual(self.cli("source", "add-dir", "claude", str(extra))[0], 0)
        saved = json.loads((self.state / "stintd" / "config.json").read_text())
        self.assertEqual(saved["sources"]["claude"]["directories"], ["default", str(extra)])
        self.assertEqual(self.cli("source", "set-dirs", "claude", str(extra))[0], 0)
        saved = json.loads((self.state / "stintd" / "config.json").read_text())
        self.assertEqual(saved["sources"]["claude"]["directories"], [str(extra)])
        code, output = self.cli("source", "list")
        self.assertEqual(code, 0)
        self.assertIn(str(extra), output)
        link = self.state / "claude-link"
        link.symlink_to(extra)
        self.assertEqual(self.cli("source", "add-dir", "claude", str(link))[0], 0)
        code, output = self.cli("source", "list")
        self.assertEqual(code, 0)
        self.assertIn("same folder", output)
        self.assertEqual(self.cli("source", "reset", "claude")[0], 0)
        saved = json.loads((self.state / "stintd" / "config.json").read_text() or "{}")
        self.assertNotIn("claude", saved.get("sources", {}))

    def test_disable_and_last_directory(self):
        code, output = self.cli("source", "disable", "grok")
        self.assertEqual(code, 0)
        self.assertIn("Saved totals are kept", output)
        self.assertEqual(self.cli("source", "remove-dir", "claude", "default")[0], 1)

    def test_tilde_directory_can_be_removed_and_is_not_duplicated(self):
        home = self.state / "home"
        work = home / "claude-work"
        work.mkdir(parents=True)
        write_config(self.state / "stintd", {"sources": {"claude": {"directories": ["default", "~/claude-work"]}}})
        self.assertEqual(self.cli("source", "add-dir", "claude", "~/claude-work")[0], 0)
        saved = json.loads((self.state / "stintd" / "config.json").read_text())
        self.assertEqual(saved["sources"]["claude"]["directories"], ["default", "~/claude-work"])
        self.assertEqual(self.cli("source", "remove-dir", "claude", "~/claude-work")[0], 0)
        saved = json.loads((self.state / "stintd" / "config.json").read_text() or "{}")
        self.assertNotIn("~/claude-work", saved.get("sources", {}).get("claude", {}).get("directories", []))

    def test_reset_removes_a_broken_entry(self):
        write_config(self.state / "stintd", {"sources": {"claude": {"directories": []}}})
        self.assertEqual(self.cli("source", "reset", "claude")[0], 0)
        saved = json.loads((self.state / "stintd" / "config.json").read_text() or "{}")
        self.assertNotIn("claude", saved.get("sources", {}))

    def test_host_and_resources(self):
        code, output = self.cli("set", "host-name", "work-laptop")
        self.assertEqual(code, 0)
        self.assertIn("different name", output)
        self.assertEqual(self.cli("resource", "set", "team", "platform")[0], 0)
        self.assertIn("platform", self.cli("resource", "list")[1])
        self.assertEqual(self.cli("resource", "set", "service.name", "x")[0], 1)
        self.assertEqual(self.cli("resource", "unset", "team")[0], 0)
        self.assertEqual(self.cli("unset", "host-name")[0], 0)

    def test_environment_only_moves_default(self):
        other = self.state / "explicit"
        other.mkdir(parents=True)
        env = {"CLAUDE_CONFIG_DIR": str(self.config), "HOME": str(self.state / "home"),
               "XDG_CONFIG_HOME": str(self.state)}
        with mock.patch.dict(os.environ, env):
            write_config(self.state / "stintd", {"sources": {"claude": {"directories": [str(other)]}}})
            opened = [source for source in open_sources(Settings(self.state / "stintd").load()) if source.id == "claude"]
            self.assertEqual([str(source.directory) for source in opened], [str(other)])
            write_config(self.state / "stintd", {"sources": {"claude": {"directories": ["default", str(other)]}}})
            opened = [source for source in open_sources(Settings(self.state / "stintd").load()) if source.id == "claude"]
            self.assertEqual(opened[0].directory, self.config)


class Collection(SyncCase):
    def copy_profile(self, name):
        target = self.state / name
        shutil.copytree(self.config, target)
        return target

    def only_claude(self, directories):
        write_config(self.state / "stintd", {
            "sources": {"claude": {"directories": [str(path) for path in directories]},
                        **{name: {"enabled": False} for name in
                           ("claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}},
        })
        return {"XDG_CONFIG_HOME": str(self.state), "HOME": str(self.state / "home"),
                "CLAUDE_CONFIG_DIR": str(self.config)}

    def write_session(self, root, name, call_id):
        path = root / "projects" / "demo" / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f'{{"type":"user","timestamp":"2026-01-02T12:00:00Z","promptId":"{name}","turnOrigin":"human",'
            f'"message":{{"content":"hi"}}}}\n'
            f'{{"type":"assistant","timestamp":"2026-01-02T12:00:01Z","message":{{"id":"{call_id}","model":"claude-opus-5-6",'
            f'"stop_reason":"end_turn","content":[],"usage":{{"input_tokens":1,"output_tokens":1}}}}}}\n'
        )
        return path

    def test_two_profiles_and_a_symlink(self):
        other = self.copy_profile("other")
        self.write_session(other, "other", "other-call")
        link = self.state / "link"
        link.symlink_to(self.config)
        env = self.only_claude([self.config, other, link])
        with mock.patch.dict(os.environ, env):
            sources = open_sources(Settings(self.state / "stintd").load())
        claude = [source for source in sources if source.id == "claude"]
        self.assertEqual([str(source.directory) for source in claude], [str(self.config), str(other)])
        self.assertEqual([source.duplicate for source in claude], [False, False])
        store = Store(self.state / "state.db", "host", BEFORE)
        self.addCleanup(store.close)
        Collector(store, sources).collect(AFTER)
        seen = {row[0] for row in store.db.execute("SELECT id FROM seen")}
        self.assertIn("other-call", seen)
        both = store.db.execute("SELECT count(*) FROM seen").fetchone()[0]
        once = Store(self.state / "once.db", "host", BEFORE)
        self.addCleanup(once.close)
        Collector(once, [Claude(self.config), Claude(other)]).collect(AFTER)
        self.assertEqual(both, once.db.execute("SELECT count(*) FROM seen").fetchone()[0])
        self.assertGreater(both, 1)

    def test_copied_session_counts_once_in_usage(self):
        other = self.copy_profile("copy")
        env = {"XDG_CONFIG_HOME": str(self.state / "cfg"), "HOME": str(self.state / "home"),
               "CLAUDE_CONFIG_DIR": str(self.config)}
        write_config(self.state / "cfg" / "stintd", {
            "sources": {"claude": {"directories": [str(self.config), str(other)]},
                        **{name: {"enabled": False} for name in
                           ("claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}}
        })
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["usage", "--json"]), 0)
        once = json.loads(out.getvalue())
        write_config(self.state / "cfg" / "stintd", {
            "sources": {"claude": {"directories": [str(self.config)]},
                        **{name: {"enabled": False} for name in
                           ("claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}}
        })
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["usage", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue()), once)

    def test_old_profile_added_later_is_traces_only(self):
        self.install()
        store = Store(self.state / "state.db", "host", BEFORE)
        self.addCleanup(store.close)
        Collector(store, [Claude(self.config)]).collect(AFTER)
        before = {c.name: c.value for c in store.counters()}
        later = self.state / "later"
        path = later / "projects" / "demo" / "session-later.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(
            '{"type":"user","timestamp":"2026-01-02T12:00:00Z","promptId":"later","turnOrigin":"human",'
            '"message":{"content":"hi"}}\n'
            '{"type":"assistant","timestamp":"2026-01-02T12:00:01Z","message":{"id":"later-call","model":"claude-opus-5-6",'
            '"stop_reason":"end_turn","content":[],"usage":{"input_tokens":9,"output_tokens":9}}}\n'
        )
        store.ensure_roots([Claude(self.config), Claude(later)], AFTER)
        Collector(store, [Claude(self.config), Claude(later)]).collect(AFTER + HOUR)
        after = {c.name: c.value for c in store.counters()}
        self.assertEqual(before, after)
        self.assertGreater(store.waiting_spans(), 0)

    def test_upgrade_from_version_2(self):
        self.install()
        store = Store(self.state / "state.db", "host", BEFORE)
        Collector(store, [Claude(self.config)]).collect(AFTER)
        store.close()
        db = sqlite3.connect(self.state / "state.db")
        db.execute("DROP TABLE roots")
        db.execute("DELETE FROM meta WHERE key = 'identity'")
        db.execute("PRAGMA user_version = 2")
        db.commit()
        db.close()
        store = Store(self.state / "state.db", "host", AFTER, [Claude(self.config)])
        self.addCleanup(store.close)
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        roots = list(store.db.execute("SELECT source, path, since_ns FROM roots"))
        self.assertTrue(roots)
        since = store.db.execute(
            "SELECT since_ns FROM roots WHERE path = ?", (str(self.config / "projects"),)
        ).fetchone()[0]
        self.assertEqual(since, BEFORE)
        self.assertFalse(store.db.execute("SELECT count(*) FROM files").fetchone()[0])
        later = self.state / "new-root"
        later.mkdir()
        store.ensure_roots([Claude(self.config), Claude(later)], AFTER + HOUR)
        added = store.db.execute("SELECT since_ns FROM roots WHERE path = ?", (str(later / "projects"),)).fetchone()[0]
        self.assertEqual(added, AFTER + HOUR)
        Collector(store, [Claude(self.config)]).collect(AFTER)
        self.assertTrue(store.db.execute("SELECT count(*) FROM files").fetchone()[0])

    def test_upgrade_does_not_adopt_a_custom_root_added_at_the_same_time(self):
        self.install()
        store = Store(self.state / "state.db", "host", BEFORE)
        Collector(store, [Claude(self.config)]).collect(AFTER)
        store.close()
        db = sqlite3.connect(self.state / "state.db")
        db.execute("DROP TABLE roots")
        db.execute("DELETE FROM meta WHERE key IN ('identity', 'roots_ready')")
        db.execute("PRAGMA user_version = 2")
        db.commit()
        db.close()
        custom = self.state / "custom-claude"
        custom.mkdir()
        store = Store(self.state / "state.db", "host", AFTER, [Claude(self.config), Claude(custom)])
        self.addCleanup(store.close)
        existing = store.db.execute(
            "SELECT since_ns FROM roots WHERE path = ?", (str(self.config / "projects"),)
        ).fetchone()[0]
        self.assertEqual(existing, BEFORE)
        self.assertIsNone(store.db.execute(
            "SELECT since_ns FROM roots WHERE path = ?", (str(custom / "projects"),)
        ).fetchone())
        store.ensure_roots([Claude(self.config), Claude(custom)], AFTER)
        added = store.db.execute(
            "SELECT since_ns FROM roots WHERE path = ?", (str(custom / "projects"),)
        ).fetchone()[0]
        self.assertEqual(added, AFTER)

    def test_upgrade_with_no_files_does_not_adopt_a_new_root(self):
        store = Store(self.state / "empty.db", "host", BEFORE)
        store.close()
        db = sqlite3.connect(self.state / "empty.db")
        db.execute("DROP TABLE roots")
        db.execute("DELETE FROM meta WHERE key IN ('identity', 'roots_ready')")
        db.execute("PRAGMA user_version = 2")
        db.commit()
        db.close()
        store = Store(self.state / "empty.db", "host", AFTER, [Claude(self.config)])
        self.addCleanup(store.close)
        self.assertTrue(list(store.db.execute("SELECT * FROM roots")))
        later = self.state / "brand-new"
        later.mkdir()
        store.ensure_roots([Claude(self.config), Claude(later)], AFTER + HOUR)
        added = store.db.execute("SELECT since_ns FROM roots WHERE path = ?", (str(later / "projects"),)).fetchone()[0]
        self.assertEqual(added, AFTER + HOUR)

    def test_fresh_disabled_then_enabled_starts_now(self):
        store = Store(self.state / "fresh.db", "host", BEFORE)
        self.addCleanup(store.close)
        store.ensure_roots([], BEFORE)
        store.ensure_roots([Claude(self.config)], AFTER)
        since = store.db.execute(
            "SELECT since_ns FROM roots WHERE path = ?", (str(self.config / "projects"),)
        ).fetchone()[0]
        self.assertEqual(since, AFTER)

    def test_new_parent_of_an_old_nested_root_starts_now(self):
        nested = self.config / "projects" / "nested"
        self.write_session(nested, "nested", "nested-call")
        store = Store(self.state / "nested.db", "host", BEFORE)
        self.addCleanup(store.close)
        Collector(store, [Claude(nested)]).collect(AFTER)
        store.ensure_roots([Claude(nested), Claude(self.config)], AFTER + HOUR)
        parent = store.db.execute(
            "SELECT since_ns FROM roots WHERE path = ?", (str(self.config / "projects"),)
        ).fetchone()[0]
        self.assertEqual(parent, AFTER + HOUR)
        nested_since = store.db.execute(
            "SELECT since_ns FROM roots WHERE path = ?", (str(nested / "projects"),)
        ).fetchone()[0]
        self.assertEqual(nested_since, BEFORE)

    def test_copied_grok_session_counts_once(self):
        from test_agents import GrokHome

        first = GrokHome(self.state / "grok-a")
        first.save("s1", [("t1", 0, [])], usage=[("t1", 1, 1, 10, 0, 4)])
        second = self.state / "grok-b"
        shutil.copytree(self.state / "grok-a", second)
        write_config(self.state / "stintd", {
            "sources": {"grok": {"directories": [str(self.state / "grok-a"), str(second)]},
                        **{name: {"enabled": False} for name in
                           ("claude", "claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}},
        })
        env = {"XDG_CONFIG_HOME": str(self.state), "HOME": str(self.state / "home"),
               "GROK_HOME": str(self.state / "grok-a")}
        with mock.patch.dict(os.environ, env):
            sources = open_sources(Settings(self.state / "stintd").load())
        store = Store(self.state / "grok.db", "host", BEFORE)
        self.addCleanup(store.close)
        from test_agents import BASE
        later = BASE + 48 * HOUR
        Collector(store, sources).collect(later)
        seen = store.db.execute("SELECT count(*) FROM seen WHERE agent = 'grok'").fetchone()[0]
        once = Store(self.state / "grok-once.db", "host", BEFORE)
        self.addCleanup(once.close)
        Collector(once, [Grok(self.state / "grok-a")]).collect(later)
        self.assertEqual(seen, once.db.execute("SELECT count(*) FROM seen WHERE agent = 'grok'").fetchone()[0])
        self.assertGreater(seen, 0)
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["usage", "--json"]), 0)
        both = json.loads(out.getvalue())
        write_config(self.state / "stintd", {
            "sources": {"grok": {"directories": [str(self.state / "grok-a")]},
                        **{name: {"enabled": False} for name in
                           ("claude", "claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}},
        })
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["usage", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue()), both)

    def test_cowork_keeps_client_in_an_unusual_folder(self):
        root = self.state / "odd-cowork"
        claude = root / "account" / "org" / "local_1" / ".claude"
        shutil.copytree(self.config / "projects", claude / "projects")
        source = Cowork(root)
        calls = [c for p in source.find() for c in source.read(p).model_calls]
        self.assertEqual({c.client for c in calls}, {"cowork"})
        found, path = source_for(source.find()[0], [source])
        self.assertEqual(found.id, "claude-cowork")

    def test_finished_copy_wins_in_the_same_pass(self):
        store = Store(self.state / "state.db", "host", BEFORE)
        self.addCleanup(store.close)
        stale = ModelCall(agent="claude", session_id="s", turn_id="t", id="m", model="m", start_ns=BEFORE,
                          end_ns=BEFORE + 1, complete=False, error=False, stop_reason=None,
                          tokens=Tokens(input=1, output=1), cost_nano_usd=1)
        finished = ModelCall(agent="claude", session_id="s", turn_id="t", id="m", model="m", start_ns=BEFORE,
                             end_ns=BEFORE + 2, complete=True, error=False, stop_reason="end_turn",
                             tokens=Tokens(input=4, output=4), cost_nano_usd=2)
        store.record([("a", (1, 1), [stale]), ("b", (1, 1), [finished])], AFTER)
        output = next(c.value for c in store.counters() if c.labels.get("type") == "output")
        self.assertEqual(output, 4)

    def write_copy(self, root, name, call_id, finished, tokens):
        path = root / "projects" / "demo" / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        stop = ',"stop_reason":"end_turn"' if finished else ""
        path.write_text(
            f'{{"type":"user","timestamp":"2026-01-02T12:00:00Z","promptId":"{name}","turnOrigin":"human",'
            f'"message":{{"content":"hi"}}}}\n'
            f'{{"type":"assistant","timestamp":"2026-01-02T12:00:01Z","message":{{"id":"{call_id}","model":"claude-opus-5-6"'
            f'{stop},"content":[],"usage":{{"input_tokens":{tokens},"output_tokens":{tokens}}}}}}}\n'
        )
        return path

    def test_stale_copy_loses_to_finished_copy(self):
        stale, finished = self.state / "stale", self.state / "finished"
        self.write_copy(stale, "shared", "shared-call", False, 1)
        self.write_copy(finished, "shared", "shared-call", True, 4)
        for order in ([stale, finished], [finished, stale]):
            with self.subTest(order=[path.name for path in order]):
                store = Store(self.state / f"{order[0].name}.db", "host", BEFORE)
                self.addCleanup(store.close)
                with mock.patch("stintd.sync.GROUP_EVENTS", 1):
                    Collector(store, [Claude(path) for path in order]).collect(AFTER)
                output = next(c.value for c in store.counters() if c.labels.get("type") == "output")
                self.assertEqual(output, 4)
                env = self.only_claude(order)
                env["XDG_CONFIG_HOME"] = str(self.state / f"cfg-{order[0].name}")
                write_config(self.state / f"cfg-{order[0].name}" / "stintd", {
                    "sources": {"claude": {"directories": [str(path) for path in order]},
                                **{name: {"enabled": False} for name in
                                   ("claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}},
                })
                out = io.StringIO()
                with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
                    self.assertEqual(cli.main(["usage", "--json"]), 0)
                usage = json.loads(out.getvalue())
                self.assertEqual(usage["agents"]["claude"]["claude-opus-5-6"]["tokens"]["output"], 4)

    def token_total(self, store):
        return sum(c.value for c in store.counters() if c.name == "stintd.tokens")

    def test_copy_in_a_new_directory_still_counts(self):
        for index, names in enumerate((("old", "new"), ("new", "old"))):
            with self.subTest(order=names):
                old, new = self.state / f"old-{index}", self.state / f"new-{index}"
                shutil.copytree(self.config, old)
                fresh = Store(self.state / f"count-{index}.db", "host", BEFORE)
                self.addCleanup(fresh.close)
                Collector(fresh, [Claude(old)]).collect(AFTER)
                before = self.token_total(fresh)
                self.write_copy(old, "copied", f"copied-call-{index}", True, 3)
                self.write_copy(new, "copied", f"copied-call-{index}", True, 3)
                fresh.ensure_roots([Claude(old), Claude(new)], AFTER)
                order = [old, new] if names[0] == "old" else [new, old]
                Collector(fresh, [Claude(path) for path in order]).collect(AFTER + HOUR)
                self.assertEqual(self.token_total(fresh) - before, 6)

    def test_symlink_loop_does_not_crash_realpath(self):
        self.state.mkdir(parents=True, exist_ok=True)
        left, right = self.state / "loop-a", self.state / "loop-b"
        left.symlink_to(right.name)
        right.symlink_to(left.name)
        self.assertIsInstance(_realpath(left), Path)


class Identity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "state.db", "old-host", BEFORE)
        self.addCleanup(self.store.close)

    def test_queue_and_counters_follow_the_host(self):
        event = Turn(agent="claude", session_id="s", id="t", origin="human", start_ns=AFTER, end_ns=AFTER,
                     outcome="completed")
        self.store.record([("f", (1, 1), [event])], AFTER + HOUR)
        self.store.db.execute(
            "INSERT INTO counters (name, labels, start_ns, value, sent) VALUES ('stintd.turns', '{}', ?, 107, 100)",
            (BEFORE,),
        )
        self.store.db.execute("INSERT OR REPLACE INTO meta VALUES ('metrics_sent_ns', ?)", (AFTER,))
        self.store.rewrite_waiting(None, None, "new-host", {"team": "platform"}, AFTER)
        body = json.loads(self.store.next_trace(AFTER)[1])
        keys = {item["key"]: item["value"]["stringValue"] for item in body["resourceSpans"][0]["resource"]["attributes"]}
        self.assertEqual((keys["host.name"], keys["service.instance.id"], keys["team"]),
                         ("new-host", "new-host", "platform"))
        self.assertEqual(keys["service.name"], "claude")
        counter = next(c for c in self.store.counters() if c.labels == {})
        self.assertEqual((counter.value, counter.sent), (7, 0))

    def test_known_zero_cost_series_is_kept(self):
        self.store.db.execute(
            "INSERT INTO counters (name, labels, start_ns, value, sent) VALUES ('stintd.cost.usd', '{}', ?, 0, 0)",
            (BEFORE,),
        )
        self.store.rewrite_waiting(None, None, "new-host", {}, AFTER)
        self.assertEqual([(c.name, c.value) for c in self.store.counters()], [("stintd.cost.usd", 0)])

    def test_attributes_alone_leave_counters(self):
        self.store.db.execute(
            "INSERT INTO counters (name, labels, start_ns, value, sent) VALUES ('stintd.turns', '{}', ?, 5, 5)",
            (BEFORE,),
        )
        self.store.rewrite_waiting(None, None, "old-host", {"team": "a"}, AFTER)
        self.assertEqual(self.store.counters()[0].value, 5)

    def test_largest_attributes_stay_under_a_megabyte(self):
        attributes = {f"k{i}": "v" * 255 for i in range(16)}
        event = Turn(agent="claude", session_id="s", id="t", origin="human", start_ns=AFTER, end_ns=AFTER,
                     outcome="completed")
        body, _ = next(otlp.traces([event], "host", attributes=attributes))
        self.assertLess(len(body), 1_000_000)


class Reload(SyncCase):
    def setUp(self):
        super().setUp()
        self.install()
        self.settings = Settings(self.state / "settings")
        self.settings.set_url("traces", f"{self.backend.url}/v1/traces")
        self.settings.set_url("metrics", f"{self.backend.url}/v1/metrics")
        self.logged = []
        self.store = Store(self.state / "state.db", "host", AFTER)
        self.addCleanup(self.store.close)
        self.watcher = platforms.watcher()
        self.addCleanup(self.watcher.close)
        self.service = service.Service(
            [Claude(self.config)], self.settings, self.store, self.watcher, lambda: self.now, self.logged.append
        )

    def test_broken_reload_keeps_the_last_good(self):
        (self.settings.directory / "config.json").write_text("{")
        self.service.load_settings()
        self.assertEqual(self.service.backends["traces"].url, f"{self.backend.url}/v1/traces")
        self.assertTrue(any("not valid JSON" in message for message in self.logged))

    def test_price_only_change_does_not_reset_sending(self):
        self.service.collect(self.now)
        self.store.db.execute("UPDATE outbox SET attempts = 3, next_try_ns = ?", (self.now + HOUR,))
        (self.settings.directory / "prices.json").write_text(
            json.dumps({"models": {"local": {"input": 0, "output": 0}}}), encoding="utf-8"
        )
        self.service.load_settings()
        self.assertEqual(self.store.db.execute("SELECT attempts FROM outbox").fetchone()[0], 3)

    def test_unowned_due_file_does_not_spin(self):
        self.store.db.execute("INSERT INTO files VALUES ('/no/such/file', 1, 1, 1)")
        self.service.look_at = self.now + HOUR
        self.service.metrics_at = self.now + HOUR
        self.assertGreater(self.service.next_ns(), self.now)

    def test_startup_refuses_broken_settings(self):
        (self.settings.directory / "config.json").write_text("{")
        with self.assertRaises(ValueError):
            service.Service([Claude(self.config)], self.settings, self.store, self.watcher, lambda: self.now, [].append)

    def test_adding_a_directory_is_read_without_a_restart(self):
        extra = self.state / "extra"
        path = extra / "projects" / "demo" / "session-extra.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(
            '{"type":"user","timestamp":"2026-01-02T12:00:00Z","promptId":"extra","turnOrigin":"human",'
            '"message":{"content":"hi"}}\n'
            '{"type":"assistant","timestamp":"2026-01-02T12:00:01Z","message":{"id":"extra-call","model":"claude-opus-5-6",'
            '"stop_reason":"end_turn","content":[],"usage":{"input_tokens":1,"output_tokens":1}}}\n'
        )
        self.service.work()
        follower = next(iter(self.service.collector.followers.values()))[0]
        self.service.pinned = False
        write_config(self.settings.directory, {
            "traces_url": f"{self.backend.url}/v1/traces",
            "metrics_url": f"{self.backend.url}/v1/metrics",
            "sources": {"claude": {"directories": [str(self.config), str(extra)]},
                        **{name: {"enabled": False} for name in
                           ("claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}},
        })
        self.service.load_settings()
        self.assertIs(next(iter(self.service.collector.followers.values()))[0], follower)
        self.assertTrue(any(source.directory == extra for source in self.service.sources))
        self.now += HOUR
        self.service.work()
        self.assertIn("extra-call", [attributes(s).get("gen_ai.response.id") for s in self.backend.spans()])

    def only_claude(self, enabled=True):
        write_config(self.settings.directory, {
            "traces_url": f"{self.backend.url}/v1/traces",
            "metrics_url": f"{self.backend.url}/v1/metrics",
            "sources": {"claude": {"enabled": enabled, "directories": [str(self.config)]},
                        **{name: {"enabled": False} for name in
                           ("claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}},
        })

    def test_disable_then_enable_records_once(self):
        self.service.pinned = False
        self.only_claude(True)
        self.service.load_settings()
        self.service.work()
        seen = self.store.db.execute("SELECT count(*) FROM seen").fetchone()[0]
        waiting = self.store.waiting_spans()
        counters = [(c.name, c.value) for c in self.store.counters()]
        self.assertGreater(seen, 0)
        self.only_claude(False)
        self.service.load_settings()
        self.assertEqual(self.service.sources, [])
        path = self.config / "projects" / "demo" / "session-extra.jsonl"
        path.write_text(
            '{"type":"user","timestamp":"2026-01-02T12:00:00Z","promptId":"extra","turnOrigin":"human",'
            '"message":{"content":"hi"}}\n'
            '{"type":"assistant","timestamp":"2026-01-02T12:00:01Z","message":{"id":"extra-call","model":"claude-opus-5-6",'
            '"stop_reason":"end_turn","content":[],"usage":{"input_tokens":1,"output_tokens":1}}}\n'
        )
        self.now += HOUR
        self.service.work()
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM seen").fetchone()[0], seen)
        self.assertEqual(self.store.waiting_spans(), waiting)
        self.assertEqual([(c.name, c.value) for c in self.store.counters()], counters)
        self.assertNotIn("extra-call", {row[0] for row in self.store.db.execute("SELECT id FROM seen")})
        self.only_claude(True)
        self.service.load_settings()
        self.now += HOUR
        self.service.work()
        self.service.work()
        ids = [row[0] for row in self.store.db.execute("SELECT id FROM seen")]
        self.assertEqual(ids.count("extra-call"), 1)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM seen").fetchone()[0], seen + 2)

    def test_broken_credentials_on_startup_and_reload(self):
        (self.settings.directory / "credentials.json").write_text("{")
        with self.assertRaises(ValueError):
            service.Service(None, self.settings, self.store, self.watcher, lambda: self.now, [].append)
        (self.settings.directory / "credentials.json").write_text("{}")
        self.service.load_settings()
        (self.settings.directory / "credentials.json").write_text("{")
        self.service.load_settings()
        self.assertEqual(self.service.backends["traces"].url, f"{self.backend.url}/v1/traces")
        self.assertTrue(any("not valid JSON" in message for message in self.logged))

    def test_host_change_while_stopped(self):
        event = Turn(agent="claude", session_id="s", id="t", origin="human", start_ns=AFTER, end_ns=AFTER,
                     outcome="completed")
        self.store.record([("f", (1, 1), [event])], AFTER + HOUR)
        self.store.db.execute(
            "INSERT INTO counters (name, labels, start_ns, value, sent) VALUES ('stintd.turns', '{}', ?, 107, 100)",
            (AFTER,),
        )
        self.store.db.execute("INSERT OR REPLACE INTO meta VALUES ('metrics_sent_ns', ?)", (AFTER,))
        self.store.rewrite_waiting(None, None, "old-host", {}, AFTER)
        write_config(self.settings.directory, {
            "host_name": "new-host",
            "traces_url": f"{self.backend.url}/v1/traces",
            "metrics_url": f"{self.backend.url}/v1/metrics",
        })
        store = Store(self.state / "state.db", "old-host", AFTER)
        self.addCleanup(store.close)
        watcher = platforms.watcher()
        self.addCleanup(watcher.close)
        started = service.Service([Claude(self.config)], self.settings, store, watcher, lambda: self.now, [].append)
        self.assertEqual(started.config.host, "new-host")
        body = json.loads(store.next_trace(AFTER)[1])
        keys = {item["key"]: item["value"]["stringValue"] for item in body["resourceSpans"][0]["resource"]["attributes"]}
        self.assertEqual(keys["host.name"], "new-host")
        counter = next(c for c in store.counters() if c.labels == {})
        self.assertEqual((counter.value, counter.sent), (7, 0))

    def test_removing_a_parent_keeps_the_nested_watch(self):
        nested = self.config / "projects" / "nested"
        (nested / "projects").mkdir(parents=True)
        self.service.pinned = False
        write_config(self.settings.directory, {
            "traces_url": f"{self.backend.url}/v1/traces",
            "metrics_url": f"{self.backend.url}/v1/metrics",
            "sources": {"claude": {"directories": [str(self.config), str(nested)]},
                        **{name: {"enabled": False} for name in
                           ("claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}},
        })
        self.service.load_settings()
        self.service.work()
        write_config(self.settings.directory, {
            "traces_url": f"{self.backend.url}/v1/traces",
            "metrics_url": f"{self.backend.url}/v1/metrics",
            "sources": {"claude": {"directories": [str(nested)]},
                        **{name: {"enabled": False} for name in
                           ("claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}},
        })
        self.service.load_settings()
        watched = {folder for folder, _ in self.watcher.folders.values()}
        self.assertIn(self.settings.directory, watched)
        self.assertTrue(any(folder == nested / "projects" or folder.is_relative_to(nested / "projects")
                            for folder in watched))
        self.assertEqual(self.service.look_at, 0)

    def test_unpinned_startup_collects(self):
        self.only_claude(True)
        watcher = platforms.watcher()
        self.addCleanup(watcher.close)
        env = {"XDG_CONFIG_HOME": str(self.settings.directory.parent), "HOME": str(self.state / "home"),
               "CLAUDE_CONFIG_DIR": str(self.config)}
        with mock.patch.dict(os.environ, env):
            started = service.Service(
                None, self.settings, self.store, watcher, lambda: self.now, self.logged.append
            )
        self.assertFalse(started.pinned)
        self.assertTrue(any(source.id == "claude" for source in started.sources))
        started.work()
        self.assertGreater(self.store.db.execute("SELECT count(*) FROM seen").fetchone()[0], 0)

    def test_reordering_a_symlink_looks_again(self):
        other = self.state / "claude-alias"
        other.mkdir(parents=True)
        (other / "projects").symlink_to(self.config / "projects")
        self.service.pinned = False
        write_config(self.settings.directory, {
            "traces_url": f"{self.backend.url}/v1/traces",
            "metrics_url": f"{self.backend.url}/v1/metrics",
            "sources": {"claude": {"directories": [str(self.config), str(other)]},
                        **{name: {"enabled": False} for name in
                           ("claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}},
        })
        env = {"XDG_CONFIG_HOME": str(self.settings.directory.parent), "HOME": str(self.state / "home")}
        with mock.patch.dict(os.environ, env):
            self.service.load_settings()
            self.service.work()
            self.assertGreater(self.service.look_at, 0)
            write_config(self.settings.directory, {
                "traces_url": f"{self.backend.url}/v1/traces",
                "metrics_url": f"{self.backend.url}/v1/metrics",
                "sources": {"claude": {"directories": [str(other), str(self.config)]},
                            **{name: {"enabled": False} for name in
                               ("claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}},
            })
            self.service.load_settings()
        self.assertEqual(self.service.look_at, 0)
        self.assertEqual([source.duplicate for source in self.service.sources if source.id == "claude"], [False, True])


class LiveAndDoctor(SyncCase):
    def test_disabled_source_is_absent_from_live(self):
        write_config(self.state / "stintd", {"sources": {"claude": {"enabled": False}}})
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.state), "HOME": str(self.state / "home"),
                                          "CLAUDE_CONFIG_DIR": str(self.config), "T3CODE_HOME": str(self.state / "t3"),
                                          "XDG_STATE_HOME": str(self.state / "home")}):
            sources = open_sources(Settings(self.state / "stintd").load())
            self.assertFalse(any(source.id == "claude" for source in sources))
            self.assertEqual(live.read_all(sources=sources)[0], [])

    def test_doctor_rows(self):
        settings = Settings(self.state / "settings")
        write_config(settings.directory, {
            "sources": {"claude": {"directories": [str(self.state / "missing-claude")]}, "grok": {"enabled": False},
                        "plugin": {}},
            "future": True,
        })
        checks = doctor.examine(None, settings, self.state, False, self.now)
        by_name = {(c.name, c.message): c.status for c in checks}
        self.assertEqual(by_name[("claude", "not found")], "warn")
        self.assertEqual(by_name[("grok", "disabled in settings")], "off")
        self.assertTrue(any(c.status == "warn" and "unknown" in c.message for c in checks))
        write_config(settings.directory, {"host_name": ""})
        checks = doctor.examine(None, settings, self.state, False, self.now)
        self.assertEqual(next(c.status for c in checks if c.name == "settings"), "fail")
        self.assertTrue(any(c.name == "service" for c in checks))

    def test_symlink_dedup_in_live_view_and_doctor(self):
        from stintd.processes import process_start

        other = self.state / "other-claude"
        (other / "sessions").mkdir(parents=True)
        (other / "projects").symlink_to(self.config / "projects")
        pid = os.getpid()
        started = process_start(pid)
        for root, session_id in ((self.config, "live-one"), (other, "live-two")):
            folder = root / "sessions"
            folder.mkdir(exist_ok=True)
            (folder / f"{pid}.json").write_text(json.dumps({
                "sessionId": session_id, "status": "busy", "procStart": started, "cwd": "/work/app",
            }))
        write_config(self.state / "stintd", {
            "sources": {"claude": {"directories": [str(self.config), str(other)]},
                        **{name: {"enabled": False} for name in
                           ("claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}},
        })
        env = {"XDG_CONFIG_HOME": str(self.state), "HOME": str(self.state / "home")}
        with mock.patch.dict(os.environ, env):
            sources = open_sources(Settings(self.state / "stintd").load())
            self.assertEqual([source.duplicate for source in sources if source.id == "claude"], [False, True])
            sessions, problems = live.read_all(sources=sources)
        self.assertEqual(problems, [])
        self.assertEqual(sorted(s.session_id for s in sessions), ["live-one", "live-two"])
        settings = Settings(self.state / "stintd")
        checks = doctor.examine(None, settings, self.state, False, self.now)
        text = doctor.to_text(checks)
        self.assertIn(str(self.config), text)
        self.assertIn(str(other), text)
        self.assertTrue(any(c.directory == str(other) and "same folder" in c.message for c in checks))
        listed = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(listed):
            self.assertEqual(cli.main(["config", "source", "list"]), 0)
        self.assertIn("same folder", listed.getvalue())

    def test_doctor_survives_conflicting_directories(self):
        settings = Settings(self.state / "settings")
        write_config(settings.directory, {
            "sources": {
                "claude": {"directories": [str(self.config)]},
                "claude-cowork": {"directories": [str(self.config / "projects")]},
            },
        })
        checks = doctor.examine(None, settings, self.state, False, self.now)
        self.assertEqual(next(c.status for c in checks if c.name == "sources"), "fail")
        self.assertTrue(any(c.name == "service" for c in checks))
        self.assertTrue(any(c.name == "saved" for c in checks))
        write_config(settings.directory, {
            "sources": {
                "claude": {"directories": [str(self.config)]},
                "claude-cowork": {"enabled": False, "directories": [str(self.config / "projects")]},
            },
        })
        checks = doctor.examine(None, settings, self.state, False, self.now)
        self.assertFalse(any(c.name == "sources" and c.status == "fail" for c in checks))
        self.assertTrue(any(c.name == "claude cowork" and c.status == "off" for c in checks))

    def test_disabled_source_does_not_hide_an_enabled_conflict(self):
        disabled = self.state / "disabled-claude"
        shared = disabled / "projects"
        shared.mkdir(parents=True)
        write_config(self.state / "stintd", {
            "sources": {
                "claude": {"enabled": False, "directories": [str(disabled)]},
                "claude-cowork": {"directories": [str(shared)]},
                "opencode": {"directories": [str(shared)]},
            },
        })
        env = {"XDG_CONFIG_HOME": str(self.state), "HOME": str(self.state / "home")}
        with mock.patch.dict(os.environ, env):
            config = Settings(self.state / "stintd").load()
            with self.assertRaises(ValueError):
                open_sources(config)
            with self.assertRaises(ValueError):
                open_sources(config, include_disabled=True)

    def test_broken_config_stops_commands(self):
        settings = self.state / "stintd"
        settings.mkdir(parents=True)
        (settings / "config.json").write_text("{")
        env = {"XDG_CONFIG_HOME": str(self.state), "HOME": str(self.state / "home")}
        for command in (["status"], ["usage"], ["sync"], ["run"]):
            with self.subTest(command=command), mock.patch.dict(os.environ, env), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(command), 1)

    def lock(self, path):
        path.chmod(0)
        self.addCleanup(lambda: path.chmod(0o700))
        try:
            next(path.iterdir(), None)
        except PermissionError:
            return
        self.skipTest("permissions are not enforced")

    def test_unreadable_directory_is_isolated(self):
        blocked = self.state / "blocked-parent" / "claude-blocked"
        blocked.mkdir(parents=True)
        self.lock(blocked.parent)
        other = self.state / "readable-claude"
        shutil.copytree(self.config, other)
        write_config(self.state / "stintd", {
            "sources": {"claude": {"directories": [str(blocked), str(other)]},
                        **{name: {"enabled": False} for name in
                           ("claude-cowork", "antigravity", "antigravity-app", "antigravity-acp", "grok", "grok-app", "grok-sdk", "opencode", "codex", "copilot-cli", "gemini-cli")}},
        })
        env = {"XDG_CONFIG_HOME": str(self.state), "HOME": str(self.state / "home")}
        settings = Settings(self.state / "stintd")
        store = Store(self.state / "unread.db", "host", BEFORE)
        self.addCleanup(store.close)
        watcher = platforms.watcher()
        self.addCleanup(watcher.close)
        logged = []
        with mock.patch.dict(os.environ, env):
            started = service.Service(None, settings, store, watcher, lambda: self.now, logged.append)
            started.work()
            self.assertGreater(store.db.execute("SELECT count(*) FROM seen").fetchone()[0], 0)
            started.load_settings()
            checks = doctor.examine(None, settings, self.state, False, self.now)
            self.assertTrue(any(c.status == "fail" and "cannot read" in c.message for c in checks))
            sources = open_sources(settings.load())
            live.folders(sources)
            listed = io.StringIO()
            with contextlib.redirect_stdout(listed):
                self.assertEqual(cli.main(["config", "source", "list"]), 0)
            self.assertIn("unreadable", listed.getvalue())
        self.assertTrue(any("cannot read" in str(message) for message in logged))

    def test_doctor_environment_warnings(self):
        settings = Settings(self.state / "settings")
        unit = self.state / "settings" / "systemd" / "user" / "stintd.service"
        unit.parent.mkdir(parents=True)
        quoted = systemd.quote('CLAUDE_CONFIG_DIR=/tmp/a%b\\c"d')
        unit.write_text(f"[Service]\nEnvironment={quoted}\n", encoding="utf-8")
        write_config(settings.directory, {
            "sources": {"claude": {"directories": [str(self.config)]},
                        "grok": {"directories": ["default"]}},
        })
        env = {"XDG_CONFIG_HOME": str(self.state / "settings"), "HOME": str(self.state / "home"),
               "CLAUDE_CONFIG_DIR": '/tmp/a%b\\c"d', "GROK_HOME": "/tmp/grok"}
        with mock.patch.dict(os.environ, env, clear=False):
            checks = doctor.examine(None, settings, self.state, False, self.now)
        messages = {(c.name, c.message) for c in checks}
        self.assertIn(("CLAUDE_CONFIG_DIR", "CLAUDE_CONFIG_DIR is set, but claude uses only explicit directories"), messages)
        self.assertNotIn(("GROK_HOME", "GROK_HOME is set, but grok uses only explicit directories"), messages)
        self.assertFalse(any(c.name == "CLAUDE_CONFIG_DIR" and "disagree" in c.message for c in checks))
        write_config(settings.directory, {"sources": {"claude": {"directories": ["default"]}}})
        with mock.patch.dict(os.environ, env, clear=False):
            checks = doctor.examine(None, settings, self.state, False, self.now)
        self.assertFalse(any(c.name == "CLAUDE_CONFIG_DIR" and "disagree" in c.message for c in checks))
        # T3 Code names its usual folder to every shell in it. Another one matters.
        for folder, warned in ((self.state / "home" / ".t3", False), (self.state / "t3", True)):
            with mock.patch.dict(os.environ, env | {"T3CODE_HOME": str(folder)}):
                checks = doctor.examine(None, settings, self.state, False, self.now)
            self.assertEqual(any(c.name == "T3CODE_HOME" for c in checks), warned)

    def test_watcher_can_remove_a_folder(self):
        watcher = platforms.watcher()
        self.addCleanup(watcher.close)
        folder = self.config / "projects"
        self.assertTrue(watcher.add(folder))
        watcher.remove([folder])
        self.assertEqual(watcher.folders, {})


if __name__ == "__main__":
    unittest.main()
