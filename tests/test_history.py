"""Local history tables, migrations, and read-only CLI reports. Every record is made up."""

import contextlib
from contextlib import closing
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import date, datetime
from datetime import time as clock
from pathlib import Path
from unittest import mock

from stintd import cli, history
from stintd.claude_transcript import Claude, encode_folder, parse, resolve_project
from stintd.events import ModelCall, Tokens, Turn, clean_project
from stintd.store import SCHEMA_VERSION, TURN_SETTLES_NS, Store
from stintd.sync import Collector, only_one, sync
import test_agents
import test_apps
import test_opencode_cowork
from test_sync import AFTER, BEFORE, SyncCase

READY = AFTER + TURN_SETTLES_NS

FIXTURES = Path(__file__).parent / "fixtures" / "claude"


def run_cli(*args, env=None):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, env or {}, clear=False), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(list(args))
    return code, out.getvalue(), err.getvalue()


class Projects(unittest.TestCase):
    def test_clean_project_rejects_relative_and_replaces_surrogates(self):
        self.assertIsNone(clean_project("relative"))
        self.assertIsNone(clean_project("/" + "a" * 5000))
        cleaned = clean_project("/work/\ud800api")
        self.assertTrue(cleaned.startswith("/work/"))
        cleaned.encode("utf-8")

    def test_claude_parent_folder_and_fallbacks(self):
        self.assertEqual(encode_folder("/work/api"), "-work-api")
        self.assertEqual(resolve_project("/work/api/src", "-work-api"), "/work/api")
        self.assertEqual(resolve_project("/tmp/other", "-work-api"), "/tmp/other")
        self.assertEqual(resolve_project("/work/api", "custom-name"), "/work/api")
        self.assertEqual(resolve_project("/work/api", "x" * 201), "/work/api")
        self.assertIsNone(resolve_project(None, "-work-api"))

    def test_claude_turn_keeps_the_cwd_from_its_start(self):
        rows = [
            {"type": "user", "timestamp": "2026-01-02T03:00:00Z", "promptId": "p1", "turnOrigin": "human",
             "cwd": "/work/api", "message": {"content": "hi"}},
            {"type": "assistant", "timestamp": "2026-01-02T03:00:01Z", "cwd": "/work/api/src",
             "message": {"id": "m1", "model": "claude-opus-5-6", "stop_reason": "end_turn",
                         "content": [], "usage": {"input_tokens": 1, "output_tokens": 1}}},
        ]
        found = parse([json.dumps(row) for row in rows], "s", folder="-work-api")
        self.assertEqual(found.turns[0].project, "/work/api")
        self.assertEqual(found.model_calls[0].project, "/work/api")

    def test_cowork_project_stays_unknown(self):
        rows = [
            {"type": "user", "timestamp": "2026-01-02T03:00:00Z", "promptId": "p1", "turnOrigin": "human",
             "cwd": "/sandbox/maybe", "message": {"content": "hi"}},
            {"type": "assistant", "timestamp": "2026-01-02T03:00:01Z", "cwd": "/sandbox/maybe",
             "message": {"id": "m1", "stop_reason": "end_turn", "content": [], "usage": {}}},
        ]
        found = parse([json.dumps(row) for row in rows], "s", client="cowork", cowork=True)
        self.assertIsNone(found.turns[0].project)
        self.assertIsNone(found.model_calls[0].project)

    def test_fixture_cd_into_a_subfolder_keeps_the_project(self):
        moved = Claude(FIXTURES).read(FIXTURES / "projects" / "-work-api" / "session-moved.jsonl")
        self.assertEqual({event.project for event in (*moved.turns, *moved.model_calls)}, {"/work/api"})

    def test_claude_without_cwd_and_a_move_outside(self):
        rows = [
            {"type": "user", "timestamp": "2026-01-02T03:00:00Z", "promptId": "p1", "turnOrigin": "human",
             "message": {"content": "hi"}},
            {"type": "assistant", "timestamp": "2026-01-02T03:00:01Z",
             "message": {"id": "m1", "model": "claude-opus-5-6", "stop_reason": "end_turn",
                         "content": [], "usage": {"input_tokens": 1, "output_tokens": 1}}},
        ]
        found = parse([json.dumps(row) for row in rows], "s", folder="-work-api")
        self.assertIsNone(found.turns[0].project)
        self.assertEqual(resolve_project("/tmp/other", "-work-api"), "/tmp/other")
        left = Claude(FIXTURES).read(FIXTURES / "projects" / "demo" / "session-main" / "subagents" / "agent-left.jsonl")
        self.assertEqual({call.project for call in left.model_calls}, {"/work/demo"})


