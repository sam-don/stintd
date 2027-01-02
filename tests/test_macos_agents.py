"""Claude Code, Antigravity, and Grok Build as they are on macOS. Every id, path, process, and file here is made up.

Nothing here needs a Mac, except for the last class. The answers of the system are made up too, and go through the code that
reads them.
"""

import json
import struct
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from make_fixtures import SIZES, SdkAgent, sdk_ms
from stintd import claude_state, herdr, live, t3code
from stintd.antigravity import AntigravityAcp
from stintd.claude_transcript import Claude
from stintd.grok_sdk import GrokSdk
from stintd.orchestrator import Look, Origin
from stintd.platforms import macos, processes
from stintd.processes import command, named, ran_at
from stintd.session import Session
from test_agents import AgyHome
from test_macos import SYSTEM
from test_orchestrator import BOOTED, Case, iso, ms
from test_platforms import WRITTEN_DOWN, child

INSTANCE = "0123456789abcdef" * 4
# What cannot be read has no variables either, such as a program of the system.
HIDDEN = object()


def lstart(second):
    """What Claude Code writes down there, in UTC."""
    return datetime.fromtimestamp(BOOTED + second, timezone.utc).strftime("%a %b %e %H:%M:%S %Y")


class MadeUpMac(Case):
    """A Mac with made-up processes. T3 Code and herdr have the same files as on Linux, unless a test says so."""

    def setUp(self):
        super().setUp()
        self.proc = macos.MacProcesses()
        # {pid: (parent, start in microseconds, name, what it was started with)}, and {pid: the files it has open}
        self.running, self.used = {}, {}
        for name, answer in (("_about", lambda pid: self.about(pid)[:3]), ("_every_pid", lambda: [*self.running]),
                             ("_started_with", lambda pid: self.about(pid)[3]), ("_used", lambda pid: self.used.get(pid, set())),
                             ("_files", lambda pid, *_: iter(()))):
            patch = mock.patch.object(macos, name, answer)
            patch.start()
            self.addCleanup(patch.stop)
        (self.t3 / "provider-processes").rmdir()

    def about(self, pid):
        if macos._number(pid) not in self.running:
            raise ProcessLookupError
        return self.running[pid]

    def process(self, pid, parent=1, start=100, environ=None, comm="2.1.240", path="/Users/me/.local/bin/claude", title="claude",
                more=()):
        variables = b"" if environ is HIDDEN else b"".join(f"{k}={v}\0".encode() for k, v in (environ or {"LANG": "C"}).items())
        given = b"".join(f"{text}\0".encode() for text in (title, *more))
        data = struct.pack("i", 1 + len(more)) + path.encode() + b"\0\0\0" + given + variables + (b"" if environ is HIDDEN else SYSTEM)
        self.running[pid] = parent, int((BOOTED + start) * 1_000_000), comm, data

    def end(self, pid):
        del self.running[pid]

    def claude_record(self, pid, **fields):
        record = {"pid": pid, "sessionId": f"s{pid}", "status": "busy", "cwd": "/Users/me/demo", "procStart": lstart(100),
                  "startedAt": ms(101)}
        (self.claude / "sessions" / f"{pid}.json").write_text(
            json.dumps({name: value for name, value in (record | fields).items() if value is not None}))

    def t3_server(self, pid=50, start=100, written=103, **fields):
        self.process(pid, start=start, comm="t3", path="/Users/me/.t3/t3", title="t3")
        about = {"version": 1, "pid": pid, "port": 1, "origin": "http://127.0.0.1:1", "startedAt": iso(written), "serverVersion": "0"}
        (self.t3 / t3code.RUNNING).write_text(json.dumps(about | fields))


