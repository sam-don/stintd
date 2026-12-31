"""Live state, replaying what running agents were seen to write."""

import fcntl
import json
import os
import sqlite3
import threading
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import isolated  # noqa: F401
from stintd import live
from stintd.live import ASKED, REPLIED
from test_agents import BASE, MS, Case, files_under, proto

T0 = BASE // MS
TOOL = 132


def stamp(at):
    return proto(f1=(T0 + at) // 1000, f2=(T0 + at) % 1000 * MS)


class Live(Case):
    def setUp(self):
        super().setUp()
        self.proc = self.temp / "proc"
        self.proc.mkdir()
        self.locks = {}
        self.hold()

    def hold(self, path=None, pid=100, kind="FLOCK", first="0", comm="agent"):
        """Pretend a process holds a lock, in the kernel's own format."""
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
            self.locks[path, pid] = f"{kind}  ADVISORY  WRITE {pid} 00:21:{path.stat().st_ino} {first} EOF"
            (self.proc / str(pid)).mkdir(exist_ok=True)
            (self.proc / str(pid) / "comm").write_text(comm + "\n")
        text = "".join(f"{i}: {line}\n" for i, line in enumerate(self.locks.values(), 1))
        (self.proc / "locks").write_text(text + "9: -> FLOCK  ADVISORY  WRITE 7 00:21:1 0 EOF\n")

    def release(self, path):
        self.locks = {k: v for k, v in self.locks.items() if k[0] != path}
        self.hold()

    def seen(self, sessions):
        return [(s.session_id, s.state, s.reason, None if s.since_ms is None else s.since_ms - T0) for s in sessions]

    def test_real_locks(self):
        path = self.temp / "real.lock"
        with path.open("w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.assertEqual(live._holder(path, live.lock_holders()), os.getpid())
        self.assertIsNone(live._holder(path, live.lock_holders()))


class Antigravity(Live):
    def setUp(self):
        super().setUp()
        self.home = self.temp / "agy"
        self.lock = self.home / "presence" / "c1.lock"
        self.path = self.home / "conversations" / "c1.db"
        self.path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer, status integer, metadata blob)")
            db.execute("CREATE TABLE trajectory_metadata_blob (id text, data blob)")
            db.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (proto(f7=b"file:///work/my%20app"),))

    def step(self, index, kind, status, start, end=None, tool=b"run_command", waited=None):
        about = {"f1": stamp(start), "f4": proto(f1=b"call", f2=tool, f3=b"SECRET")}
        if waited is not None:
            about["f26"] = proto(f1=[proto(f1=1, f2=stamp(start)), proto(f1=9, f2=stamp(waited))])
        if end is not None:
            about["f8"] = stamp(end)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO steps VALUES (?, ?, ?, ?)", (index, kind, status, proto(**about)))

    def look(self, at=60_000):
        return self.seen(live.antigravity(self.home, self.proc, T0 + at))

    def test_a_turn_as_it_was_seen(self):
        self.hold(self.lock)
        self.assertEqual(self.look(), [("c1", "idle", None, None)])
        working = [("c1", "working", None, 1000)]
        self.step(0, ASKED, 3, 1000, 1000)
        self.assertEqual(self.look(), working)
        self.step(1, REPLIED, 8, 2000)
        self.assertEqual(self.look(), working)
        # Its tool is saved a moment after the reply.
        self.step(1, REPLIED, 3, 2000, 3000)
        self.assertEqual(self.look(3500), working)
        self.step(2, TOOL, 2, 3000)
        self.assertEqual(self.look(), working)
        self.step(2, TOOL, 9, 3000, waited=3500)
        self.assertEqual(self.look(), [("c1", "blocked", "permission", 3500)])
        self.step(2, TOOL, 3, 3000, 9000)
        self.assertEqual(self.look(), working)
        self.step(3, TOOL, 9, 9000, tool=b"ask_question", waited=9500)
        self.step(4, TOOL, 3, 9000, 9600)
        self.assertEqual(self.look(), [("c1", "blocked", "question", 9500)])
        self.step(3, TOOL, 3, 9000, 9900)
        self.step(5, REPLIED, 3, 10_000, 11_000)
        self.assertEqual(self.look(), [("c1", "idle", None, 11_000)])
        self.step(6, ASKED, 3, 20_000)
        self.assertEqual(self.look(), [("c1", "working", None, 20_000)])
        self.release(self.lock)
        self.assertEqual(self.look(), [])

    def test_cancelled_and_failed(self):
        self.hold(self.lock)
        self.step(0, ASKED, 3, 1000)
        for kind, status, expected in ((TOOL, 6, "idle"), (REPLIED, 6, "idle"), (REPLIED, 12, "idle"),
                                       (REPLIED, 7, "error"), (TOOL, 7, "working")):
            self.step(1, kind, status, 2000, 3000)
            self.assertEqual(self.look()[0][1], expected, (kind, status))

    def test_the_folder_and_process(self):
        self.hold(self.lock, 42)
        session = live.antigravity(self.home, self.proc)[0]
        self.assertEqual((session.cwd, session.pid, session.state_source), ("/work/my app", 42, "native"))

    def test_a_subagent_is_not_a_session(self):
        self.hold(self.lock)
        launched = self.home / "brain" / "main" / ".system_generated" / "subagents" / "c1.json"
        launched.parent.mkdir(parents=True)
        launched.write_text("{}")
        self.assertEqual(self.look(), [])

    def test_a_new_format_is_unknown(self):
        self.hold(self.lock)
        self.hold(self.home / "presence" / "gone.lock", 101)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE steps RENAME TO things")
        self.assertEqual([s[1] for s in self.look()], ["unknown", "unknown"])
        self.assertFalse((self.path.parent / "gone.db").exists())