class AgentProjects(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)

    def test_antigravity_reads_the_conversation_folder(self):
        home = test_agents.AgyHome(self.temp / "agy")
        home.ask("main", 0, 0)
        home.model("main", 1, 5)
        home.exact("main", {0: (0, 1), 1: (5, 6)})
        path = home.root / "conversations" / "main.db"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE trajectory_metadata_blob (data blob)")
            db.execute("INSERT INTO trajectory_metadata_blob VALUES (?)", (test_agents.proto(f7=b"file:///work/agy"),))
        out = home.source.read(home.log("main"))
        self.assertEqual({event.project for event in (*out.turns, *out.model_calls)}, {"/work/agy"})
        path.unlink()
        missing = home.source.read(home.log("main"))
        self.assertIsNone(missing.turns[0].project)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE trajectory_metadata_blob (data blob)")
            db.execute("INSERT INTO trajectory_metadata_blob VALUES (?)", (test_agents.proto(f7=b"https://example"),))
        other = home.source.read(home.log("main"))
        self.assertIsNone(other.turns[0].project)

    def test_grok_cli_reads_the_first_workspace_path(self):
        grok = test_agents.GrokHome(self.temp / "grok")
        folder = grok.save("s1", [("t1", 1000, [])], usage=[("t1", 10, 1, 10, 0, 4)])
        self.assertIsNone(grok.source.read(folder).turns[0].project)
        (folder / "meta.json").write_text(json.dumps({"workspacePaths": ["/work/grok", "/other"]}))
        self.assertEqual(grok.source.read(folder).turns[0].project, "/work/grok")
        (folder / "meta.json").write_text("{")
        self.assertIsNone(grok.source.read(folder).turns[0].project)

    def test_opencode_directory_and_location_switches(self):
        case = test_opencode_cowork.OpenCodeCase()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.session("a")
        case.session("b")
        case.write(("ALTER TABLE session_v2 ADD COLUMN directory TEXT",))
        case.write(("UPDATE session_v2 SET directory = ? WHERE id = 'a'", ("/work/one",)))
        case.ask("a", 0)
        case.reply("a", 1, 2)
        case.idle("a", 3)
        self.assertEqual(case.read().turns[0].project, "/work/one")
        case.row("a", "location-switched", 10, location={"directory": "/work/two"},
                 previous={"location": {"directory": "/work/one"}})
        case.write(("UPDATE session_v2 SET directory = ? WHERE id = 'a'", ("/work/two",)))
        case.ask("a", 20)
        case.reply("a", 21, 22)
        case.idle("a", 23)
        projects = [turn.project for turn in case.read().turns]
        self.assertEqual(projects, ["/work/one", "/work/two"])
        case.write(("UPDATE session_v2 SET directory = ? WHERE id = 'b'", ("/work/now",)))
        case.ask("b", 1)
        case.reply("b", 2, 3)
        case.idle("b", 4)
        case.row("b", "location-switched", 10, location={"directory": "/work/now"})
        self.assertIsNone([turn for turn in case.read().turns if turn.session_id == "b"][0].project)
        case.row("a", "location-switched", 30, location={"directory": "/work/three"},
                 previous={"location": {"directory": "/work/two"}})
        case.write(("UPDATE session_v2 SET directory = ? WHERE id = 'a'", ("/work/three",)))
        case.ask("a", 40)
        case.reply("a", 41, 42)
        case.idle("a", 43)
        self.assertEqual([turn.project for turn in case.read().turns if turn.session_id == "a"],
                         ["/work/one", "/work/two", "/work/three"])