class ClaudeCode(MadeUpMac):
    def look(self):
        """(the sessions, how many of them it cannot tell about)"""
        sessions, problems = live.read_all(sources=[self.source])
        return [s.session_id for s in sessions], len(problems)

    def setUp(self):
        super().setUp()
        self.source = Claude(self.claude)
        # read_all() asks the system itself.
        self.addCleanup(setattr, self.source, "live", self.source.live)
        real = self.source.live
        self.source.live = lambda proc=None: real(self.proc)

    def test_a_session(self):
        self.process(10, start=100.9)
        self.claude_record(10, statusUpdatedAt=ms(120))
        self.assertEqual(self.source.live(), [
            Session("claude", "s10", "working", "native", since_ms=ms(120), pid=10, cwd="/Users/me/demo")])

    def test_which_program_wrote_it(self):
        for recorded, began, start, expected in (
                (lstart(100), None, 100.9, (["s10"], 0)),
                # The start that it wrote down wins over the time of the record.
                (lstart(99), ms(101), 100, ([], 0)),
                ("made up", ms(101), 100, (["s10"], 0)),
                (None, ms(101), 100, (["s10"], 0)),
                # The clock can be set a little.
                ("made up", ms(98), 100, (["s10"], 0)),
                ("made up", ms(97), 100, ([], 0)),
                # Nobody can tell, so it is not shown, and that is said.
                ("made up", None, 100, ([], 1)),
                (None, None, 100, ([], 1)),
                *((7, wrong, 100, ([], 1)) for wrong in (True, 0, -1, 1.5, iso(101), [])),
                # Gone.
                ("made up", None, None, ([], 0)),
                (None, ms(101), None, ([], 0)),
                (lstart(100), ms(101), None, ([], 0))):
            with self.subTest(recorded=recorded, began=began, start=start):
                self.running.clear()
                if start is not None:
                    self.process(10, start=start)
                self.claude_record(10, procStart=recorded, startedAt=began)
                self.assertEqual(self.look(), expected)

    def test_one_that_is_not_clear_hides_no_other(self):
        for pid in (10, 11):
            self.process(pid)
            self.claude_record(pid)
        self.claude_record(10, procStart="made up", startedAt=None)
        sessions, problems = live.read_all(sources=[self.source])
        self.assertEqual([s.session_id for s in sessions], ["s11"])
        self.assertEqual(problems, ["cannot read all claude sessions: nothing says whether the program that wrote "
                                    f"{self.claude / 'sessions' / '10.json'} still runs"])
        self.claude_record(10)
        self.assertEqual(self.look(), (["s10", "s11"], 0))

    def test_one_that_ends_while_it_is_read(self):
        self.process(10)
        self.claude_record(10, procStart="made up")
        with mock.patch("stintd.claude_state.ran_at", lambda pid, *_: self.end(pid)):
            self.assertEqual(self.look(), ([], 0))

    def test_its_name(self):
        """The file behind the link that everyone starts is called like the version."""
        names = "claude",
        for path, title, known in (("/Users/me/.local/bin/claude", "claude", True), ("/Users/me/.local/bin/claude", "", True),
                                   ("/Users/me/bin/2.1.240", "claude --resume", True), ("/Users/me/bin/2.1.240", "/opt/claude", True),
                                   ("/Users/me/claude/node", "node", False), ("/usr/bin/tail", "tail", False)):
            self.process(10, path=path, title=title)
            self.assertEqual((command(10, self.proc), named(10, names, self.proc)), ("2.1.240", known), (path, title))
        self.process(10, path="/x", title="x", comm="claude.exe")
        self.assertTrue(named(10, names, self.proc))
        self.assertFalse(named(11, names, self.proc))
        self.process(10, path="/usr/bin/vim", title="vim", comm="vim", more=["claude.md"])
        self.assertFalse(named(10, names, self.proc), "the name of a file that it opens")
        # A process that is found by its open files only.
        transcript = "/Users/me/.claude/projects/-Users-me-demo/s9.jsonl"
        self.process(10)
        self.process(11, path="/usr/bin/tail", title="tail", comm="tail")
        with mock.patch.object(self.proc, "open_files", return_value=[transcript]):
            self.assertEqual(herdr.identify(10, self.proc), Session("claude", "s9", "unknown", "inferred", pid=10))
            self.assertIsNone(herdr.identify(11, self.proc))


