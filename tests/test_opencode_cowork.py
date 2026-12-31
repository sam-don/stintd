"""OpenCode's database and Claude Desktop's folders, with made-up sessions."""

import json
import shutil
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import history, service, store
from stintd.claude_transcript import Claude, Cowork, parse_time
from stintd.events import Tokens
from stintd.opencode import OpenCode
from stintd.orchestrator import Origin
from stintd.otlp import span
from stintd.settings import Settings
from stintd.sources import source_for
from stintd.store import SECOND, Store
from stintd.sync import Collector
from stintd.watcher import Watcher
from test_agents import BASE, MS, Case, files_under

FIXTURES = Path(__file__).parent / "fixtures" / "claude"
T0 = BASE // MS
SCHEMA = """
CREATE TABLE session_v2 (id text PRIMARY KEY, parent_id text, fork_session_id text, agent text, time_updated integer);
CREATE TABLE event_sequence (aggregate_id text PRIMARY KEY, seq integer);
CREATE TABLE session_message (id text PRIMARY KEY, session_id text, type text, seq integer,
                              time_created integer, time_updated integer, data text);
CREATE TABLE session_part (message_id text, session_id text, ordinal integer, type text, data text);
"""


def tool(tool_id, name, ran, completed=None, status="completed", child=None):
    times = {"created": T0 + ran - 1, "ran": T0 + ran, **({"completed": T0 + completed} if completed else {})}
    metadata = {"sessionID": child} if child else {}
    return {"type": "tool", "id": tool_id, "name": name, "time": times,
            "state": {"status": status, "input": {"x": "SECRET"}, "metadata": metadata, "error": {"message": "SECRET"}}}