class GrokAppProject(unittest.TestCase):
    def setUp(self):
        self.case = test_apps.GrokBuild()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def test_root_session_folder(self):
        self.case.ask("a", "q", 0)
        self.case.message("a", "m", 1)
        self.case.about("a")
        out = self.case.read()
        self.assertEqual(out.turns[0].project, "/work/app")
        self.case.db.execute("DELETE FROM composerHeaders")
        self.assertIsNone(self.case.source.read(self.case.path).turns[0].project)


class Migration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state.db"

    def test_fresh_database_has_history_tables(self):
        store = Store(self.path, "host", BEFORE)
        self.addCleanup(store.close)
        names = {name for name, in store.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertTrue({"turns", "model_calls", "tool_calls", "roots", "days"} <= names)
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def _legacy(self, version, drop_history=True):
        store = Store(self.path, "host", BEFORE)
        store.record([("f", (1, 1), [
            Turn(agent="claude", session_id="s", id="t", origin="human", start_ns=AFTER, end_ns=AFTER, outcome="completed"),
            ModelCall(agent="claude", session_id="s", turn_id="t", id="m", model="m", start_ns=AFTER, end_ns=AFTER,
                      complete=True, error=False, stop_reason=None, tokens=Tokens(input=1, output=1), cost_nano_usd=2),
        ])], READY)
        store.close()
        db = sqlite3.connect(self.path)
        if drop_history:
            for name in ("turns", "model_calls", "tool_calls"):
                db.execute(f"DROP TABLE IF EXISTS {name}")
        if version < 3:
            db.execute("DROP TABLE IF EXISTS roots")
            db.execute("DELETE FROM meta WHERE key IN ('identity', 'roots_ready')")
        if version == 1:
            db.execute("DROP TABLE days")
        db.execute(f"PRAGMA user_version = {version}")
        db.commit()
        db.close()

    def test_versions_0_1_2_and_3_without_history_reach_3(self):
        empty = Path(self.path.parent) / "empty.db"
        Store(empty, "host", BEFORE).close()
        db = sqlite3.connect(empty)
        db.execute("PRAGMA user_version = 0")
        for name in ("turns", "model_calls", "tool_calls", "roots", "days", "files", "seen", "counters", "outbox", "meta"):
            db.execute(f"DROP TABLE IF EXISTS {name}")
        db.commit()
        db.close()
        store = Store(empty, "host", BEFORE)
        self.addCleanup(store.close)
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], 3)
        self.assertTrue(store._has_table("turns"))

        for version in (1, 2):
            self.path = Path(self.path.parent) / f"v{version}.db"
            self._legacy(version)
            store = Store(self.path, "host", AFTER)
            self.addCleanup(store.close)
            self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertTrue(store._has_table("turns"))
            self.assertEqual(store.db.execute("SELECT count(*) FROM files").fetchone()[0], 0)
            self.assertTrue(store.db.execute("SELECT count(*) FROM roots").fetchone()[0])

        self.path = Path(self.path.parent) / "v3.db"
        self._legacy(3)
        with closing(sqlite3.connect(self.path)) as db:
            before_roots = list(db.execute("SELECT source, path, since_ns FROM roots"))
        store = Store(self.path, "host", AFTER)
        self.addCleanup(store.close)
        self.assertTrue(store._has_table("turns"))
        self.assertEqual(store.db.execute("SELECT count(*) FROM files").fetchone()[0], 0)
        self.assertEqual(list(store.db.execute("SELECT source, path, since_ns FROM roots")), before_roots)

    def test_version_99_is_refused_and_left_alone(self):
        Store(self.path, "host", BEFORE).close()
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA user_version = 99")
        db.commit()
        db.close()
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            Store(self.path, "host", AFTER)
        db = sqlite3.connect(self.path)
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 99)
        db.close()
        self.assertEqual(self.path.read_bytes(), before)

    def test_unknown_project_is_filled_once(self):
        store = Store(self.path, "host", BEFORE)
        self.addCleanup(store.close)
        unknown = Turn(agent="claude", session_id="s", id="t", origin="human", start_ns=AFTER, end_ns=AFTER,
                       outcome="completed")
        known = Turn(agent="claude", session_id="s", id="t", origin="human", start_ns=AFTER, end_ns=AFTER,
                     outcome="completed", project="/work/api")
        other = Turn(agent="claude", session_id="s", id="t", origin="human", start_ns=AFTER, end_ns=AFTER,
                     outcome="completed", project="/work/other")
        store.record([("f", (1, 1), [unknown])], READY)
        store.record([("f", (1, 1), [known])], READY)
        store.record([("f", (1, 1), [other])], READY)
        self.assertEqual(store.db.execute("SELECT project FROM turns").fetchone()[0], "/work/api")

    def test_a_lone_surrogate_does_not_stop_a_save(self):
        store = Store(self.path, "host", BEFORE)
        self.addCleanup(store.close)
        turn = Turn(agent="claude", session_id="s", id="t", origin="human", start_ns=AFTER, end_ns=AFTER,
                    outcome="completed", project="/work/\ud800api")
        store.record([("f", (1, 1), [turn])], READY)
        saved = store.db.execute("SELECT project FROM turns").fetchone()[0]
        saved.encode("utf-8")


