"""T3 Code and herdr. Every id, path, process and database here is made up."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import isolated  # noqa: F401
from stintd import cli, doctor, orchestrator, herdr, history, live, otlp, t3code, watch
from stintd.claude_transcript import Claude
from stintd.events import ModelCall, Tokens, Turn
from stintd.orchestrator import Look, Origin, label, remember
from stintd.processes import parents, process_start, started_ms
from stintd.session import Session
from stintd.sources import open_sources
from stintd.store import SCHEMA_VERSION, SECOND, Store, counts
from stintd.sync import Collector

BOOT = "00000000-1111-2222-3333-444444444444"
BOOTED = 1_700_000_000
TICK = os.sysconf("SC_CLK_TCK")
T = "orchestration_v2_projection_"
SCHEMA = f"""
CREATE TABLE {T}provider_threads (provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, provider_session_id TEXT,
    updated_at TEXT, payload_json TEXT);
CREATE TABLE {T}threads (thread_id TEXT PRIMARY KEY, active_provider_thread_id TEXT, deleted_at TEXT, payload_json TEXT);
CREATE TABLE {T}provider_sessions (provider_session_id TEXT PRIMARY KEY, status TEXT, payload_json TEXT);
CREATE TABLE {T}runs (run_id TEXT PRIMARY KEY, ordinal INTEGER, provider_thread_id TEXT, status TEXT,
    requested_at TEXT, completed_at TEXT, payload_json TEXT);
CREATE TABLE {T}runtime_requests (runtime_request_id TEXT PRIMARY KEY, thread_id TEXT, kind TEXT, status TEXT,
    created_at TEXT, payload_json TEXT);
CREATE TABLE {T}subagents (subagent_id TEXT PRIMARY KEY, provider_thread_id TEXT, origin TEXT, thread_id TEXT,
    child_thread_id TEXT);