class Grok(Live):
    def setUp(self):
        super().setUp()
        self.home = self.temp / "grok"
        self.folder = self.grok.save("s1", [("t1", 0, [])])
        self.lock = self.folder.parents[1] / "session-writers" / "s1.lock"
        (self.folder / "meta.json").write_text(json.dumps({"workspacePaths": ["/work/app"]}))
        os.utime(self.folder / "usage.json", ns=(0, BASE))

    def pending(self, *tools):
        """The reply whose tools have not finished."""
        reply = {"role": "assistant", "content": [{"type": "text", "text": "SECRET"},
                                                  *({"type": "tool-call", "toolName": t} for t in tools)]}
        with closing(sqlite3.connect(self.folder / "session.sqlite")) as db, db:
            db.execute("INSERT OR REPLACE INTO cursorDiskKV VALUES ('agentKv:blob:ab', ?)",
                       (proto(f4=[json.dumps(reply).encode()] if tools else []),))
            db.execute("UPDATE ItemTable SET value = ?", (json.dumps({"latestRootBlobIdHex": "ab"}),))

    def start(self):
        (self.folder / "grok-started-run").write_text("run")
        os.utime(self.folder / "grok-started-run", ns=(0, BASE + 5000 * MS))

    def look(self):
        return self.seen(live.grok(self.home, self.proc))

    def test_a_turn_as_it_was_seen(self):
        self.assertEqual(self.look(), [])
        self.hold(self.lock, 42)
        self.assertEqual(self.look(), [("s1", "idle", None, 0)])
        self.start()
        self.assertEqual(self.look(), [("s1", "working", None, 5000)])
        self.pending("Shell")
        self.assertEqual(self.look(), [("s1", "working", None, 5000)])
        self.pending("AskQuestion")
        self.assertEqual(self.look(), [("s1", "blocked", "question", None)])
        # After a cancel the unfinished reply stays, but the marker goes.
        (self.folder / "grok-started-run").unlink()
        self.assertEqual(self.look(), [("s1", "idle", None, 0)])
        session = live.grok(self.home, self.proc)[0]
        self.assertEqual((session.cwd, session.pid), ("/work/app", 42))

    def test_a_killed_session_is_gone(self):
        self.start()
        self.lock.parent.mkdir(exist_ok=True)
        self.lock.touch()
        self.assertEqual(self.look(), [])

    def test_damage_still_shows_the_session(self):
        self.hold(self.lock)
        self.start()
        (self.folder / "meta.json").write_text("{")
        (self.folder / "session.sqlite").write_bytes(b"x" * 5000)
        self.assertEqual(self.look(), [("s1", "working", None, 5000)])