class Backfill(SyncCase):
    def snapshot(self, store):
        return {
            "seen": list(store.db.execute("SELECT * FROM seen ORDER BY agent, type, id")),
            "counters": list(store.db.execute("SELECT name, labels, value FROM counters ORDER BY name, labels")),
            "days": list(store.db.execute("SELECT * FROM days ORDER BY day, agent")),
            "outbox": store.waiting_spans(),
        }

    def test_backfill_does_not_count_or_send_twice(self):
        self.install()
        first = sync([Claude(self.config)], directory=self.state, clock=lambda: self.now)
        store = Store(self.state / "state.db", "host", BEFORE)
        self.addCleanup(store.close)
        before = self.snapshot(store)
        store.close()
        db = sqlite3.connect(self.state / "state.db")
        for name in ("turns", "model_calls", "tool_calls"):
            db.execute(f"DROP TABLE {name}")
        db.execute("DELETE FROM meta WHERE key = 'history_complete_ns'")
        db.execute("PRAGMA user_version = 3")
        db.commit()
        db.close()
        store = Store(self.state / "state.db", "host", BEFORE)
        self.addCleanup(store.close)
        self.assertEqual(store.db.execute("SELECT count(*) FROM files").fetchone()[0], 0)
        Collector(store, [Claude(self.config)]).collect(self.now)
        store.mark_history_complete(self.now)
        self.assertEqual(self.snapshot(store), before)
        self.assertGreater(store.db.execute("SELECT count(*) FROM turns").fetchone()[0], 0)
        self.assertEqual(first[0], first[0])

    def test_interrupted_backfill_resumes(self):
        self.install()
        store = Store(self.state / "state.db", "host", BEFORE)
        self.addCleanup(store.close)
        collector = Collector(store, [Claude(self.config)])
        with mock.patch("stintd.sync.GROUP_EVENTS", 1):
            paths = Claude(self.config).find()
            collector.collect(self.now, paths[:1])
            partial = store.db.execute("SELECT count(*) FROM turns").fetchone()[0]
            collector.collect(self.now)
        self.assertGreater(store.db.execute("SELECT count(*) FROM turns").fetchone()[0], partial)
        again = Store(self.state / "again.db", "host", BEFORE)
        self.addCleanup(again.close)
        Collector(again, [Claude(self.config)]).collect(self.now)
        self.assertEqual(
            list(store.db.execute("SELECT agent, id FROM turns ORDER BY agent, id")),
            list(again.db.execute("SELECT agent, id FROM turns ORDER BY agent, id")),
        )