class T3OnAMac(MadeUpMac):
    def test_its_server(self):
        self.assertIsNone(t3code.server(self.t3, self.proc))
        self.t3_server()
        self.assertEqual(t3code.server(self.t3, self.proc), t3code.Server(frozenset({50}), 50, ms(100)))
        self.process(50, start=106)
        self.assertIsNone(t3code.server(self.t3, self.proc), "another program has its number")
        self.end(50)
        self.assertIsNone(t3code.server(self.t3, self.proc))
        self.t3_server()
        with mock.patch("stintd.t3code.started_ms", return_value=0):
            self.assertIsNone(t3code.server(self.t3, self.proc), "it has just ended")
        for wrong in ({"pid": "50"}, {"pid": True}, {"pid": 0}, {"pid": None}, {"startedAt": None}, {"startedAt": "soon"}):
            self.t3_server(**wrong)
            self.process(1)
            self.assertIsNone(t3code.server(self.t3, self.proc), wrong)
        for text in ("", "[]", "{half"):
            (self.t3 / t3code.RUNNING).write_text(text)
            self.assertIsNone(t3code.server(self.t3, self.proc), text)

    def test_its_number_goes_to_another_program_meanwhile(self):
        """The start that was compared is the one that counts."""
        self.t3_server()
        before = self.about

        def about(pid):
            found = before(pid)
            self.process(50, start=500)
            return found

        with mock.patch.object(self, "about", about):
            self.assertEqual(t3code.server(self.t3, self.proc), t3code.Server(frozenset({50}), 50, ms(100)))

    def test_linux_has_better_records(self):
        """There the file says nothing that counts, as before."""
        self.t3_server()
        folder = self.temp / "proc" / "50"
        folder.mkdir()
        (folder / "stat").write_text(f"50 (t3) S {'1 ' * 18}100 0\n")
        self.assertIsNotNone(processes(self.temp / "proc").start(50))
        self.assertIsNone(t3code.server(self.t3, self.temp / "proc"))

    def test_antigravity(self):
        """T3 Code runs it in a folder of its own, and is the only one that knows what its sessions do."""
        home = AgyHome(self.t3 / "providers" / "antigravity" / INSTANCE / "antigravity-acp")
        home.ask("c1", 0, 0)
        home.model("c1", 1, 1)
        home.exact("c1", {0: (0, 0), 1: (1.5, 2.25)})
        for other in ("daemon", "log", "cache", "bin", "crashes", "media_cas", "mcp", "annotations", "implicit"):
            (home.root / other).mkdir()
        source = AntigravityAcp()
        self.assertEqual(source.find(), [home.log("c1")])
        self.assertEqual(source.source_of(home.log("c1")), home.log("c1"))
        call, = source.read(home.log("c1")).model_calls
        self.assertEqual((call.client, call.tokens.total, call.end_ns % 10**9), ("acp", 115, 250_000_000))

        self.t3_thread("a", driver="antigravity", native="c1")
        self.t3_turn("a", "running")
        self.assertEqual(self.acp(source), [], "no server runs")
        self.t3_server()
        session, = self.acp(source)
        self.assertEqual((session.session_id, session.state, session.state_source, session.client, session.orchestrator, session.pid),
                         ("c1", "working", "t3code", "acp", "t3code", 50))
        self.t3_request("a", "command")
        self.assertEqual([(s.state, s.reason) for s in self.acp(source)], [("blocked", "permission")])
        self.end(50)
        self.assertEqual(self.acp(source), [])

    def acp(self, source):
        source.configured = "default"
        return live.read_all(sources=[source], look=Look(self.proc))[0]

    def test_what_runs_a_session(self):
        self.t3_server()
        for pid, parent, environ in ((10, 50, None), (11, 50, HIDDEN), (12, 1, {t3code.VARIABLE: "t"}), (13, 1, HIDDEN),
                                     (14, 1, {"HERDR_PANE_ID": "1"}), (15, 1, None), (16, 1, HIDDEN)):
            self.process(pid, parent=parent, environ=environ)
            self.claude_record(pid)
            if pid <= 13:
                self.t3_thread(str(pid), native=f"s{pid}")
        sessions = claude_state.read_sessions(self.claude, self.proc)
        look = Look(self.proc)
        self.assertEqual([s.orchestrator for s in look.add_to(sessions)], ["t3code"] * 4 + ["herdr", None, None])
        since = ms(100) * 1_000_000
        self.assertEqual({session: origin for (_, session), origin in look.origins(sessions).items()}, {
            # Their process is known to be T3 Code's, from its parent or its variable.
            **{f"s{pid}": Origin("t3code", since) for pid in (10, 11, 12)},
            # T3 Code names the session, but nothing says what started this process.
            "s13": Origin("t3code", 0),
            "s14": Origin("herdr", since),
            # Seen to run in neither. What is hidden, as for s16, is not that.
            "s15": Origin(None),
        })
        self.assertEqual(look.problems, [])