class OpenCode(Live):
    def setUp(self):
        super().setUp()
        self.home, self.state = self.temp / "opencode", self.temp / "state"
        self.home.mkdir()
        (self.state / "opencode").mkdir(parents=True)
        self.path = self.home / "opencode.db"
        # Held open, as OpenCode holds it.
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("CREATE TABLE session_v2 (id text PRIMARY KEY, parent_id text, directory text,"
                        " time_busy integer, time_idle integer)")
        self.answers, self.asked = {}, []
        case = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                case.asked.append((self.path, self.headers["Authorization"]))
                self.send_response(200 if self.path in case.answers else 404)
                self.end_headers()
                self.wfile.write(json.dumps({"data": case.answers.get(self.path)}).encode())

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.register()
        self.open(42)

    def register(self, **record):
        url = f"http://127.0.0.1:{self.server.server_port}"
        (self.state / "opencode" / "service.json").write_text(
            json.dumps({"url": url, "pid": 42, "password": "pw", **record}))

    def open(self, pid, comm="opencode"):
        self.hold(self.home / "opencode.db-shm", pid, "POSIX", "128", comm)

    def session(self, name, busy, idle=None, parent=None):
        self.db.execute("INSERT OR REPLACE INTO session_v2 VALUES (?, ?, '/work/app', ?, ?)",
                        (name, parent, T0 + busy, idle and T0 + idle))

    def serve(self, *active, **waiting):
        self.answers = {"/api/session/active": {i: {"type": "running"} for i in active}}
        for i in active:
            for kind in ("permission", "form"):
                self.answers[f"/api/session/{i}/{kind}"] = [{"id": "x"}] if waiting.get(i) == kind else []

    def look(self):
        return self.seen(live.opencode(self.home, self.proc, self.state))

    def test_working_waiting_and_finished(self):
        self.session("a", 1000)
        self.session("old", 100, 200)
        self.serve("a")
        self.assertEqual(self.look(), [("a", "working", None, 1000)])
        self.assertEqual(self.asked[0], ("/api/session/active", "Basic b3BlbmNvZGU6cHc="))
        self.serve("a", a="permission")
        self.assertEqual(self.look(), [("a", "blocked", "permission", None)])
        self.serve("a", a="form")
        self.assertEqual(self.look(), [("a", "blocked", "question", None)])
        self.asked.clear()
        self.session("a", 1000, 2000)
        self.assertEqual((self.look(), self.asked), ([], []))

    def test_a_subagent_that_asks_blocks_its_session(self):
        self.session("a", 1000)
        self.session("b", 2000, parent="a")
        self.session("c", 3000, parent="b")
        self.serve("a", "b", "c", c="permission")
        self.assertEqual(self.look(), [("a", "blocked", "permission", None)])

    def test_after_a_crash(self):
        self.session("a", 1000)
        self.serve()
        self.assertEqual(self.look(), [])
        self.release(self.home / "opencode.db-shm")
        self.open(7, "python3")
        self.assertEqual(self.look(), [])

    def test_a_private_server_or_none_that_answers(self):
        self.session("a", 1000)
        self.serve()
        self.open(43)
        self.assertEqual(self.look(), [("a", "working", None, 1000)])
        self.answers = {}
        self.assertEqual(self.look(), [("a", "working", None, 1000)])
        (self.state / "opencode" / "service.json").unlink()
        self.assertEqual(self.look(), [("a", "working", None, 1000)])

    def test_the_password_stays_here(self):
        self.session("a", 1000)
        with mock.patch.object(live._opener, "open") as sent:
            for url in ("http://192.0.2.1:1", "https://127.0.0.1:1", "http://127.0.0.1@192.0.2.1:1", "file:///etc/passwd", ""):
                self.register(url=url)
                self.assertEqual(self.look()[0][1], "working")
            self.register(pid=99)
            self.look()
        sent.assert_not_called()
        with mock.patch.dict(os.environ, http_proxy="http://192.0.2.1:9"):
            self.register()
            self.serve("a", a="permission")
            self.assertEqual(self.look()[0][1], "blocked")


class Everyone(Case):
    def test_nothing_is_written_and_no_agents_is_fine(self):
        before = files_under(self.temp)
        for read in (live.antigravity, live.grok, live.opencode):
            self.assertEqual(read(self.temp / "none"), [])
        self.assertEqual(files_under(self.temp), before)

    def test_one_that_fails_does_not_hide_the_others(self):
        def broken():
            raise sqlite3.OperationalError("locked")

        self.assertEqual(live.read_all({"one": broken, "two": lambda: ["x"]}), (["x"], ["cannot read one sessions: locked"]))


if __name__ == "__main__":
    unittest.main()