class OpenCodeCase(Case):
    def setUp(self):
        super().setUp()
        self.source = OpenCode(self.temp / "opencode")
        self.path = self.source.root / "opencode.db"
        self.source.root.mkdir()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)
        self.next = {}

    def write(self, *statements):
        with closing(sqlite3.connect(self.path)) as db, db:
            for statement in statements:
                db.execute(*statement)

    def session(self, name, parent=None, fork=None, agent="build"):
        self.next[name] = 0
        self.write(("INSERT INTO session_v2 VALUES (?, ?, ?, ?, 0)", (name, parent, fork, agent)),
                   ("INSERT INTO event_sequence VALUES (?, 0)", (name,)))

    def row(self, session, kind, at, updated=None, parts=(), row_id=None, **data):
        """Add or replace a row. Times are milliseconds after the start."""
        if row_id is None:
            self.next[session] += 1
            row_id = f"msg_{session}{self.next[session]:03}"
        seq = int(row_id[-3:])
        self.write(
            ("INSERT OR REPLACE INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
             (row_id, session, kind, seq, T0 + at, T0 + (updated or at), json.dumps(data))),
            ("DELETE FROM session_part WHERE message_id = ?", (row_id,)),
            *[("INSERT INTO session_part VALUES (?, ?, ?, 'tool', ?)", (row_id, session, i, json.dumps(p)))
              for i, p in enumerate(parts)],
            ("UPDATE event_sequence SET seq = seq + 1 WHERE aggregate_id = ?", (session,)),
        )
        return row_id

    def ask(self, session, at):
        return self.row(session, "user", at, text="SECRET")

    def reply(self, session, at, end, finish="stop", tokens=(10, 100, 0, 5, 2), parts=(), model="qwen", **data):
        new, read, write, out, thought = tokens
        done = {"streamed": T0 + end, "completed": T0 + end + 1} if finish else {}
        return self.row(session, "assistant", at, parts=parts, **{
            "model": {"id": model, "providerID": "ollama"}, "finish": finish, "cost": 0,
            "tokens": {"input": new, "output": out, "reasoning": thought, "cache": {"read": read, "write": write}},
            "content": [{"type": "text", "text": "SECRET"}], "time": {"created": T0 + at, **done}, **data})

    def idle(self, session, at, outcome="succeeded"):
        return self.row(session, "idle", at, outcome=outcome)

    def read(self):
        return self.source.read(self.path)

    def test_a_turn(self):
        self.session("a")
        asked = self.ask("a", 0)
        first = self.reply("a", 100, 900, "tool-calls", parts=[tool("c1", "shell", 950, 2000), tool("c1", "read", 960, 970, "error")][:1])
        self.ask("a", 1500)
        self.row("a", "compaction", 2100, 2600, status="completed", model={"id": "qwen"}, summary="SECRET",
                 tokens={"input": 7, "output": 3, "cache": {}})
        self.reply("a", 3000, 4000, model="claude-opus-5-6")
        self.idle("a", 4100)
        self.ask("a", 5000)
        self.reply("a", 5100, 5200, "error", tokens=(0,) * 5, error={"type": "x", "message": "SECRET"})
        self.idle("a", 5300, "failed")
        self.ask("a", 6000)
        self.idle("a", 6100, "interrupted")
        self.ask("a", 7000)
        self.reply("a", 7100, 0, None, parts=[tool("c2", "shell", 7200, status="running")])
        out = self.read()
        self.assertEqual([(t.id, t.outcome, t.origin, (t.end_ns - BASE) // MS) for t in out.turns][0], (asked, "completed", "human", 4100))
        self.assertEqual([t.outcome for t in out.turns], ["completed", "error", "interrupted", None])
        self.assertEqual([c.complete for c in out.model_calls], [True, True, True, True, False])
        self.assertEqual({c.turn_id for c in out.model_calls[:3]}, {asked})
        self.assertEqual((out.model_calls[0].end_ns - BASE) // MS, 900)
        self.assertEqual((out.model_calls[1].end_ns - out.model_calls[1].start_ns) // MS, 500)
        self.assertEqual(out.model_calls[0].tokens, Tokens(input=10, cache_read=100, output=7, reasoning=2))
        self.assertIsNone(out.model_calls[0].cost_nano_usd)
        self.assertEqual(out.model_calls[2].cost_nano_usd, 10 * 4000 + 100 * 200 + 7 * 20000)
        self.assertEqual([(t.id, t.name, t.model_call_id) for t in out.tool_calls][0], (f"{first}/c1", "shell", first))
        self.assertIsNone(out.tool_calls[1].end_ns)
        attributes = {a["key"]: a["value"] for a in span(out.model_calls[0])["attributes"]}
        self.assertEqual(attributes["gen_ai.provider.name"], {"stringValue": "ollama"})

    def test_its_own_price_is_used_when_none_is_known(self):
        self.session("a")
        self.ask("a", 0)
        self.reply("a", 1, 2, cost=0.25, model="somebody/model")
        self.reply("a", 3, 4, cost=0.25, model="claude-opus-5-6")
        self.assertEqual([c.cost_nano_usd for c in self.read().model_calls], [250_000_000, 200_000])

    def test_tools_inside_the_row(self):
        self.session("a")
        self.ask("a", 0)
        self.reply("a", 1, 2, "tool-calls", content=[{"type": "text", "text": "SECRET"}, tool("c1", "read", 3, 4, "error")])
        self.assertEqual([(t.name, t.error) for t in self.read().tool_calls], [("read", True)])

    def test_sessions_from_opencode_1_have_no_idle_rows(self):
        self.session("a")
        for at in (0, 100):
            self.ask("a", at)
            self.reply("a", at + 1, at + 5, "tool-calls")
            self.reply("a", at + 10, at + 20)
        self.assertEqual([t.outcome for t in self.read().turns], ["completed", "completed"])

    def test_a_fork_counts_only_what_is_new(self):
        self.session("a")
        self.ask("a", 0)
        self.reply("a", 1, 2)
        self.idle("a", 3)
        self.session("b", fork="a")
        self.write(("INSERT INTO session_message SELECT 'msg_evt_' || seq, 'b', type, seq, time_created, time_updated, data "
                    "FROM session_message WHERE session_id = 'a'",))
        self.next["b"] = 3
        self.ask("b", 10)
        new = self.reply("b", 11, 12)
        self.idle("b", 13)
        out = self.read()
        self.assertEqual([c.id for c in out.model_calls], ["msg_a002", new])
        self.assertEqual(len(out.turns), 2)

    def test_subagents(self):
        self.session("a")
        self.ask("a", 0)
        self.reply("a", 1, 2)
        self.idle("a", 3)
        asked = self.ask("a", 10)
        self.session("child", parent="a", agent="explore")
        self.session("grandchild", parent="child", agent="explore")
        self.ask("grandchild", 20)
        self.reply("grandchild", 21, 22)
        self.idle("grandchild", 23)
        self.ask("child", 15)
        # Not linked yet, so not sent yet.
        self.assertEqual([(c.complete, c.turn_id) for c in self.read().model_calls][1:], [(False, None)])
        self.reply("child", 16, 17, "tool-calls", parts=[tool("g", "subagent", 18, 30, child="grandchild")])
        self.idle("child", 31)
        launched = self.reply("a", 11, 12, "tool-calls", parts=[tool("s", "subagent", 13, 40, child="child")])
        self.idle("a", 41)
        out = self.read()
        calls = {c.subagent_id: c for c in out.model_calls if c.subagent_id}
        self.assertEqual({(c.session_id, c.turn_id, c.subagent_name, c.complete) for c in calls.values()}, {("a", asked, "explore", True)})
        self.assertEqual(calls["child"].parent_tool_id, f"{launched}/s")
        self.assertEqual(calls["grandchild"].parent_tool_id, "msg_child002/g")
        self.assertEqual(len(out.turns), 2)

    def test_parents_that_loop_or_are_gone(self):
        for name, parent in (("a", "b"), ("b", "a"), ("c", "gone")):
            self.session(name, parent=parent)
            self.ask(name, 0)
            self.reply(name, 1, 2, parts=[tool("t", "subagent", 1, 2, child=parent)])
        self.assertEqual([c.complete for c in self.read().model_calls], [False] * 3)

    def collect(self, saved, now):
        collector = Collector(saved, [self.source])
        self.addCleanup(saved.close)
        return lambda: collector.collect(now()), collector

    def test_step_by_step_gives_the_same_as_at_once(self):
        now = [BASE]
        steps, collector = self.collect(Store(self.temp / "steps.db", "h", 0), lambda: now[0])
        self.session("a")
        self.session("k", parent="a")
        running = []
        actions = [
            lambda: self.ask("a", 0),
            lambda: running.append(self.reply("a", 40_000, 0, None, parts=[tool("s", "subagent", 41_000, status="running")])),
            lambda: self.ask("k", 80_000), lambda: self.reply("k", 90_000, 100_000),
            lambda: self.idle("k", 110_000),
            lambda: self.reply("a", 40_000, 41_000, "tool-calls", row_id=running[0],
                               parts=[tool("s", "subagent", 41_000, 200_000, child="k")]),
            lambda: self.reply("a", 210_000, 220_000), lambda: self.idle("a", 230_000),
            lambda: self.ask("a", 300_000), lambda: self.reply("a", 310_000, 320_000), lambda: self.idle("a", 330_000),
        ]
        for action in actions:
            action()
            now[0] += 40 * SECOND
            self.assertEqual(steps()[1], [])
        now[0] = BASE + 1500 * SECOND
        steps()
        once, _ = self.collect(Store(self.temp / "once.db", "h", 0), lambda: now[0])
        once()
        rows = [sorted(d.execute("SELECT * FROM seen")) for d in (collector.store.db, _.store.db)]
        self.assertEqual(*rows)
        self.assertEqual(len(rows[0]), 2 + 4 + 1)
        self.assertEqual(*[[(c.name, c.labels, c.value) for c in x.store.counters()] for x in (collector, _)])
        sessions = collector.followers[self.path][0].sessions
        self.assertEqual({(s.after, s.waiting) for s in sessions.values()}, {(7, False), (3, False)})

    def test_only_changed_sessions_are_read(self):
        for name in "abc":
            self.session(name)
            self.ask(name, 0)
            self.reply(name, 1, 2)
            self.idle(name, 3)
        now = BASE + 3600 * SECOND
        collect, collector = self.collect(Store(self.temp / "s.db", "h", 0), lambda: now)
        collect()
        self.ask("b", 10)
        follower, read = collector.followers[self.path][0], []
        original = follower._read
        follower._read = lambda db, name, session: read.append((name, session.after)) or original(db, name, session)
        collect()
        self.assertEqual(read, [("b", 3)])
        self.assertNotIn("SECRET", repr(vars(follower)))

    def test_nothing_private_is_kept_and_nothing_is_written(self):
        self.session("a")
        self.ask("a", 0)
        self.reply("a", 1, 2, parts=[tool("c", "shell", 1, 2)])
        before = files_under(self.temp)
        follower = self.source.follow(self.path)
        self.assertNotIn("SECRET", repr(follower.update()) + repr(vars(follower)))
        self.assertEqual(files_under(self.temp), before)
        self.assertEqual((source_for(self.path)[0].agent, source_for(self.path)[1]), ("opencode", self.path))

    def test_odd_data(self):
        self.session("a")
        self.ask("a", 0)
        self.reply("a", 1, 2, tokens=(-1, "x", None, 5, 1.5), cost="x", content=3, error="x")
        self.write(("INSERT INTO session_message VALUES ('msg_a003', 'a', 'assistant', 3, 0, 0, '{broken')",),
                   ("INSERT INTO session_message VALUES ('msg_a004', 'a', 'new-kind', 4, 0, 0, '[]')",))
        self.assertEqual(self.read().model_calls[0].tokens.total, 5)
        self.path.unlink()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE message (id)")
        with self.assertRaisesRegex(ValueError, "OpenCode 2"):
            self.read()

    def test_the_service_notices_a_new_reply(self):
        self.session("a")
        now = [BASE + 60 * SECOND]
        saved, watcher = Store(self.temp / "state.db", "h", 0), Watcher()
        self.addCleanup(saved.close)
        self.addCleanup(watcher.close)
        running = service.Service([self.source], Settings(self.temp / "settings"), saved, watcher, lambda: now[0], [].append)
        running.work()
        with closing(sqlite3.connect(self.path)) as held:
            held.execute("SELECT * FROM session_v2").fetchall()
            self.ask("a", 0)
            self.reply("a", 1, 2)
            running.file_events()
            now[0] = running.next_ns()
            self.assertLessEqual(now[0], BASE + 62 * SECOND)
            running.work()
        self.assertEqual(saved.db.execute("SELECT count(*) FROM seen").fetchone()[0], 2)


class ClaudeDesktop(Case):
    def test_cowork_sessions(self):
        source = Cowork(self.temp / "Claude" / "local-agent-mode-sessions")
        claude = source.root / "account" / "org" / "local_1" / ".claude"
        shutil.copytree(FIXTURES / "projects", claude / "projects")
        plugin = source.root / "account" / "org" / "rpm" / "plugin" / "tests" / "fixture.jsonl"
        plugin.parent.mkdir(parents=True)
        shutil.copy(FIXTURES / "projects/demo/session-old.jsonl", plugin)
        found = source.find()
        self.assertEqual(len(found), len(Claude(FIXTURES).find()))
        self.assertIsNone(source.source_of(plugin))
        self.assertEqual([source.source_of(p) for p in found], found)
        calls = [c for p in found for c in source.read(p).model_calls]
        self.assertEqual({(c.agent, c.client) for c in calls}, {("claude", "cowork")})
        watcher = Watcher()
        self.addCleanup(watcher.close)
        self.assertTrue(watcher.add_tree(source.root, lambda p: source.watches(p.relative_to(source.root).parts)))
        watched = {folder for folder, _ in watcher.folders.values()}
        self.assertLessEqual({p.parent for p in found}, watched)
        self.assertNotIn(plugin.parent, watched)

    def test_the_code_tab_is_told_apart(self):
        config = self.temp / "claude"
        path = config / "projects" / "demo" / "s.jsonl"
        path.parent.mkdir(parents=True)
        rows = []
        for i, client in enumerate(("cli", "claude-desktop", "Bad Name!", None)):
            extra = {"entrypoint": client} if client else {}
            when = f"2026-12-20T10:00:{i * 10:02}Z"
            rows += [{"type": "user", "timestamp": when, "promptId": f"p{i}", "turnOrigin": "human", "message": {"content": "hi"}, **extra},
                     {"type": "assistant", "timestamp": when, **extra, "message": {
                         "id": f"m{i}", "model": "claude-opus-5-6", "stop_reason": "end_turn", "usage": {"output_tokens": 1}}}]
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        out = Claude(config).read(path)
        self.assertEqual([c.client for c in out.model_calls], ["cli", "claude-desktop", None, None])
        self.assertEqual([t.client for t in out.turns], ["cli", "claude-desktop", None, None])
        self.assertEqual(store.counts(out.model_calls[1])[0][1]["client"], "claude-desktop")
        self.assertNotIn("client", store.counts(out.model_calls[2])[0][1])

    def test_orchestrator_entrypoint_becomes_sdk(self):
        config = self.temp / "claude"
        path = config / "projects" / "demo" / "sdk.jsonl"
        path.parent.mkdir(parents=True)
        # None after "t3-code" carries over "sdk" and the t3code hint; any other entrypoint clears the hint;
        # "T3-Code" is case-sensitive and invalid.
        entrypoints = ("t3-code", None, "sdk-ts", "sdk-py", "sdk-cli", "cli", "other-tool", "T3-Code", "Bad Name!", None)
        rows = []
        for i, entrypoint in enumerate(entrypoints):
            extra = {"entrypoint": entrypoint} if entrypoint else {}
            when = f"2026-12-20T11:{i:02}:00Z"
            rows += [
                {"type": "user", "timestamp": when, "promptId": f"p{i}", "turnOrigin": "human",
                 "message": {"content": "hi"}, **extra},
                {"type": "assistant", "timestamp": when, **extra, "message": {
                    "id": f"m{i}", "model": "claude-opus-5-6", "stop_reason": "end_turn",
                    "usage": {"output_tokens": 1}}},
            ]
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        source = Claude(config)
        out = source.read(path)
        expected = ["sdk", "sdk", "sdk", "sdk", "sdk", "cli", "other-tool", None, None, None]
        expected_hints = {
            ("turn", "p0"): "t3code", ("model_call", "m0"): "t3code",
            ("turn", "p1"): "t3code", ("model_call", "m1"): "t3code",
        }
        self.assertEqual([c.client for c in out.model_calls], expected)
        self.assertEqual([t.client for t in out.turns], expected)
        self.assertEqual(out.hints, expected_hints)
        self.assertEqual(store.counts(out.model_calls[0])[0][1]["client"], "sdk")
        # Plain SDK entrypoints map to "sdk" without setting an orchestrator hint.
        plain_path = config / "projects" / "demo" / "plain-sdk.jsonl"
        plain_rows = [
            {"type": "user", "timestamp": "2026-12-20T12:00:00Z", "promptId": "p0", "turnOrigin": "human",
             "entrypoint": "sdk-ts", "message": {"content": "hi"}},
            {"type": "assistant", "timestamp": "2026-12-20T12:00:01Z", "entrypoint": "sdk-ts",
             "message": {"id": "m0", "model": "claude-opus-5-6", "stop_reason": "end_turn",
                         "usage": {"output_tokens": 1}}},
        ]
        plain_path.write_text("".join(json.dumps(r) + "\n" for r in plain_rows))
        plain = source.read(plain_path)
        self.assertEqual(([t.client for t in plain.turns], [c.client for c in plain.model_calls], plain.hints),
                         (["sdk"], ["sdk"], {}))
        # Following the same lines incrementally produces the same client and per-event hints.
        followed = source.follow(path).update()
        self.assertEqual([c.client for c in followed.model_calls], expected)
        self.assertEqual([t.client for t in followed.turns], expected)
        self.assertEqual(followed.hints, expected_hints)
        # Cowork's path-fixed client is never overridden by entrypoint, and keeps no orchestrator hint.
        cowork = Cowork(self.temp / "Claude" / "local-agent-mode-sessions")
        cowork_path = cowork.root / "account" / "org" / "local_1" / ".claude" / "projects" / "demo" / "sdk.jsonl"
        cowork_path.parent.mkdir(parents=True)
        shutil.copy(path, cowork_path)
        cowork_out = cowork.read(cowork_path)
        self.assertEqual({c.client for c in cowork_out.model_calls}, {"cowork"})
        self.assertEqual({t.client for t in cowork_out.turns}, {"cowork"})
        self.assertEqual(cowork_out.hints, {})

    def _turn_rows(self, turn_id, call_id, minute, entrypoint=None):
        extra = {"entrypoint": entrypoint} if entrypoint else {}
        start = f"2026-12-20T11:{minute:02}:00Z"
        end = f"2026-12-20T11:{minute:02}:01Z"
        return [
            {"type": "user", "timestamp": start, "promptId": turn_id, "turnOrigin": "human",
             "message": {"content": "hi"}, **extra},
            {"type": "assistant", "timestamp": end, **extra, "message": {
                "id": call_id, "model": "claude-opus-5-6", "stop_reason": "end_turn",
                "usage": {"output_tokens": 1}}},
        ]

    def _run_both_paths(self, name, files, live_origins, saved_origins=None):
        """Run both Collector/Store (sync) and history.open_history on the same transcripts."""
        config = self.temp / name / "claude"
        for rel, rows in files.items():
            path = config / "projects" / "demo" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        source = Claude(config)
        now = BASE + 365 * 86_400 * SECOND
        # Sync path (Collector -> Store).
        sync_store = Store(self.temp / name / "sync.db", "h", 0)
        self.addCleanup(sync_store.close)
        if saved_origins:
            sync_store.save_origins(saved_origins, 0)
        Collector(sync_store, [source], origins=lambda _: dict(live_origins)).collect(now)
        sync_turns = sync_store.db.execute("SELECT id, client, orchestrator FROM turns ORDER BY id").fetchall()
        sync_calls = sync_store.db.execute("SELECT id, client, orchestrator FROM model_calls ORDER BY id").fetchall()
        # History path (open_history).
        hist_dir = self.temp / name / "hist"
        if saved_origins:
            hist_store = Store(hist_dir / "state.db", "h", 0)
            hist_store.save_origins(saved_origins, 0)
            hist_store.close()
        with mock.patch("stintd.history.live.origins", lambda _: dict(live_origins)):
            with history.open_history([source], now_ns=now, directory=hist_dir) as report:
                hist_turns = [tuple(r) for r in report.db.execute(
                    "SELECT id, client, orchestrator FROM turns ORDER BY id")]
                hist_calls = [tuple(r) for r in report.db.execute(
                    "SELECT id, client, orchestrator FROM model_calls ORDER BY id")]
        self.assertEqual(sync_turns, hist_turns)
        self.assertEqual(sync_calls, hist_calls)
        return sync_turns, sync_calls, sync_store

    def test_t3_entrypoint_hint_per_event_and_precedence(self):
        # 1. Pure T3 Code session with no saved or live origin gets client=sdk, orchestrator=t3code.
        turns, calls, saved = self._run_both_paths(
            "pure-t3", {"t3.jsonl": self._turn_rows("p1", "m1", 0, "t3-code")}, {},
        )
        self.assertEqual(turns, [("p1", "sdk", "t3code")])
        self.assertEqual(calls, [("m1", "sdk", "t3code")])
        self.assertTrue(all(c.labels["client"] == "sdk" and c.labels["orchestrator"] == "t3code" for c in saved.counters()))

        # 2. T3 turn then resumed plain CLI turn with live 'neither' (Origin(None)): CLI turn stays null,
        # and live Origin(None) also beats the T3 hint.
        t3_then_cli = self._turn_rows("p1", "m1", 0, "t3-code") + self._turn_rows("p2", "m2", 1, "cli")
        turns, calls, _ = self._run_both_paths(
            "t3-then-cli-neither", {"s1.jsonl": t3_then_cli}, {("claude", "s1"): Origin(None)},
        )
        self.assertEqual(turns, [("p1", "sdk", None), ("p2", "cli", None)])
        self.assertEqual(calls, [("m1", "sdk", None), ("m2", "cli", None)])

        # 3. Same with a saved t3code origin that live 'neither' clears: saved origin is cleared and
        # neither the CLI turn nor the T3 hint overrides Origin(None).
        turns, calls, cleared_store = self._run_both_paths(
            "saved-t3-cleared-by-neither",
            {"s1.jsonl": t3_then_cli},
            {("claude", "s1"): Origin(None)},
            saved_origins={("claude", "s1"): Origin("t3code")},
        )
        self.assertEqual(turns, [("p1", "sdk", None), ("p2", "cli", None)])
        self.assertEqual(calls, [("m1", "sdk", None), ("m2", "cli", None)])
        self.assertEqual(cleared_store.origins(), {})

        # 4. CLI turn first, then T3 turn later (no saved/live origin): CLI turn stays null, T3 turn gets t3code.
        cli_then_t3 = self._turn_rows("p1", "m1", 0, "cli") + self._turn_rows("p2", "m2", 1, "t3-code")
        turns, calls, _ = self._run_both_paths("cli-then-t3", {"s1.jsonl": cli_then_t3}, {})
        self.assertEqual(turns, [("p1", "cli", None), ("p2", "sdk", "t3code")])
        self.assertEqual(calls, [("m1", "cli", None), ("m2", "sdk", "t3code")])

        # 5. T3 session forked and continued in CLI: fork's CLI turn stays null, original's T3 turn gets t3code.
        orig = self._turn_rows("p1", "m1", 0, "t3-code")
        fork = [{"type": "derived-from", "sessions": [{"id": "s1", "via": "fork"}]}] + orig + self._turn_rows("p2", "m2", 1, "cli")
        turns, calls, _ = self._run_both_paths("fork-to-cli", {"s1.jsonl": orig, "s2.jsonl": fork}, {})
        self.assertEqual(turns, [("p1", "sdk", "t3code"), ("p2", "cli", None)])
        self.assertEqual(calls, [("m1", "sdk", "t3code"), ("m2", "cli", None)])

        # 6. Live herdr beats the hint (both when herdr covers the turn and when herdr started later).
        turns, calls, herdr_store = self._run_both_paths(
            "live-herdr", {"s1.jsonl": orig}, {("claude", "s1"): Origin("herdr")},
        )
        self.assertEqual(turns, [("p1", "sdk", "herdr")])
        self.assertEqual(calls, [("m1", "sdk", "herdr")])
        self.assertTrue(all(c.labels["client"] == "sdk" and c.labels["orchestrator"] == "herdr" for c in herdr_store.counters()))

        future = BASE + 400 * 86_400 * SECOND
        turns, calls, _ = self._run_both_paths(
            "saved-herdr-later", {"s1.jsonl": orig}, {}, saved_origins={("claude", "s1"): Origin("herdr", future)},
        )
        self.assertEqual(turns, [("p1", "sdk", None)])
        self.assertEqual(calls, [("m1", "sdk", None)])

        # 7. Live Origin(None) alone beats the hint on a pure T3 session.
        turns, calls, _ = self._run_both_paths(
            "live-neither-only", {"s1.jsonl": orig}, {("claude", "s1"): Origin(None)},
        )
        self.assertEqual(turns, [("p1", "sdk", None)])
        self.assertEqual(calls, [("m1", "sdk", None)])

        # 8. Lone surrogates in event ids are cleaned before hint lookup so hints still match in Store.record.
        surrogate_rows = self._turn_rows("p\ud800", "m\ud800", 0, "t3-code")
        turns, calls, _ = self._run_both_paths("surrogate-hint", {"s1.jsonl": surrogate_rows}, {})
        self.assertEqual(turns, [("p?", "sdk", "t3code")])
        self.assertEqual(calls, [("m?", "sdk", "t3code")])

    def test_a_better_copy_without_a_hint_drops_the_hint_of_a_worse_one(self):
        # The original is read first. The copy ends later and has more tokens, so it is the one that counts.
        worse = self._turn_rows("p1", "m1", 0, "t3-code")
        better = self._turn_rows("p1", "m1", 1, "cli")
        better[1]["message"]["usage"]["output_tokens"] = 2
        fork = [{"type": "derived-from", "sessions": [{"id": "s1", "via": "fork"}]}]
        turns, calls, _ = self._run_both_paths("better-without-hint", {"s1.jsonl": worse, "s2.jsonl": fork + better}, {})
        self.assertEqual(turns, [("p1", "cli", None)])
        self.assertEqual(calls, [("m1", "cli", None)])
        # The other way round, the hint of the better copy counts.
        worse, better = self._turn_rows("p1", "m1", 0, "cli"), self._turn_rows("p1", "m1", 1, "t3-code")
        better[1]["message"]["usage"]["output_tokens"] = 2
        turns, calls, _ = self._run_both_paths("better-with-hint", {"s1.jsonl": worse, "s2.jsonl": fork + better}, {})
        self.assertEqual(turns, [("p1", "sdk", "t3code")])
        self.assertEqual(calls, [("m1", "sdk", "t3code")])

    def test_a_t3_turn_after_running_in_neither_keeps_its_hint(self):
        neither = {("claude", "s1"): Origin(None)}
        for restart in (False, True):
            with self.subTest(restart=restart):
                folder = self.temp / f"restart-{restart}"
                path = folder / "claude" / "projects" / "demo" / "s1.jsonl"
                path.parent.mkdir(parents=True)

                def collect(saved, collector, rows, at, found):
                    with path.open("a") as file:
                        file.writelines(json.dumps(row) + "\n" for row in rows)
                    collector = collector or Collector(saved, [Claude(folder / "claude")])
                    collector.origins = lambda _: found
                    self.assertEqual(collector.collect(parse_time(f"2026-12-20T11:{at}Z"))[1], [])
                    return collector

                saved = Store(folder / "state.db", "h", 0)
                # Seen in neither 9 seconds after p2 ended, so p1 and both calls are saved and p2 is not yet.
                rows = self._turn_rows("p1", "m1", 0, "cli") + self._turn_rows("p2", "m2", 1, "t3-code")
                collector = collect(saved, None, rows, "01:10", neither)
                self.assertEqual(saved.db.execute("SELECT id, orchestrator FROM turns").fetchall(), [("p1", None)])
                if restart:
                    saved.close()
                    saved, collector = Store(folder / "state.db", "h", 0), None
                self.addCleanup(saved.close)
                # The session has ended, so this look knows nothing about it.
                collect(saved, collector, self._turn_rows("p3", "m3", 5, "t3-code"), "07:00", {})
                turns = dict(saved.db.execute("SELECT id, orchestrator FROM turns"))
                calls = dict(saved.db.execute("SELECT id, orchestrator FROM model_calls"))
                # p3 began after that look, so it does not matter whether the look is remembered.
                self.assertEqual((turns["p1"], turns["p3"]), (None, "t3code"))
                self.assertEqual(calls, {"m1": None, "m2": None, "m3": "t3code"})
                # p2 began before it. The look is only remembered while the service runs.
                self.assertEqual(turns["p2"], "t3code" if restart else None)


if __name__ == "__main__":
    unittest.main()