class GrokBuild(MadeUpMac):
    """T3 Code runs it with the SDK, which does not write down when its process started."""

    def setUp(self):
        super().setUp()
        self.source = GrokSdk(self.temp / ".cursor")
        self.agent = SdkAgent(self.source.directory, SIZES, folder="/Users/me/t3/worktrees/demo")
        # Its times are on another day than the others here.
        self.zero = sdk_ms(0) / 1000 - BOOTED

    def run_it(self, status, began=10, ended=None, **columns):
        owner = json.dumps({"kind": "turn", "owner": {"runId": "run-1-q1", "pid": 50}})
        self.agent.run("q1", status, began, ended, checkpoint=False, **{"resume": owner, **columns})

    def look(self):
        return [(s.session_id, s.state, s.pid, s.cwd) for s in self.source.live(self.proc)]

    def test_a_run(self):
        self.assertEqual(self.source.find(), [self.agent.index])
        self.assertEqual(self.agent.index.relative_to(self.source.root).parts[0], "Users-me-t3-worktrees-demo")
        self.run_it("RUNNING")
        self.assertEqual(self.look(), [], "no such process")
        working = [(SIZES, "working", 50, "/Users/me/t3/worktrees/demo")]
        # It began 50 ms after the tenth second.
        for start, found in ((0, working), (10, working), (12, working), (12.1, []), (500, [])):
            self.process(50, start=self.zero + start)
            self.assertEqual(self.look(), found, start)
        self.process(50, start=self.zero)
        for wrong in (None, "soon"):
            self.run_it("RUNNING", started_at=wrong)
            self.assertEqual(self.look(), [], "nothing says when it began")

    def test_a_run_of_no_process(self):
        """Nobody asks the system about process 0."""
        self.run_it("RUNNING", resume=json.dumps({"owner": {"runId": "run-1-q1"}}))
        with mock.patch.object(self.proc, "started_ms", return_value=1) as asked:
            self.assertEqual(self.look(), [])
        asked.assert_not_called()

    def test_an_agent_that_is_open(self):
        self.process(50, start=self.zero)
        self.run_it("FINISHED", ended=20)
        shared = Path(f"{self.agent.store}-shm")
        self.assertEqual(self.look(), [], "it was closed")
        shared.touch()
        self.assertEqual(self.look(), [], "nobody has it open")
        self.used[50] = {macos._identity(shared.stat())}
        self.assertEqual([state for _, state, *_ in self.look()], ["idle"])
        self.process(50, start=self.zero + 15)
        self.assertEqual(self.look(), [], "another program reads it")

    def test_what_t3_code_adds(self):
        self.t3_server(start=self.zero, written=self.zero + 1)
        self.run_it("RUNNING")
        self.t3_thread("a", driver="cursor", native=SIZES)
        self.t3_turn("a", "running", at=self.zero + 10)
        self.t3_request("a", "user_input", at=self.zero + 12)
        session, = Look(self.proc).add_to(self.source.live(self.proc), {"grok-sdk"})
        self.assertEqual((session.agent, session.client, session.state, session.reason, session.orchestrator),
                         ("grok", "sdk", "blocked", "question", "t3code"))


class Moments(MadeUpMac):
    def test_ran_at(self):
        self.process(10, start=100)
        self.assertEqual([ran_at(10, moment, self.proc) for moment in (ms(98) - 1, ms(98), ms(200), 0, None)],
                         [False, True, True, None, None])
        self.assertIsNone(ran_at(11, ms(200), self.proc))


@unittest.skipUnless(sys.platform == "darwin", "asks macOS")
class RealProcesses(unittest.TestCase):
    """The same rules, about a process that runs."""

    def test_the_start_of_a_process(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        program = child(self)
        path, now = Path(temp.name, f"{program.pid}.json"), time.time_ns() // 1_000_000
        for record, known in (({"procStart": WRITTEN_DOWN["darwin"](program.pid, 0)}, True), ({"startedAt": now}, True),
                              ({"startedAt": now - 3_600_000}, False), ({"procStart": WRITTEN_DOWN["darwin"](program.pid, 9)}, False),
                              ({}, None)):
            path.write_text(json.dumps({"sessionId": "s1", "status": "busy", **record}))
            unclear = []
            session = claude_state.read_session(path, macos.PROC, unclear)
            self.assertEqual((session and session.pid, unclear), (program.pid if known else None, [path] if known is None else []), record)


if __name__ == "__main__":
    unittest.main()