class Reports(SyncCase):
    def env(self, **extra):
        xdg_state = self.state.parent / "xdg-state"
        xdg_state.mkdir(parents=True, exist_ok=True)
        self.state.mkdir(parents=True, exist_ok=True)
        link = xdg_state / "stintd"
        if not link.exists():
            link.symlink_to(self.state)
        return {
            "HOME": str(self.state / "home"),
            "XDG_STATE_HOME": str(xdg_state),
            "XDG_CONFIG_HOME": str(self.state / "cfg"),
            "CLAUDE_CONFIG_DIR": str(self.config),
            "GROK_HOME": "/nonexistent",
            "XDG_DATA_HOME": "/nonexistent",
            **extra,
        }

    def test_transcripts_mixed_and_database_agree(self):
        env = self.env()
        code, plain, err = run_cli("usage", "--json", env=env)
        self.assertEqual(code, 0)
        self.assertIn("no saved history yet", err)
        self.install()
        sync([Claude(self.config)], directory=self.state, clock=lambda: self.now)
        store = Store(self.state / "state.db", "host", BEFORE)
        store.db.execute("DELETE FROM meta WHERE key = 'history_complete_ns'")
        store.db.execute("DELETE FROM files")
        store.close()
        code, mixed, err = run_cli("usage", "--json", env=env)
        self.assertEqual(code, 0)
        self.assertIn("history is still being built", err)
        sync([Claude(self.config)], directory=self.state, clock=lambda: self.now)
        with only_one(self.state):
            code, saved, err = run_cli("usage", "--json", env=env)
        self.assertEqual(code, 0)
        self.assertNotIn("read directly", err)
        self.assertEqual(json.loads(plain), json.loads(mixed))
        self.assertEqual(json.loads(plain), json.loads(saved))

    def test_reader_works_while_a_writer_holds_the_database(self):
        self.install()
        sync([Claude(self.config)], directory=self.state, clock=lambda: self.now)
        writer = sqlite3.connect(self.state / "state.db", timeout=1, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        before = (self.state / "state.db").stat().st_mtime_ns
        code, out, _ = run_cli("usage", "--json", env=self.env())
        writer.execute("COMMIT")
        self.assertEqual(code, 0)
        self.assertIn("claude-opus-5-6", out)
        self.assertEqual((self.state / "state.db").stat().st_mtime_ns, before)

    def test_usage_json_keeps_the_old_shape(self):
        code, out, _ = run_cli("usage", "--json", env=self.env())
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(set(data), {"agents"})
        row = data["agents"]["claude"]["claude-opus-5-6"]
        self.assertEqual(set(row), {"calls", "tokens", "cost_nano_usd"})

    def test_time_ranges_and_until_includes_the_day(self):
        env = self.env()
        code, out, _ = run_cli("usage", "--by", "day", "--since", "2026-01-02", "--until", "2026-01-02", "--json", env=env)
        self.assertEqual(code, 0)
        rows = json.loads(out)["rows"]
        self.assertTrue(rows)
        self.assertEqual({row["day"] for row in rows}, {"2026-01-02"})
        code, empty, _ = run_cli("usage", "--by", "day", "--since", "2026-01-03", "--json", env=env)
        self.assertEqual(json.loads(empty)["rows"], [])
        code, _, err = run_cli("usage", "--since", "2026-01-03", "--until", "2026-01-02", env=env)
        self.assertEqual(code, 2)
        self.assertIn("later than --until", err)

    def test_local_midnight_matches_datetime_combine(self):
        day = date(2026, 3, 29)
        self.assertEqual(history.local_midnight_ns(day), int(datetime.combine(day, clock()).timestamp()) * 1_000_000_000)

    def test_dst_boundaries_in_cairo_havana_and_rome(self):
        previous = os.environ.get("TZ")
        self.addCleanup(lambda: os.environ.__setitem__("TZ", previous) if previous is not None else os.environ.pop("TZ", None))
        self.addCleanup(time.tzset)
        for zone, day in (("Africa/Cairo", date(2026, 4, 24)), ("America/Havana", date(2026, 3, 8)),
                          ("Europe/Rome", date(2026, 3, 29))):
            os.environ["TZ"] = zone
            time.tzset()
            start = history.local_midnight_ns(day)
            nxt = history.local_midnight_ns(date.fromordinal(day.toordinal() + 1))
            self.assertGreater(nxt, start)
            self.assertEqual(datetime.fromtimestamp(start / 1e9).date(), day)

    def test_unknown_values_and_zero_token_failures(self):
        store = Store(self.state / "state.db", "host", BEFORE)
        self.addCleanup(store.close)
        events = [
            Turn(agent="claude", session_id="s", id="t", origin="human", start_ns=AFTER, end_ns=AFTER,
                 outcome="completed", project="/work/api"),
            ModelCall(agent="claude", session_id="s", turn_id="t", id="ok", model="known", start_ns=AFTER, end_ns=AFTER,
                      complete=True, error=False, stop_reason="end_turn", tokens=Tokens(input=10, output=5),
                      cost_nano_usd=100, project="/work/api"),
            ModelCall(agent="claude", session_id="s", turn_id="t", id="free", model="known", start_ns=AFTER, end_ns=AFTER,
                      complete=True, error=True, stop_reason=None, tokens=Tokens(), cost_nano_usd=None,
                      project="/work/api"),
            ModelCall(agent="claude", session_id="s", turn_id="t", id="mystery", model="known", start_ns=AFTER, end_ns=AFTER,
                      complete=True, error=False, stop_reason="end_turn", tokens=None, cost_nano_usd=None,
                      project="/work/api"),
        ]
        store.record([("f", (1, 1), events)], READY)
        store.mark_history_complete(AFTER)
        store.close()
        env = self.env()
        with only_one(self.state):
            code, out, _ = run_cli("usage", "--by", "model", "--json", env=env)
        row = json.loads(out)["rows"][0]
        self.assertIsNone(row["turns"])
        self.assertEqual(row["calls_without_tokens"], 1)
        self.assertEqual(row["unpriced_calls"], 0)
        self.assertIsNone(row["cost_nano_usd"])
        self.assertEqual(row["known_cost_nano_usd"], 100)
        code, table, _ = run_cli("usage", "--by", "model", env=env)
        self.assertIn("$", table)
        code, csv_out, _ = run_cli("usage", "--by", "model", "--csv", env=env)
        self.assertIn("known_cost_usd", csv_out.splitlines()[0])

    def test_show_prefixes_and_project_filters(self):
        env = self.env()
        code, out, _ = run_cli("show", "session-moved", env=env)
        self.assertEqual(code, 0)
        self.assertIn("session-moved", out)
        code, _, err = run_cli("show", "session-", env=env)
        self.assertEqual(code, 1)
        self.assertIn("more than one session", err)
        code, _, err = run_cli("show", "missing-session", env=env)
        self.assertEqual(code, 1)
        self.assertIn("no session matches", err)
        code, folder, _ = run_cli("sessions", "--project", "api", "--json", env=env)
        self.assertEqual([row["session_id"] for row in json.loads(folder)["sessions"]], ["session-moved"])
        code, exact, _ = run_cli("sessions", "--project", "/work/api", "--json", env=env)
        self.assertEqual([row["session_id"] for row in json.loads(exact)["sessions"]], ["session-moved"])
        code, other, _ = run_cli("sessions", "--project", "/work/demo", "--json", env=env)
        self.assertNotIn("session-moved", [row["session_id"] for row in json.loads(other)["sessions"]])

    def test_control_characters_and_shared_folder_names(self):
        store = Store(self.state / "state.db", "host", BEFORE)
        self.addCleanup(store.close)
        events = [
            Turn(agent="claude", session_id="one", id="t1", origin="human", start_ns=AFTER, end_ns=AFTER,
                 outcome="completed", project="/work/\x1bhidden"),
            Turn(agent="claude", session_id="two", id="t2", origin="human", start_ns=AFTER, end_ns=AFTER + 1,
                 outcome="completed", project="/a/api"),
            Turn(agent="claude", session_id="three", id="t3", origin="human", start_ns=AFTER, end_ns=AFTER + 2,
                 outcome="completed", project="/b/api"),
            ModelCall(agent="claude", session_id="one", turn_id="t1", id="m1", model="m", start_ns=AFTER, end_ns=AFTER,
                      complete=True, error=False, stop_reason=None, tokens=Tokens(input=1, output=1),
                      cost_nano_usd=1, project="/work/\x1bhidden"),
            ModelCall(agent="claude", session_id="two", turn_id="t2", id="m2", model="m", start_ns=AFTER, end_ns=AFTER + 1,
                      complete=True, error=False, stop_reason=None, tokens=Tokens(input=1, output=1),
                      cost_nano_usd=1, project="/a/api"),
            ModelCall(agent="claude", session_id="three", turn_id="t3", id="m3", model="m", start_ns=AFTER, end_ns=AFTER + 2,
                      complete=True, error=False, stop_reason=None, tokens=Tokens(input=1, output=1),
                      cost_nano_usd=1, project="/b/api"),
        ]
        store.record([("f", (1, 1), events)], READY)
        store.mark_history_complete(AFTER)
        store.close()
        env = self.env()
        with only_one(self.state):
            code, table, _ = run_cli("usage", "--by", "project", env=env)
            code2, raw, _ = run_cli("usage", "--by", "project", "--json", env=env)
        self.assertEqual((code, code2), (0, 0))
        self.assertNotIn("\x1b", table)
        self.assertIn("hidden", table)
        self.assertIn("/a/api", table)
        self.assertIn("/b/api", table)
        projects = {row["project"] for row in json.loads(raw)["rows"]}
        self.assertEqual(projects, {"/work/\x1bhidden", "/a/api", "/b/api"})

    def test_disabled_source_keeps_saved_history(self):
        self.install()
        sync([Claude(self.config)], directory=self.state, clock=lambda: self.now)
        cfg = self.state / "cfg" / "stintd"
        cfg.mkdir(parents=True)
        (cfg / "config.json").write_text(json.dumps({
            "sources": {name: {"enabled": name != "claude"} for name in
                        ("claude", "claude-cowork", "antigravity", "antigravity-app", "grok", "grok-app", "opencode")}
        }))
        env = self.env()
        with only_one(self.state):
            code, out, _ = run_cli("usage", "--json", env=env)
        self.assertEqual(code, 0)
        self.assertIn("claude-opus-5-6", out)

    def test_newer_database_stops_the_cli(self):
        self.install()
        db = sqlite3.connect(self.state / "state.db")
        db.execute("PRAGMA user_version = 99")
        db.commit()
        db.close()
        code, _, err = run_cli("usage", env=self.env())
        self.assertEqual(code, 1)
        self.assertIn("different version", err)

    def test_events_hide_project_unless_content_is_asked(self):
        path = str(FIXTURES / "projects/demo/session-old.jsonl")
        env = self.env()
        _, plain, _ = run_cli("events", path, env=env)
        _, full, _ = run_cli("events", "--content", path, env=env)
        self.assertIn('"project":null', plain)
        self.assertIn('"/work/demo"', full)

    def test_sessions_and_show_json(self):
        env = self.env()
        code, out, _ = run_cli("sessions", "--json", env=env)
        self.assertEqual(code, 0)
        sessions = json.loads(out)["sessions"]
        self.assertTrue(sessions)
        self.assertIn("start_ms", sessions[0])
        code, shown, _ = run_cli("show", sessions[0]["session_id"], "--json", env=env)
        data = json.loads(shown)
        self.assertEqual(code, 0)
        self.assertEqual(data["session"]["session_id"], sessions[0]["session_id"])
        self.assertTrue(data["turns"])

    def test_same_session_id_under_two_agents_and_unfinished_turns(self):
        store = Store(self.state / "state.db", "host", BEFORE)
        self.addCleanup(store.close)
        events = [
            Turn(agent="claude", session_id="shared", id="t-claude", origin="human", start_ns=AFTER, end_ns=AFTER,
                 outcome="completed", project="/work/demo"),
            Turn(agent="grok", session_id="shared", id="t-grok", origin="human", start_ns=AFTER, end_ns=AFTER,
                 outcome="completed", project="/work/grok"),
            ModelCall(agent="claude", session_id="shared", turn_id="t-claude", id="m-claude", model="m",
                      start_ns=AFTER, end_ns=AFTER, complete=True, error=False, stop_reason=None,
                      tokens=Tokens(input=1, output=1), cost_nano_usd=1, project="/work/demo"),
            ModelCall(agent="grok", session_id="shared", turn_id="missing", id="m-grok", model="m",
                      start_ns=AFTER, end_ns=AFTER, complete=True, error=False, stop_reason=None,
                      tokens=Tokens(input=2, output=2), cost_nano_usd=2, project="/work/grok"),
            ModelCall(agent="claude", session_id="shared", turn_id=None, id="m-none", model="m",
                      start_ns=AFTER, end_ns=AFTER, complete=True, error=False, stop_reason=None,
                      tokens=Tokens(input=3, output=3), cost_nano_usd=3, project="/work/demo"),
        ]
        store.record([("f", (1, 1), events)], READY)
        store.mark_history_complete(AFTER)
        store.close()
        env = self.env()
        with only_one(self.state):
            code, _, err = run_cli("show", "shared", env=env)
            self.assertEqual(code, 1)
            self.assertIn("more than one session", err)
            code, shown, _ = run_cli("show", "shared", "--agent", "grok", "--json", env=env)
            code2, claude, _ = run_cli("show", "shared", "--agent", "claude", "--json", env=env)
        self.assertEqual((code, code2), (0, 0))
        grok = json.loads(shown)
        self.assertEqual(grok["session"]["agent"], "grok")
        self.assertEqual(grok["turns"][-1]["outcome"], "unfinished")
        outcomes = [turn["outcome"] for turn in json.loads(claude)["turns"]]
        self.assertIn("no turn", outcomes)

    def test_a_turn_that_crosses_midnight_belongs_to_the_day_it_ended(self):
        start = history.local_midnight_ns(date(2026, 1, 2)) - 1_000_000_000
        end = history.local_midnight_ns(date(2026, 1, 2)) + 1_000_000_000
        store = Store(self.state / "state.db", "host", BEFORE)
        self.addCleanup(store.close)
        events = [
            Turn(agent="claude", session_id="night", id="t", origin="human", start_ns=start, end_ns=end,
                 outcome="completed", project="/work/demo"),
            ModelCall(agent="claude", session_id="night", turn_id="t", id="m", model="m", start_ns=start, end_ns=end,
                      complete=True, error=False, stop_reason=None, tokens=Tokens(input=1, output=1),
                      cost_nano_usd=1, project="/work/demo"),
        ]
        store.record([("f", (1, 1), events)], end + TURN_SETTLES_NS)
        store.mark_history_complete(end)
        store.close()
        env = self.env()
        with only_one(self.state):
            code, before, _ = run_cli("usage", "--by", "day", "--since", "2026-01-01", "--until", "2026-01-01",
                                      "--json", env=env)
            code2, after, _ = run_cli("usage", "--by", "day", "--since", "2026-01-02", "--until", "2026-01-02",
                                      "--json", env=env)
        self.assertEqual((code, code2), (0, 0))
        self.assertEqual(json.loads(before)["rows"], [])
        self.assertEqual([row["day"] for row in json.loads(after)["rows"]], ["2026-01-02"])

    def test_csv_and_table_output(self):
        env = self.env()
        code, table, _ = run_cli("usage", "--by", "day,project", env=env)
        self.assertEqual(code, 0)
        self.assertIn("DAY", table)
        self.assertIn("PROJECT", table)
        code, csv_out, _ = run_cli("sessions", "--csv", "--limit", "0", env=env)
        self.assertEqual(code, 0)
        self.assertTrue(csv_out.splitlines()[0].startswith("agent,session_id,client,project"))
        code, shown, _ = run_cli("show", "session-moved", "--csv", env=env)
        self.assertEqual(code, 0)
        self.assertIn("outcome", shown.splitlines()[0])


if __name__ == "__main__":
    unittest.main()