"""


def iso(second):
    """A time some seconds after the made-up computer started, as T3 Code writes it."""
    from datetime import datetime, timezone

    return datetime.fromtimestamp(BOOTED + second, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def ms(second):
    return (BOOTED + second) * 1000


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.proc = self.temp / "proc"
        (self.proc / "sys/kernel/random").mkdir(parents=True)
        (self.proc / "sys/kernel/random/boot_id").write_text(BOOT + "\n")
        (self.proc / "stat").write_text(f"cpu 0\nbtime {BOOTED}\n")
        (self.proc / "locks").write_text("")
        self.t3 = self.temp / "t3" / "userdata"
        self.herdr = self.temp / "state" / "herdr-core" / "default"
        self.claude = self.temp / ".claude"
        for folder in (self.t3 / "provider-processes", self.herdr, self.claude / "sessions", self.claude / "projects"):
            folder.mkdir(parents=True)
        nowhere = dict.fromkeys(("GROK_HOME", "CODEX_HOME", "COPILOT_HOME", "GEMINI_CLI_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME"), str(self.temp / "nowhere"))
        patch = mock.patch.dict(os.environ, nowhere | {
            "HOME": str(self.temp), "CLAUDE_CONFIG_DIR": str(self.claude), "T3CODE_HOME": str(self.temp / "t3"),
            "XDG_STATE_HOME": str(self.temp / "state")})
        patch.start()
        self.addCleanup(patch.stop)
        self.terminals = {}

    # Processes

    def process(self, pid, parent=1, start=100, state="S", environ=None, files=(), comm="claude"):
        folder = self.proc / str(pid)
        (folder / "fd").mkdir(parents=True, exist_ok=True)
        rest = " ".join(["0"] * 17)
        (folder / "stat").write_text(f"{pid} (an agent) {state} {parent} {rest} {start * TICK} 0\n")
        (folder / "comm").write_text(comm + "\n")
        # An empty one belongs to a process that is ending.
        environ = {"LANG": "C"} if environ is None else environ
        (folder / "environ").write_bytes(b"".join(f"{k}={v}\0".encode() for k, v in environ.items()))
        for number, path in enumerate(files):
            (folder / "fd" / str(number)).symlink_to(path)

    def end(self, pid):
        (self.proc / str(pid) / "stat").unlink()

    def claude_session(self, pid, session, status="busy", folder=None, **process):
        self.process(pid, **process)
        folder = (folder or self.claude) / "sessions"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{pid}.json").write_text(json.dumps({"sessionId": session, "status": status, "cwd": "/work/demo"}))

    # T3 Code

    def t3_server(self, pid=50, start=100, children=()):
        self.process(pid, start=start)
        about = lambda pid, start: {"pid": pid, "startTime": f"{BOOT}:{start * TICK}"}
        (self.t3 / "provider-processes" / f"{pid}.json").write_text(json.dumps(
            {"version": 1, "owner": about(pid, start), "processes": [about(*child) for child in children]}))

    def t3_run(self, sql, *values):
        path = self.t3 / t3code.DATABASE
        new = not path.exists()
        with closing(sqlite3.connect(path)) as db, db:
            if new:
                db.executescript(SCHEMA)
            db.execute(sql, values)

    def t3_thread(self, name, driver="claudeAgent", session="ready", strength="strong", native=None):
        payload = {"driver": driver, "nativeThreadRef": {"nativeId": native or f"native-{name}", "strength": strength}}
        self.t3_run(f"INSERT OR REPLACE INTO {T}provider_threads VALUES (?, ?, ?, ?, ?)",
                    f"pt-{name}", f"t-{name}", f"ps-{name}", iso(0), json.dumps(payload))
        self.t3_run(f"INSERT OR REPLACE INTO {T}threads VALUES (?, ?, NULL, '{{}}')", f"t-{name}", f"pt-{name}")
        self.t3_run(f"INSERT OR REPLACE INTO {T}provider_sessions VALUES (?, ?, ?)", f"ps-{name}", session,
                    json.dumps({"cwd": f"/work/{name}"}))

    def t3_turn(self, name, status, ordinal=1, at=200, ended=None):
        self.t3_run(f"INSERT OR REPLACE INTO {T}runs VALUES (?, ?, ?, ?, ?, ?, ?)", f"r-{name}-{ordinal}", ordinal,
                    f"pt-{name}", status, iso(at), None if ended is None else iso(ended), json.dumps({"startedAt": iso(at)}))

    def t3_request(self, name, kind, status="pending", at=210, about=None, request="q"):
        about = {"type": "live", "providerSessionId": f"ps-{name}"} if about is None else about
        self.t3_run(f"INSERT OR REPLACE INTO {T}runtime_requests VALUES (?, ?, ?, ?, ?, ?)", f"{request}-{name}",
                    f"t-{name}", kind, status, iso(at), json.dumps({"responseCapability": about}))

    def t3_read(self):
        return t3code.read(self.t3, t3code.server(self.t3, self.proc))

    def in_t3(self):
        return [(s.agent, s.session_id, s.state, s.reason, s.since_ms) for s in self.t3_read()[1]]

    # herdr

    def terminal(self, pid, front=None, status=None, address=None, state="live", at=300, start=None):
        """`status` is a word or the whole record."""
        self.terminals[str(pid)] = {
            "address": address or f"t{pid}", "pid": pid, "state": state,
            "status": {"state": status} if isinstance(status, str) else status, "status_ms": ms(at),
            "foreground": {"pid": front} if front else None,
            "resume": {"root": {"pid": pid, "start": start * TICK}} if start else {},
        }
        (self.herdr / "terminals.json").write_text(json.dumps({"terminals": self.terminals}))
        lock = self.herdr / "core.lock"
        lock.touch()
        (self.proc / "locks").write_text(f"1: FLOCK  ADVISORY  WRITE 9 00:21:{lock.stat().st_ino} 0 EOF\n")

    def look(self):
        return Look(self.proc)

    def shown(self, sessions=None, sources=None):
        sessions = live.claude_state.read_sessions(self.claude, self.proc) if sessions is None else sessions
        return [(s.session_id, s.state, s.reason, s.state_source, s.orchestrator) for s in self.look().add_to(sessions, sources)]


class T3Code(Case):
    def test_paths(self):
        self.assertEqual(t3code.state_dir({"T3CODE_HOME": "/data/t3"}), Path("/data/t3/userdata"))
        self.assertEqual(t3code.state_dir({"T3CODE_HOME": " ", "HOME": "/h"}), Path("/h/.t3/userdata"))

    def test_not_installed(self):
        self.assertEqual(set(self.t3_read()[0]), set())
        self.assertIsNone(t3code.server(self.temp / "none", self.proc))
        self.t3_server()
        self.assertEqual(self.t3_read()[1], [])

    def test_which_sessions_it_ran(self):
        self.t3_thread("a", session="stopped")
        self.t3_thread("b", driver="cursor")
        self.t3_thread("c", driver="someone-else")
        self.t3_thread("d", strength="weak")
        self.t3_run(f"INSERT INTO {T}provider_threads VALUES ('bad', 't', 'ps', '', '{{broken')")
        self.assertEqual(set(self.t3_read()[0]), {("claude", "native-a"), ("grok", "native-b")})

    def test_states(self):
        self.t3_server()
        for name, status in (("done", "completed"), ("fail", "failed"), ("new", "waiting"), ("odd", "levitating"), ("run", "running")):
            self.t3_thread(name)
            self.t3_turn(name, status, ended=220 if status in ("completed", "failed") else None)
        self.t3_thread("closed", session="stopped")
        self.t3_turn("closed", "running")
        self.t3_thread("empty")
        self.t3_thread("lost", session="error")
        self.t3_thread("start", session="starting")
        self.assertEqual(self.in_t3(), [
            ("claude", "native-done", "idle", None, ms(220)),
            ("claude", "native-empty", "idle", None, None),
            ("claude", "native-fail", "error", None, ms(220)),
            ("claude", "native-lost", "error", None, None),
            ("claude", "native-new", "unknown", None, None),
            ("claude", "native-odd", "unknown", None, None),
            ("claude", "native-run", "working", None, ms(200)),
            ("claude", "native-start", "unknown", None, None),
        ])
        session = self.t3_read()[1][0]
        self.assertEqual((session.orchestrator, session.state_source, session.cwd, session.pid), ("t3code", "t3code", "/work/done", 50))

    def test_the_latest_run_that_started_counts(self):
        self.t3_server()
        self.t3_thread("a")
        self.t3_turn("a", "failed", 1, ended=201)
        self.t3_turn("a", "running", 2, at=230)
        self.t3_turn("a", "queued", 3, at=240)
        self.assertEqual(self.in_t3(), [("claude", "native-a", "working", None, ms(230))])

    def test_requests(self):
        self.t3_server()
        self.t3_thread("a")
        self.t3_turn("a", "running")
        for kind, reason in (("command", "permission"), ("user_input", "question"), ("auth_refresh", "other")):
            self.t3_request("a", kind)
            self.assertEqual(self.in_t3(), [("claude", "native-a", "blocked", reason, ms(210))])
        self.t3_request("a", "command", about={"type": "message"})
        self.assertEqual(self.in_t3()[0][2], "blocked")
        working = [("claude", "native-a", "working", None, ms(200))]
        self.t3_request("a", "command", about={"type": "not_resumable"})
        self.assertEqual(self.in_t3(), working)
        self.t3_request("a", "command", status="resolved")
        self.assertEqual(self.in_t3(), working)

    def test_a_dead_server_leaves_nothing_working(self):
        self.t3_server()
        self.t3_thread("a")
        self.t3_turn("a", "running")
        self.assertEqual(len(self.in_t3()), 1)
        self.process(50, start=999)
        self.assertEqual(self.in_t3(), [], "the pid belongs to another program")
        self.process(50, state="Z")
        self.assertEqual(self.in_t3(), [], "a zombie")
        self.process(50)
        (self.proc / "sys/kernel/random/boot_id").write_text("another boot\n")
        self.assertEqual(self.in_t3(), [], "the computer restarted")
        (self.proc / "sys/kernel/random/boot_id").write_text(BOOT + "\n")
        self.end(50)
        self.assertEqual(self.in_t3(), [])

    def test_what_an_earlier_server_left_is_not_known(self):
        self.t3_server(start=500)
        self.t3_thread("a")
        self.t3_turn("a", "running", at=200)
        self.assertEqual(self.in_t3(), [("claude", "native-a", "unknown", None, None)])
        self.t3_request("a", "command", at=210)
        self.assertEqual(self.in_t3(), [("claude", "native-a", "unknown", None, None)])

    def test_a_request_from_an_earlier_server_hides_nothing(self):
        self.t3_server(start=500)
        self.t3_thread("a")
        self.t3_turn("a", "running", at=600)
        self.t3_request("a", "command", at=210, request="old")
        self.assertEqual(self.in_t3(), [("claude", "native-a", "working", None, ms(600))])
        self.t3_request("a", "command", at=610)
        self.assertEqual(self.in_t3(), [("claude", "native-a", "blocked", "permission", ms(610))])

    def test_a_helper_without_a_thread_takes_no_requests(self):
        self.t3_server()
        self.t3_thread("a")
        self.t3_turn("a", "running")
        self.t3_run(f"INSERT INTO {T}subagents VALUES ('s', 'pt-x', 'provider_native', 't-a', NULL)")
        self.t3_request("a", "command")
        self.t3_run(f"UPDATE {T}runtime_requests SET thread_id = NULL")
        self.assertEqual(self.in_t3(), [("claude", "native-a", "working", None, ms(200))])

    def test_when_the_last_turn_began(self):
        self.t3_thread("a")
        self.t3_thread("b")
        self.t3_turn("a", "completed", 1, at=200, ended=210)
        self.t3_turn("a", "failed", 2, at=300, ended=310)
        self.t3_turn("a", "queued", 3, at=400)
        self.assertEqual(self.t3_read(), ({("claude", "native-a"): ms(300), ("claude", "native-b"): 0}, []))
        self.t3_run(f"UPDATE {T}runs SET payload_json = '{{}}', requested_at = '{iso(295)}' WHERE ordinal = 2")
        self.assertEqual(self.t3_read()[0]["claude", "native-a"], ms(295))
        # A second thread with the same session.
        self.t3_thread("b", native="native-a")
        self.t3_turn("b", "completed", 1, at=250)
        self.assertEqual(self.t3_read()[0], {("claude", "native-a"): ms(295)})

    def test_everything_is_read_at_one_moment(self):
        self.t3_server()
        self.t3_thread("a")
        with closing(sqlite3.connect(self.t3 / t3code.DATABASE)) as db:
            # As when T3 Code has it open, so it can write while this reads.
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("CREATE TABLE more (x)")
            real = t3code._threads

            def threads(reading):
                found = real(reading)
                self.t3_thread("b")
                return found

            with mock.patch("stintd.t3code._threads", threads), mock.patch(
                    "stintd.t3code.read_only", wraps=t3code.read_only) as opened:
                look = self.look()
            self.assertEqual((look.problems, opened.call_count), ([], 1))
            self.assertEqual(set(look.ran), {(s.agent, s.session_id) for s in look.open})
            self.assertEqual(set(self.look().ran), {("claude", "native-a"), ("claude", "native-b")})

    def test_the_newest_request_counts(self):
        self.t3_server()
        self.t3_thread("a")
        self.t3_turn("a", "running")
        self.t3_request("a", "command", at=220, request="z")
        self.t3_request("a", "user_input", at=230, request="y")
        self.assertEqual(self.in_t3(), [("claude", "native-a", "blocked", "question", ms(230))])
        # One that does not name its provider session.
        self.t3_request("a", "command", at=225, about={"type": "message"}, request="x")
        self.assertEqual(self.in_t3()[0][3:], ("question", ms(230)))
        self.t3_request("a", "command", at=240, about={"type": "message"}, request="x")
        self.assertEqual(self.in_t3()[0][3:], ("permission", ms(240)))

    def test_a_server_that_ends_while_it_is_read(self):
        self.t3_server(50, start=100)
        self.t3_server(51, start=500)
        gone = {50}
        with mock.patch("stintd.t3code.started_ms", lambda pid, proc: 0 if pid in gone else started_ms(pid, proc)):
            server = t3code.server(self.t3, self.proc)
            self.assertEqual((server.pid, server.started_ms, server.pids), (51, ms(500), {51}))
            gone.add(51)
            self.assertIsNone(t3code.server(self.t3, self.proc))

    def test_threads_that_share_a_provider_session(self):
        self.t3_server()
        for name in ("a", "b"):
            self.t3_thread(name, driver="opencode")
            self.t3_turn(name, "running")
        self.t3_run(f"UPDATE {T}provider_threads SET provider_session_id = 'ps-a'")
        self.t3_request("a", "command")
        self.assertEqual([row[1:3] for row in self.in_t3()], [("native-a", "blocked"), ("native-b", "working")])

    def test_a_subagent_that_asks_blocks_its_session(self):
        self.t3_server()
        self.t3_thread("a")
        self.t3_turn("a", "running")
        self.t3_thread("helper")
        self.t3_run(f"INSERT INTO {T}subagents VALUES ('s', 'pt-helper', 'provider_native', 't-a', 't-helper')")
        self.t3_request("helper", "command", about={"type": "live", "providerSessionId": "ps-a"})
        self.assertEqual(self.in_t3(), [("claude", "native-a", "blocked", "permission", ms(210))])

    def test_missing_tables(self):
        self.t3_server()
        self.t3_thread("a")
        self.t3_turn("a", "running")
        self.t3_run(f"DROP TABLE {T}subagents")
        self.assertEqual(self.in_t3()[0][2], "working")
        # A run that waits for an answer would look the same.
        self.t3_run(f"DROP TABLE {T}runtime_requests")
        self.assertEqual(self.in_t3()[0][2], "unknown")
        self.t3_run(f"DROP TABLE {T}runs")
        self.assertEqual(self.in_t3()[0][2], "unknown")
        self.t3_run(f"DROP TABLE {T}provider_threads")
        self.assertEqual((self.in_t3(), set(self.t3_read()[0])), ([], set()))

    def test_deleted_threads_and_native_subagents_are_not_sessions(self):
        self.t3_server()
        self.t3_thread("a")
        self.t3_thread("b")
        self.t3_run(f"UPDATE {T}threads SET deleted_at = 'x' WHERE thread_id = 't-a'")
        self.t3_run(f"INSERT INTO {T}subagents VALUES ('s', 'pt-b', 'provider_native', 't-a', 't-b')")
        self.assertEqual(self.in_t3(), [])

    def test_a_broken_or_locked_database_is_a_problem_and_hides_nothing(self):
        self.claude_session(10, "s1")
        self.t3_thread("a")
        with closing(sqlite3.connect(self.t3 / t3code.DATABASE, isolation_level=None)) as db:
            # A write-ahead log means that T3 Code has it open.
            db.execute("PRAGMA locking_mode = EXCLUSIVE")
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("CREATE TABLE more (x)")
            look = self.look()
        self.assertEqual(look.problems, ["cannot read T3 Code sessions: database is locked"])
        (self.t3 / t3code.DATABASE).write_bytes(b"not a database" * 100)
        look = self.look()
        self.assertEqual(len(look.problems), 1)
        self.assertEqual([s.session_id for s in look.add_to(live.claude_state.read_sessions(self.claude, self.proc))], ["s1"])

    def test_nothing_is_written_beside_the_database(self):
        self.t3_thread("a")
        self.t3_read()
        self.assertEqual(sorted(p.name for p in self.t3.iterdir()), ["provider-processes", t3code.DATABASE])


class Herdr(Case):
    def test_terminals_that_do_not_count(self):
        self.assertEqual(herdr.terminals(self.herdr, self.proc), [])
        for pid in (10, 11, 12, 13):
            self.process(pid, start=100)
        self.terminal(10, address="laptop/t1")
        self.terminal(11, state="finished")
        self.terminal(12, start=99)
        self.terminal(14)
        # Saved before a restart, so its pid can belong to any program now.
        self.process(15)
        self.terminal(15)
        (self.proc / "locks").write_text("")
        self.assertEqual(herdr.terminals(self.herdr, self.proc), [])
        self.terminal(13, start=100)
        self.assertEqual(sorted(t.pid for t in herdr.terminals(self.herdr, self.proc)), [13, 15])
        (self.proc / "locks").write_text("")
        self.assertEqual([t.pid for t in herdr.terminals(self.herdr, self.proc)], [13])

    def test_states(self):
        self.claude_session(10, "s1", status="idle")
        for state in ("working", "blocked", "done", "idle", "error"):
            self.terminal(10, 10, state)
            self.assertEqual(self.shown(), [("s1", state, None, "herdr", "herdr")])
        session, = self.look().add_to(live.claude_state.read_sessions(self.claude, self.proc))
        self.assertEqual((session.since_ms, session.pid, session.cwd), (ms(300), 10, "/work/demo"))

    def test_an_unknown_status_leaves_what_the_agent_says(self):
        self.claude_session(10, "s1")
        for status in ("pondering", None, {"state": 7}):
            self.terminal(10, 10, status)
            self.assertEqual(self.shown(), [("s1", "working", None, "native", "herdr")])

    def test_whose_status_it_is(self):
        self.process(9)
        self.claude_session(10, "s1", parent=9)
        for front, app, state in ((10, "claude-code", "done"), (10, "Something", "done"), (9, "Claude Code", "done"),
                                  (9, None, "done"), (9, "vim", "working")):
            self.terminal(9, front, {"state": "done", "app": app} if app else "done")
            self.assertEqual(self.shown()[0][1], state, (front, app))

    def test_an_unknown_status_is_not_guessed_without_the_agent(self):
        self.process(10, files=["/home/x/.gemini/antigravity-cli/presence/c1.lock"])
        self.terminal(10, 10, "pondering")
        self.assertEqual(self.shown([]), [("c1", "unknown", None, "inferred", "herdr")])

    def test_reasons(self):
        self.claude_session(10, "s1")
        for kind, reason in (("permission", "permission"), ("question", "question"), ("auth", "other")):
            self.terminal(10, 10, {"state": "blocked", "kind": kind})
            self.assertEqual(self.shown()[0][1:3], ("blocked", reason))

    def test_a_status_is_old_when_herdr_core_stopped(self):
        self.claude_session(10, "s1", status="idle")
        self.terminal(10, 10, "working", start=100)
        (self.proc / "locks").write_text("")
        self.assertEqual(self.shown(), [("s1", "idle", None, "native", "herdr")])

    def test_only_the_agent_in_front_has_the_status(self):
        self.process(10)
        self.process(11, parent=10)
        self.claude_session(12, "front", status="idle", parent=11)
        self.claude_session(13, "nested", status="busy", parent=12)
        self.claude_session(14, "behind", status="idle", parent=10)
        self.claude_session(15, "elsewhere", status="idle")
        self.terminal(10, 11, "blocked")
        self.assertEqual(self.shown(), [
            ("front", "blocked", None, "herdr", "herdr"),
            ("nested", "working", None, "native", "herdr"),
            ("behind", "idle", None, "native", "herdr"),
            ("elsewhere", "idle", None, "native", None),
        ])

    def test_the_environment(self):
        for pid, name in ((10, "HC_TERMINAL_SOCKET"), (11, "HERDR_PANE_ID"), (12, "OTHER")):
            self.claude_session(pid, f"s{pid}", environ={name: "x"})
        self.claude_session(13, "s13")
        (self.proc / "13" / "environ").unlink()
        self.assertEqual([row[4] for row in self.shown()], ["herdr", "herdr", None, None])
        origins = self.look().origins(live.claude_state.read_sessions(self.claude, self.proc))
        # Seen outside of herdr, or not known at all.
        self.assertEqual(origins["claude", "s12"], Origin(None))
        self.assertNotIn(("claude", "s13"), origins)

    def test_sessions_from_open_files(self):
        files = {
            ("grok", "g1", "cli"): "/home/x/.grok/agent-host/session-leases/g1.lock",
            ("antigravity", "a1", "cli"): "/home/x/.gemini/antigravity-cli/presence/a1.lock",
            ("antigravity", "a2", "cli"): "/home/x/.gemini/antigravity-cli/conversations/a2.db",
            ("claude", "c1", None): "/home/x/.claude/projects/-work/c1.jsonl",
        }
        for pid, (wanted, path) in enumerate(files.items(), 20):
            self.process(pid, files=["/dev/null", path], comm="agy" if wanted[0] == "antigravity" else "claude")
            session = herdr.identify(pid, self.proc)
            self.assertEqual((session.agent, session.session_id, session.client), wanted)
        for pid, paths in enumerate((
            ["/home/x/.claude/projects/-work/c1.jsonl", "/home/x/.claude/projects/-work/c2.jsonl"],
            ["/home/x/.claude/projects/-work/c1/subagents/agent-1.jsonl"],
            ["/home/x/notes/c1.jsonl"], ["/home/x/.gemini/antigravity-cli/conversations/a2.db-wal"],
        ), 30):
            self.process(pid, files=paths, comm="agy" if "antigravity" in paths[0] else "claude")
            self.assertIsNone(herdr.identify(pid, self.proc))

    def test_reading_a_transcript_is_not_a_session(self):
        for pid, (comm, path) in enumerate((("tail", files) for files in (
                "/home/x/.claude/projects/-work/c1.jsonl", "/home/x/.gemini/antigravity-cli/conversations/a2.db")), 20):
            self.process(pid, files=[path], comm=comm)
            self.assertIsNone(herdr.identify(pid, self.proc))

    def test_a_reader_in_a_terminal_is_not_a_session(self):
        self.process(9, comm="bash")
        self.terminal(9, 10, "working")
        for comm in ("less", "tail", "sqlite3", "python3"):
            for path in ("/home/x/.claude/projects/-work/c1.jsonl", "/home/x/.gemini/antigravity-cli/conversations/a2.db"):
                with self.subTest(comm=comm, path=path):
                    link = self.proc / "10" / "fd" / "0"
                    link.unlink(missing_ok=True)
                    self.process(10, parent=9, comm=comm, files=[path])
                    self.assertEqual((self.shown([]), self.look().origins([])), ([], {}))

    def test_a_process_without_a_start_time_changes_nothing(self):
        self.claude_session(10, "s1")
        self.terminal(10, 10, "working")
        sessions = live.claude_state.read_sessions(self.claude, self.proc)
        look = self.look()
        self.end(10)
        self.assertEqual(look.origins(sessions), {})

    def test_a_broken_stat_file(self):
        self.process(10)
        self.assertEqual(process_start(10, self.proc), str(100 * TICK))
        # Long enough to look right when nothing marks the end of the name.
        (self.proc / "10" / "stat").write_text(" ".join(str(n) for n in range(30)))
        self.assertIsNone(process_start(10, self.proc))
        self.assertNotIn(10, parents(self.proc))

    def test_an_agent_and_the_program_it_started(self):
        lock = "/home/x/.gemini/antigravity-cli/presence/c1.lock"
        self.process(10, start=100, files=[lock], comm="agy")
        # The lock stays open in a command that the agent runs.
        self.process(11, parent=10, start=200, files=[lock], comm="bash")
        self.terminal(10, 10, "working")
        self.assertEqual(self.shown([]), [("c1", "working", None, "herdr", "herdr")])
        self.assertEqual(self.look().origins([]), {("antigravity", "c1"): Origin("herdr", (BOOTED + 100) * SECOND)})

    def test_a_command_in_front_that_holds_the_lock_of_its_agent(self):
        lock = "/home/x/.gemini/antigravity-cli/presence/c1.lock"
        self.process(9, comm="bash")
        self.process(10, parent=9, files=[lock], comm="agy")
        self.process(11, parent=10, start=200, files=[lock], comm="bash")
        native = Session("antigravity", "c1", "idle", "native", pid=10, client="cli")
        for app, state in ((None, "blocked"), ("Antigravity", "blocked"), ("vim", None)):
            self.terminal(9, 11, {"state": "blocked", "app": app} if app else "blocked")
            for sessions, otherwise in (([native], ("idle", "native")), ([], ("unknown", "inferred"))):
                with self.subTest(app=app, known=len(sessions)):
                    found, = self.look().add_to(sessions)
                    self.assertEqual((found.pid, found.orchestrator), (10, "herdr"))
                    self.assertEqual((found.state, found.state_source), (state, "herdr") if state else otherwise)

    def test_an_account_with_its_own_folder(self):
        other = self.temp / "accounts" / "two"
        self.claude_session(10, "s1", folder=other, environ={"CLAUDE_CONFIG_DIR": str(other)})
        self.terminal(10, 10, "done")
        self.assertEqual(self.shown(), [("s1", "done", None, "herdr", "herdr")])
        self.assertEqual(self.shown(sources={"grok"}), [])

    def test_broken_file(self):
        self.claude_session(10, "s1")
        (self.herdr / "terminals.json").write_text("{")
        look = self.look()
        self.assertTrue(look.problems[0].startswith("cannot read herdr sessions:"))
        for text in ("[]", '{"terminals": [1]}', '{"terminals": {"1": 3, "2": {"address": "t2", "pid": "x", "state": "live"}}}'):
            (self.herdr / "terminals.json").write_text(text)
            self.assertEqual(self.look().problems, [])


class Together(Case):
    def test_t3_sessions_appear_once(self):
        self.t3_server()
        self.t3_thread("a")
        self.t3_thread("b")
        self.t3_turn("a", "running")
        self.claude_session(60, "native-a", status="busy", parent=50)
        self.claude_session(61, "other")
        self.assertEqual(self.shown(), [
            ("native-a", "working", None, "native", "t3code"), ("other", "working", None, "native", None),
            ("native-b", "idle", None, "t3code", "t3code")])
        self.assertEqual([row[0] for row in self.shown(sources=set())], ["native-a", "other"])

    def test_t3_knows_its_questions(self):
        self.t3_server()
        self.t3_thread("a")
        self.t3_turn("a", "running")
        self.t3_request("a", "command")
        self.claude_session(60, "native-a", status="busy", parent=50)
        self.assertEqual(self.shown(), [("native-a", "blocked", "permission", "t3code", "t3code")])
        self.end(50)
        # The agent outlived the server. T3 Code still ran it, but no longer says what it does.
        self.assertEqual(self.shown(), [("native-a", "working", None, "native", "t3code")])

    def test_t3_inside_herdr_and_the_other_way_round(self):
        inherited = {"HC_TERMINAL_SOCKET": "x"}
        self.t3_server(children=[(70, 100)])
        self.t3_thread("a")
        self.claude_session(60, "native-a", parent=50, environ=inherited)
        # T3 Code started it but has not named it yet.
        self.claude_session(61, "early", parent=50, environ=inherited)
        # One that it started as a separate process.
        self.claude_session(70, "apart", environ=inherited)
        self.process(50, parent=40)
        self.process(40)
        self.terminal(40, 50, "working")
        self.assertEqual([(row[0], row[4]) for row in self.shown()], [("native-a", "t3code"), ("early", None), ("apart", None)])
        self.assertNotIn(("claude", "early"), self.look().origins(live.claude_state.read_sessions(self.claude, self.proc)))
        # The user goes on with a T3 Code session in a terminal.
        self.claude_session(60, "native-a", parent=1, environ=inherited)
        self.assertEqual(self.shown()[0][4], "herdr")

    def test_an_agent_that_outlived_t3_code_inside_herdr(self):
        self.t3_thread("a")
        inherited = {"HERDR_PANE_ID": "x", "T3CODE_THREAD_ID": "t-a"}
        self.claude_session(60, "native-a", environ=inherited)
        self.claude_session(61, "early", environ=inherited)
        self.assertEqual([(row[0], row[4]) for row in self.shown()], [("native-a", "t3code"), ("early", None)])

    def test_a_t3_server_that_is_not_known_inside_herdr(self):
        self.t3_thread("a")
        self.process(40)
        self.process(50, parent=40)
        inherited = {"HERDR_PANE_ID": "x", "T3CODE_THREAD_ID": "t-a"}
        self.claude_session(60, "native-a", parent=50, environ=inherited)
        self.claude_session(61, "early", parent=50, environ=inherited)
        self.terminal(40, 50)
        orchestrators = lambda: [(row[0], row[4]) for row in self.shown()]
        self.assertEqual(orchestrators(), [("native-a", "t3code"), ("early", None)])
        # herdr was started by an agent in T3 Code, so all its terminals have the variable.
        self.process(40, environ=inherited)
        self.assertEqual(orchestrators(), [("native-a", "herdr"), ("early", "herdr")])
        # T3 Code runs in such a terminal, and gives its agents another thread.
        self.process(40, environ=inherited | {"T3CODE_THREAD_ID": "t-other"})
        self.assertEqual(orchestrators(), [("native-a", "t3code"), ("early", None)])
        (self.proc / "40" / "environ").unlink()
        self.assertEqual(orchestrators(), [("native-a", "herdr"), ("early", "herdr")])

    def test_the_last_turn_in_herdr_of_a_session_open_in_t3(self):
        key, since = ("claude", "native-a"), lambda second: (BOOTED + second) * SECOND
        self.t3_server()
        self.t3_thread("a")
        self.t3_turn("a", "completed", 1, at=150, ended=160)
        read = lambda: live.claude_state.read_sessions(self.claude, self.proc)
        look = lambda saved: remember(saved, self.look().origins(read()))
        # The process of T3 Code stays while the user goes on in herdr.
        self.claude_session(55, "native-a", parent=50, start=140)
        self.claude_session(60, "native-a", start=200, environ={"HC_TERMINAL_SOCKET": "x"})
        saved = look(look({}))
        self.assertEqual(saved, {key: Origin("herdr", since(200))})
        self.end(60)
        self.assertEqual(look(saved), saved, "nothing happened in T3 Code since")
        self.end(55)
        self.assertEqual(look(saved), saved)
        made = lambda second: replace(turn(at=BOOTED + second), session_id="native-a")
        self.assertEqual(label(made(290), look(saved)).orchestrator, "herdr")
        # The user goes on in T3 Code before the last turn in herdr is saved.
        self.t3_turn("a", "running", 2, at=300)
        moved = look(saved)
        self.assertEqual(moved, {key: Origin("t3code", since(300))})
        self.assertEqual([label(made(second), moved).orchestrator for second in (290, 310)], [None, "t3code"])
        self.t3_turn("a", "running", 3, at=400)
        self.assertEqual(look(moved), moved)

    def test_a_source_that_is_turned_off(self):
        self.t3_server()
        for name, driver in (("a", "claudeAgent"), ("b", "antigravity"), ("c", "cursor"), ("d", "opencode"), ("e", "codex"),
                             ("f", "githubCopilot")):
            self.t3_thread(name, driver=driver)
        opened = {source.id: source for source in open_sources()}
        shown = lambda *off: [s.session_id for s in live.read_all(
            sources=[source for name, source in opened.items() if name not in off])[0]]
        with mock.patch("stintd.live.orchestrator.Look", lambda: Look(self.proc)):
            everything = {f"native-{name}" for name in "abcdef"}
            self.assertEqual(set(shown()), everything)
            for off, name in (("claude", "a"), ("antigravity-acp", "b"), ("grok-sdk", "c"), ("opencode", "d"), ("codex", "e"),
                              ("copilot-cli", "f")):
                self.assertEqual(sorted(shown(off)), sorted(everything - {f"native-{name}"}))
            self.assertEqual(len(shown("claude-cowork", "antigravity", "antigravity-app", "grok", "grok-app")), 6)

    def test_the_client_of_antigravity_in_t3_code(self):
        """It is known from the folder that holds the session, and otherwise not known."""
        self.t3_server()
        for name, driver in (("a", "antigravity"), ("b", "antigravity"), ("c", "opencode")):
            self.t3_thread(name, driver=driver)
        instances = self.t3 / "providers" / "antigravity"
        clients = lambda sources=None: {s.session_id: s.client for s in live.read_all(sources=sources)[0]}
        with mock.patch("stintd.live.orchestrator.Look", lambda: Look(self.proc)):
            self.assertEqual(clients(), {"native-a": None, "native-b": None, "native-c": None})
            for name in ("native-a", "native-c"):
                (instances / "aa" / "antigravity-acp" / "brain" / name).mkdir(parents=True)
            for sources in (None, open_sources()):
                self.assertEqual(clients(sources), {"native-a": "acp", "native-b": None, "native-c": None})

    def test_nothing_is_forgotten_when_something_cannot_be_read(self):
        self.claude_session(10, "s1")
        sessions = live.claude_state.read_sessions(self.claude, self.proc)
        self.assertEqual(self.look().origins(sessions), {("claude", "s1"): Origin(None)})
        (self.proc / "10" / "environ").write_bytes(b"")
        self.assertEqual(self.look().origins(sessions), {}, "a process that is ending")
        self.claude_session(10, "s1")
        (self.t3 / t3code.DATABASE).write_bytes(b"not a database" * 100)
        self.assertEqual(self.look().origins(sessions), {})
        (self.t3 / t3code.DATABASE).unlink()
        (self.herdr / "terminals.json").write_text("[" * 200_000)
        look = self.look()
        self.assertEqual((look.origins(sessions), len(look.problems)), ({}, 1))

    def test_a_t3_session_in_herdr_and_then_in_a_plain_terminal(self):
        key, inherited = ("claude", "native-a"), {"HC_TERMINAL_SOCKET": "x"}
        read = lambda: live.claude_state.read_sessions(self.claude, self.proc)
        since = lambda second: (BOOTED + second) * SECOND
        self.t3_thread("a", session="stopped")
        saved = remember({}, self.look().origins([]))
        self.assertEqual(saved, {key: Origin("t3code")})
        self.claude_session(60, "native-a", start=200, environ=inherited)
        saved = remember(saved, self.look().origins(read()))
        self.assertEqual(saved, {key: Origin("herdr", since(200))})
        # While it ends, its environment is empty. That does not show that it left herdr.
        (self.proc / "60" / "environ").write_bytes(b"")
        self.assertEqual(remember(saved, self.look().origins(read())), saved)
        self.claude_session(60, "native-a", start=300)
        look, sessions = self.look(), read()
        moved = remember(saved, look.origins(sessions))
        self.assertEqual(moved, {key: Origin("t3code", since(300))})
        self.end(60)
        self.assertEqual(remember(saved, look.origins(sessions)), saved, "it ended just now")
        # What it did in herdr stays apart after it ended.
        self.assertEqual(remember(moved, self.look().origins([])), moved)

    def test_a_t3_session_open_in_herdr_too(self):
        self.t3_thread("a")
        self.claude_session(60, "native-a", start=200, environ={"HC_TERMINAL_SOCKET": "x"})
        self.claude_session(61, "native-a", start=300)
        sessions = live.claude_state.read_sessions(self.claude, self.proc)
        for order in (sessions, sessions[::-1]):
            self.assertEqual(self.look().origins(order), {("claude", "native-a"): Origin("herdr", (BOOTED + 200) * SECOND)})

    def test_a_locked_t3_database_erases_nothing(self):
        self.t3_thread("a")
        self.claude_session(60, "native-a")
        self.claude_session(61, "native-b", environ={"T3CODE_THREAD_ID": "t-b"})
        self.claude_session(62, "s1", environ={"HC_TERMINAL_SOCKET": "x"})
        sessions = live.claude_state.read_sessions(self.claude, self.proc)
        saved = {("claude", "native-a"): Origin("t3code"), ("claude", "native-b"): Origin("t3code")}
        with mock.patch("stintd.t3code.read", side_effect=sqlite3.OperationalError("database is locked")):
            look = self.look()
        self.assertIsNone(look.ran)
        herdr_only = {("claude", "s1"): Origin("herdr", (BOOTED + 100) * SECOND)}
        self.assertEqual(look.origins(sessions), herdr_only)
        self.assertEqual(remember(saved, look.origins(sessions)), saved | herdr_only)
        self.assertEqual([s.orchestrator for s in look.add_to(sessions)], [None, None, "herdr"])

    def test_a_shared_process_says_nothing_about_one_session(self):
        self.process(10, environ={"HC_TERMINAL_SOCKET": "x"})
        self.terminal(10, 10, "working")
        for session in (Session("opencode", "o", "working", "native", pid=10),
                        Session("grok", "g", "working", "native", pid=10, client="app")):
            self.assertEqual(self.look().add_to([session]), [session])
            self.assertEqual(self.look().origins([session]), {})

    def test_read_all_and_folders(self):
        self.t3_server()
        self.t3_thread("a")
        with mock.patch("stintd.live.orchestrator.Look", lambda: Look(self.proc)):
            usual = Claude(self.claude)
            self.assertEqual(live.read_all(sources=[usual]), ([], []))
            usual.configured = "default"
            self.assertEqual([s.session_id for s in live.read_all(sources=[usual])[0]], ["native-a"])
            self.assertEqual(live.read_all({}), ([], []))
        self.assertEqual(set(orchestrator.folders()), {self.t3, self.t3 / "provider-processes", self.herdr})
        self.assertLessEqual(set(orchestrator.folders()), set(live.folders([])))

    def test_session_checks_its_orchestrator(self):
        with self.assertRaises(ValueError):
            Session("claude", "s", "idle", "native", orchestrator="tmux")
        self.assertEqual(Session("claude", "s", "idle", "native").to_dict()["orchestrator"], None)

    def test_status_and_watch(self):
        plain = Session("claude", "a", "idle", "native", cwd="/work/one")
        inside = replace(plain, session_id="b", state="done", state_source="herdr", orchestrator="herdr")
        self.assertNotIn("ORCHESTRATOR", cli.format_status([plain], 0))
        rows = [line.split() for line in cli.format_status([plain, inside], 0).splitlines()]
        self.assertEqual(rows, [["AGENT", "STATE", "FOR", "ORCHESTRATOR", "PROJECT"], ["claude", "done", "-", "herdr", "one"],
                                ["claude", "idle", "-", "-", "one"]])
        for compact in (False, True):
            text = watch.render({"sessions": [plain.to_dict()]}, compact=compact, now_ms=0)
            self.assertNotIn("orchestrator", text.lower())
            text = watch.render(
                {"sessions": [plain.to_dict(), inside.to_dict()]}, width=100, compact=compact, now_ms=0)
            self.assertEqual(text.count("herdr"), 1)


def turn(name="t1", at=1000, **more):
    return Turn("claude", "s1", name, "human", (at - 1) * SECOND, at * SECOND, "completed", client="cli", **more)


def call(name="m1", at=1000, **more):
    return ModelCall("claude", "s1", "t1", name, "made-up", (at - 1) * SECOND, at * SECOND, True, False, None, Tokens(input=5),
                     cost_nano_usd=7, client="cli", **more)


class Saved(Case):
    def store(self, name="state.db"):
        store = Store(self.temp / name, "host", 0)
        self.addCleanup(store.close)
        return store

    def test_labels(self):
        for event in (turn(), call()):
            for _, labels, _ in counts(event):
                self.assertNotIn("orchestrator", labels)
            found = counts(replace(event, orchestrator="t3code"))
            self.assertTrue(found)
            for _, labels, _ in found:
                self.assertEqual((labels["orchestrator"], labels["client"]), ("t3code", "cli"))

    def test_spans(self):
        for event in (turn(), call()):
            sent = lambda e: {a["key"]: a["value"] for a in otlp.span(e)["attributes"]}
            self.assertNotIn("stintd.orchestrator", sent(event))
            self.assertEqual(sent(replace(event, orchestrator="herdr"))["stintd.orchestrator"], {"stringValue": "herdr"})
            self.assertEqual(otlp.span(event)["spanId"], otlp.span(replace(event, orchestrator="herdr"))["spanId"])

    def test_remember(self):
        key = "claude", "s"
        here, there = Origin("herdr", 5), Origin("t3code")
        self.assertEqual(remember({}, {key: here}), {key: here})
        self.assertEqual(remember({key: here}, {}), {key: here})
        self.assertEqual(remember({key: here}, {key: Origin("herdr", 9)}), {key: here})
        self.assertEqual(remember({key: here}, {key: Origin("herdr", 1)}), {key: Origin("herdr", 1)})
        self.assertEqual(remember({key: Origin("t3code", 9)}, {key: here}), {key: here}, "it runs in herdr now")
        # What T3 Code did before herdr does not replace herdr.
        for since in (0, 4, 5):
            self.assertEqual(remember({key: here}, {key: Origin("t3code", since)}), {key: here})
        self.assertEqual(remember({key: here}, {key: Origin("t3code", 6)}), {key: Origin("t3code", 6)})
        self.assertEqual(remember({}, {key: there}), {key: there})
        self.assertEqual(remember({key: here}, {key: Origin(None)}), {})
        # T3 Code alone counts from the beginning. After herdr, nothing moves its start.
        later = Origin("t3code", 9)
        self.assertEqual(remember({key: here}, {key: later}), {key: later})
        for since in (0, 6, 12):
            self.assertEqual(remember({key: later}, {key: Origin("t3code", since)}), {key: later})
        self.assertEqual(remember({}, {key: later}), {key: there})

    def test_only_events_since_then(self):
        origins = {("claude", "s1"): Origin("herdr", 1000 * SECOND)}
        self.assertIsNone(label(turn(at=999), origins).orchestrator)
        self.assertEqual(label(turn(at=1000), origins).orchestrator, "herdr")
        self.assertEqual(label(turn(orchestrator="t3code"), origins).orchestrator, "t3code")
        self.assertIsNone(label(replace(turn(), session_id="s2"), origins).orchestrator)

    def test_an_event_that_has_not_ended(self):
        key = "claude", "s1"
        for event in (turn(at=1001), call(at=1001)):
            event = replace(event, end_ns=None)
            for since, name in ((0, "herdr"), (1000 * SECOND, "herdr"), (1001 * SECOND, None)):
                self.assertEqual(label(event, {key: Origin("herdr", since)}).orchestrator, name)
            event = replace(event, start_ns=None)
            for since, name in ((0, "herdr"), (1, None)):
                self.assertEqual(label(event, {key: Origin("herdr", since)}).orchestrator, name)

    def test_seen_in_neither_covers_only_what_had_started(self):
        key, hints = ("claude", "s1"), {("claude", "turn", "t1"): "t3code"}
        # turn() starts at 999.
        for origins, name in (
            ({}, "t3code"),
            ({key: Origin(None)}, None),
            ({key: Origin(None, seen_ns=1000 * SECOND)}, None),
            ({key: Origin(None, seen_ns=999 * SECOND)}, None),
            ({key: Origin(None, seen_ns=998 * SECOND)}, "t3code"),
            ({key: Origin(None, seen_ns=0)}, "t3code"),
        ):
            with self.subTest(origins=origins):
                self.assertEqual(label(turn(), origins, hints).orchestrator, name)
        # Without a start, it is not known to have started later.
        self.assertIsNone(label(replace(turn(), start_ns=None), {key: Origin(None, seen_ns=1)}, hints).orchestrator)

    def test_the_last_look_that_saw_neither_counts(self):
        store = self.store()
        for at in (900, 1100):
            store.save_origins({("claude", "s1"): Origin(None)}, at * SECOND)
        turns = [turn("t1", at=1000), turn("t2", at=1200)]
        store.record([("f", (1, 1), turns)], 2000 * SECOND, hints={("claude", "turn", t.id): "t3code" for t in turns})
        self.assertEqual(store.db.execute("SELECT id, orchestrator FROM turns ORDER BY id").fetchall(), [("t1", None), ("t2", "t3code")])

    def test_totals_continue_and_an_orchestrator_starts_from_zero(self):
        store = self.store()
        store.record([("f", (1, 1), [turn(), call()])], 2000 * SECOND)
        before = store.counters()
        store.counters_sent(before, 2000 * SECOND)
        store.save_origins({("claude", "s1"): Origin("herdr")}, 2000 * SECOND)
        store.record([("f", (2, 2), [turn(), call(), turn("t2"), call("m2")])], 2100 * SECOND)
        after = store.counters()
        self.assertEqual([c for c in after if "orchestrator" not in c.labels], [replace(c, sent=c.value) for c in before])
        new = [c for c in after if c.labels.get("orchestrator") == "herdr"]
        self.assertEqual(sorted((c.name, c.value, c.sent) for c in new),
                         [("stintd.cost.usd", 7, 0), ("stintd.tokens", 5, 0), ("stintd.turns", 1, 0)])
        body = json.loads(otlp.metrics(new, "host", 2200 * SECOND, 2000 * SECOND))
        for metric in body["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]:
            first, last = metric["sum"]["dataPoints"]
            self.assertEqual(first.get("asInt", first.get("asDouble")), "0" if "asInt" in first else 0)
            self.assertIn({"key": "orchestrator", "value": {"stringValue": "herdr"}}, last["attributes"])
        # The first saved version of an event is kept.
        self.assertEqual(list(store.db.execute("SELECT id, orchestrator FROM turns ORDER BY id")), [("t1", None), ("t2", "herdr")])
        self.assertEqual(list(store.db.execute("SELECT id, orchestrator FROM model_calls ORDER BY id")), [("m1", None), ("m2", "herdr")])

    def version_3(self):
        store = self.store()
        store.record([("f", (1, 1), [turn(), call()])], 2000 * SECOND)
        store.mark_history_complete(1)
        counters = store.counters()
        store.close()
        with closing(sqlite3.connect(self.temp / "state.db")) as db, db:
            for table in ("turns", "model_calls"):
                db.execute(f"ALTER TABLE {table} DROP COLUMN orchestrator")
            db.execute("DROP TABLE orchestrators")
            db.execute("PRAGMA user_version = 3")
        return counters

    def test_upgrade_from_version_3(self):
        counters = self.version_3()
        store = self.store()
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(store.counters(), counters)
        self.assertEqual(store.db.execute("SELECT count(*) FROM files").fetchone()[0], 1, "no need to read again")
        self.assertEqual(store.db.execute("SELECT id, orchestrator FROM turns").fetchall(), [("t1", None)])
        store.save_origins({("claude", "s1"): Origin("t3code")}, 2000 * SECOND)
        store.record([("f", (2, 2), [turn("t2"), call("m2")])], 2100 * SECOND)
        self.assertEqual(store.db.execute("SELECT orchestrator FROM model_calls WHERE id = 'm2'").fetchone()[0], "t3code")

    def test_reports(self):
        self.version_3()
        span = history.parse_range()
        for version, events in ((3, 2), (2, None), (SCHEMA_VERSION + 1, None)):
            with closing(sqlite3.connect(self.temp / "state.db")) as db, db:
                db.execute(f"PRAGMA user_version = {version}")
            if events is None:
                with self.assertRaisesRegex(ValueError, "different version"):
                    doctor.read_state(self.temp)
            else:
                state = doctor.read_state(self.temp)
                self.assertEqual((state["events"], state["history"]), (events, {"turns": 1, "calls": 1}))
                self.assertEqual(doctor.check_state(state).status, "ok")
        with closing(sqlite3.connect(self.temp / "state.db")) as db, db:
            db.execute("PRAGMA user_version = 3")
        with history.open_history([], directory=self.temp) as report:
            row, = history.session_rows(report, span)
            self.assertEqual((row["session_id"], row["orchestrator"]), ("s1", None))
        with closing(sqlite3.connect(self.temp / "state.db")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
        store = self.store()
        store.save_origins({("claude", "s1"): Origin("t3code")}, 2000 * SECOND)
        store.record([("f", (2, 2), [turn("t2", at=1001)])], 2100 * SECOND)
        with history.open_history([], directory=self.temp) as report:
            self.assertEqual(history.session_rows(report, span)[0]["orchestrator"], "t3code")
            self.assertEqual(history.show_session(report, "claude", "s1")[0]["orchestrator"], "t3code")

    def test_a_session_keeps_its_orchestrator_after_it_ends(self):
        path = self.claude / "projects" / "-work-demo" / "s1.jsonl"
        path.parent.mkdir()
        usage = {"input_tokens": 5, "output_tokens": 2}
        rows = [
            {"type": "user", "uuid": "u1", "promptId": "p1", "sessionId": "s1", "timestamp": iso(200), "cwd": "/work/demo",
             "origin": {"kind": "human"}, "message": {"role": "user", "content": "Hello"}},
            {"type": "assistant", "uuid": "a1", "sessionId": "s1", "timestamp": iso(201), "cwd": "/work/demo",
             "message": {"id": "m1", "role": "assistant", "model": "made-up", "stop_reason": "end_turn", "usage": usage,
                         "content": [{"type": "text", "text": "Hi"}]}},
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.claude_session(10, "s1", environ={"HC_TERMINAL_SOCKET": "x"})
        self.addCleanup(mock.patch.stopall)
        mock.patch("stintd.live.claude_state.read_sessions", lambda folder, *_: [
            s for s in [live.claude_state.read_session(folder / "sessions" / "10.json", self.proc)] if s]).start()
        store = self.store()
        collector = Collector(store, [Claude(self.claude)], origins=lambda sources: live.origins(sources, self.look()))
        now = (BOOTED + 202) * SECOND
        self.assertEqual(collector.collect(now)[1], [])
        self.assertEqual(store.origins(), {("claude", "s1"): Origin("herdr", (BOOTED + 100) * SECOND)})
        # The turn is saved half a minute later, when the program is gone.
        self.end(10)
        collector.collect(now + 60 * SECOND)
        self.assertEqual(store.db.execute("SELECT orchestrator FROM turns").fetchall(), [("herdr",)])
        self.assertEqual(store.db.execute("SELECT orchestrator FROM model_calls").fetchall(), [("herdr",)])
        self.assertEqual({c.labels.get("orchestrator") for c in store.counters()}, {"herdr"})

    def test_origins_of_sources(self):
        self.t3_thread("a")
        sources = [SimpleNamespace(id="opencode"), SimpleNamespace(id="claude", directory=None)]
        with mock.patch("stintd.live._live_one", side_effect=OSError("odd")):
            self.assertEqual(live.origins(sources, self.look()), {("claude", "native-a"): Origin("t3code")})


if __name__ == "__main__":
    unittest.main()
