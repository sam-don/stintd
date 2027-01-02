"""Every record here is made up. Never paste real session data into a test."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import cli
from stintd.claude_state import classify, read_sessions
from stintd.session import Session


class ReadSessions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Path(temp.name) / "config"
        self.proc = Path(temp.name) / "proc"
        (self.config / "sessions").mkdir(parents=True)

    def process(self, pid, start):
        (self.proc / str(pid)).mkdir(parents=True)
        # Fields 3 to 21, then the start time. The name has a space and a bracket.
        fields = " ".join(["S"] + ["0"] * 18)
        (self.proc / str(pid) / "stat").write_text(f"{pid} (a) b) {fields} {start} 0 0\n")

    def record(self, pid, **fields):
        record = {"sessionId": f"s{pid}", "procStart": "500", "status": "busy", "kind": "interactive"}
        (self.config / "sessions" / f"{pid}.json").write_text(json.dumps(record | fields))

    def read(self):
        return read_sessions(self.config, self.proc)

    def test_running_session(self):
        self.process(10, 500)
        self.record(10, statusUpdatedAt=1234, cwd="/work/demo")
        self.assertEqual(
            self.read(),
            [Session("claude", "s10", "working", "native", since_ms=1234, pid=10, cwd="/work/demo")],
        )

    def test_ended_session_is_dropped(self):
        self.record(10)
        self.assertEqual(self.read(), [])

    def test_reused_pid_is_dropped(self):
        self.process(10, 999)
        self.record(10)
        self.assertEqual(self.read(), [])

    def test_helper_process_is_dropped(self):
        self.process(10, 500)
        self.record(10, kind="daemon-worker")
        self.assertEqual(self.read(), [])

    def test_bad_files_do_not_hide_good_ones(self):
        sessions = self.config / "sessions"
        (sessions / "11.json").write_text("{half a rec")
        (sessions / "12.json").write_text("[]")
        (sessions / "13.json").write_bytes(b"\xff\xfe\x00")
        (sessions / "14.json").write_text(" " * (256 * 1024 + 1))
        (sessions / "10.secret.key").write_text("{}")
        self.process(10, 500)
        self.record(10, statusUpdatedAt="soon", cwd=7)
        self.assertEqual([(s.pid, s.since_ms, s.cwd) for s in self.read()], [(10, None, None)])

    def test_no_claude_here(self):
        self.assertEqual(read_sessions(self.config / "missing", self.proc), [])


class Classify(unittest.TestCase):
    def test_states(self):
        for record, expected in [
            ({"status": "busy"}, ("working", None)),
            ({"status": "idle"}, ("idle", None)),
            ({"status": "shell"}, ("idle", "background")),
            ({"status": "waiting", "waitingFor": "permission prompt"}, ("blocked", "permission")),
            ({"status": "waiting", "waitingFor": "input needed"}, ("blocked", "question")),
            ({"status": "waiting", "waitingFor": "something new"}, ("blocked", "other")),
            ({"status": "waiting", "waitingFor": []}, ("blocked", "other")),
            ({"status": "something new"}, ("unknown", None)),
            ({"status": ["busy"]}, ("unknown", None)),
            ({}, ("unknown", None)),
        ]:
            with self.subTest(record=record):
                self.assertEqual(classify(record), expected)


class Output(unittest.TestCase):
    def test_blocked_comes_first(self):
        text = cli.format_status(
            [
                Session("claude", "a", "working", "native", since_ms=0, cwd="/work/one"),
                Session("claude", "b", "blocked", "native", "permission", since_ms=60_000, cwd="/work/two"),
            ],
            now_ms=3_720_000,
        )
        rows = [line.split() for line in text.splitlines()]
        self.assertEqual(rows[1], ["claude", "blocked", "(permission)", "1h01m", "two"])
        self.assertEqual(rows[2], ["claude", "working", "1h02m", "one"])

    def test_project_name_cannot_control_the_terminal(self):
        session = Session("claude", "a", "idle", "native", cwd="/work/\x1b[2J\u202eevil\n")
        text = cli.format_status([session], now_ms=0)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\u202e", text)
        self.assertEqual(len(text.splitlines()), 2)

    def test_json(self):
        with tempfile.TemporaryDirectory() as empty, mock.patch.dict(
            os.environ, dict.fromkeys(("CLAUDE_CONFIG_DIR", "HOME", "GROK_HOME", "CODEX_HOME", "COPILOT_HOME", "GEMINI_CLI_HOME", "XDG_DATA_HOME",
                                       "XDG_STATE_HOME", "XDG_CONFIG_HOME", "T3CODE_HOME"), empty)
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["status", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue()), {"sessions": []})


if __name__ == "__main__":
    unittest.main()
