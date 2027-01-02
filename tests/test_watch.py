"""The live dashboard. Every record here is made up."""

import contextlib
import fcntl
import io
import json
import math
import os
import pty
import signal
import socket
import struct
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import cli, feed, watch
from stintd.session import Session
from stintd.store import Store
from stintd.sync import STATE
from test_agents import files_under

NOW = 3_720_000


def session(**fields):
    row = {
        "agent": "claude",
        "session_id": "s",
        "state": "idle",
        "state_source": "native",
        "reason": None,
        "since_ms": 0,
        "pid": 1,
        "cwd": "/work/notes",
        "parent_session": None,
        "client": "cli",
    }
    row.update(fields)
    return row


SNAPSHOT = {
    "sessions": [
        session(session_id="idle", state="idle", cwd="/work/notes", since_ms=0),
        session(agent="grok", session_id="work", state="working", client="app", cwd="/work/api", since_ms=3_706_000),
        session(session_id="block", state="blocked", reason="permission", cwd="/work/website", since_ms=3_600_000),
        session(agent="opencode", session_id="ask", state="blocked", reason="question", client=None,
                cwd="/work/docs", since_ms=None),
    ],
    "today": {
        "day": "2026-01-02",
        "agents": {
            "claude": {"turns": 4, "tokens": 1200, "cost_usd": 0.03},
            "grok": {"turns": 1, "tokens": 800, "cost_usd": None},
        },
    },
    "problems": [],
}


class Timed(unittest.TestCase):
    def setUp(self):
        if hasattr(signal, "SIGALRM"):
            self.previous_alarm = signal.signal(signal.SIGALRM, self._timeout)
            signal.alarm(8)

    def tearDown(self):
        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)
            signal.signal(signal.SIGALRM, self.previous_alarm)

    def _timeout(self, *_):
        raise TimeoutError("test timed out")

    def tty_pair(self, size=(80, 24)):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        # A fresh pty is 0x0, which would clip every dashboard line to one cell.
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", size[1], size[0], 0, 0))
        stdin = os.fdopen(slave, "r", buffering=1)
        self.addCleanup(stdin.close)

        class Tty(io.StringIO):
            def isatty(self):
                return True

            def fileno(self):
                return slave

        return master, slave, stdin, Tty


class Render(Timed):
    def text(self, snapshot=None, **options):
        options.setdefault("now_ms", NOW)
        options.setdefault("width", 80)
        options.setdefault("height", 24)
        return watch.render(SNAPSHOT if snapshot is None else snapshot, **options)

    def test_blocked_comes_first_with_reason_and_wait(self):
        lines = self.text().splitlines()
        text = self.text()
        self.assertLess(text.index("blocked (permission)"), text.index("blocked (question)"))
        self.assertLess(text.index("blocked (question)"), text.index("working"))
        self.assertLess(text.index("working"), text.index("idle"))
        blocked = next(line for line in lines if "permission" in line)
        self.assertTrue(blocked.startswith("!"))
        self.assertIn("2m", blocked)
        self.assertIn("website", blocked)
        self.assertIn("cli", blocked)
        unknown_wait = next(line for line in lines if "question" in line)
        self.assertIn("unknown", unknown_wait)

    def test_unknown_project_client_and_reason(self):
        text = self.text({
            "sessions": [session(state="blocked", reason=None, client=None, cwd=None, since_ms=True)],
            "today": None,
            "problems": [],
        })
        self.assertIn("blocked (unknown)", text)
        self.assertGreaterEqual(text.count("unknown"), 3)

    def test_today_keeps_unknown_cost(self):
        text = self.text()
        self.assertIn("today", text)
        self.assertIn("2026-01-02", text)
        self.assertIn("unknown", text)
        self.assertNotIn("$0.03", text.split("today", 1)[1].splitlines()[0])
        known = {
            "sessions": [],
            "today": {"day": "2026-01-02", "agents": {"claude": {"turns": 2, "tokens": 9, "cost_usd": 1.5}}},
            "problems": [],
        }
        self.assertIn("known $1.50", self.text(known))
        self.assertIn("known $", self.text(known, compact=True))
        compact_unknown = self.text({
            "sessions": [session(state="blocked", reason="permission", cwd="/work/website")],
            "today": {"day": "2026-01-02", "agents": {"claude": {"turns": 5, "tokens": 2000, "cost_usd": None}}},
            "problems": [],
        }, width=40, source="standalone")
        self.assertRegex(compact_unknown, r"saved usage  unknown\b")
        self.assertTrue(all(watch.cell_width(line) <= 40 for line in compact_unknown.splitlines()))
        compact_known = self.text({
            "sessions": [session(state="idle", cwd="/work/notes")],
            "today": {"day": "2026-01-02", "agents": {"claude": {"turns": 5, "tokens": 2000, "cost_usd": 1.5}}},
            "problems": [],
        }, width=40, source="standalone")
        self.assertIn("saved usage", compact_known)
        self.assertIn("known $1.50", compact_known)

    def test_non_finite_and_boolean_numbers_stay_unknown(self):
        text = self.text({
            "sessions": [session(since_ms=True)],
            "today": {"day": "2026-01-02", "agents": {
                "claude": {"turns": True, "tokens": 3, "cost_usd": math.nan},
                "grok": {"turns": 1, "tokens": False, "cost_usd": math.inf},
            }},
            "problems": [],
        })
        self.assertIn("unknown", text)
        self.assertNotIn("$nan", text.lower())
        self.assertNotIn("$inf", text.lower())
        self.assertEqual(watch.format_cost(True), "unknown")
        self.assertEqual(watch.wait_text(True, NOW), "unknown")

    def test_missing_today_is_unknown(self):
        text = self.text({"sessions": [], "today": None, "problems": []})
        self.assertIn("today  unknown", text)
        self.assertIn("No running agent sessions.", text)

    def test_unknown_state_is_shown_as_unknown(self):
        text = self.text({"sessions": [session(state="mystery")], "today": None, "problems": []})
        self.assertIn("unknown", text)
        self.assertNotIn("mystery", text)

    def test_control_characters_cannot_rewrite_the_terminal(self):
        dirty = {
            "sessions": [session(agent="cl\x1baude", cwd="/work/\x1b[2J\u202eevil\n", client="c\x07li",
                                 state="blocked", reason="permission")],
            "today": {"day": "2026-01-02", "agents": {"cl\x1baude": {"turns": 1, "tokens": 1, "cost_usd": 0}}},
            "problems": ["cannot read \x1b[31magent"],
        }
        text = self.text(dirty)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\u202e", text)
        self.assertNotIn("\x07", text)
        self.assertIn("evil", text)

    def test_compact_keeps_blocked_and_puts_state_first(self):
        wide = self.text(compact=False, width=80)
        forced = self.text(compact=True, width=80)
        narrow = self.text(compact=False, width=40)
        self.assertIn("AGENT", wide)
        self.assertNotIn("AGENT", forced)
        self.assertNotIn("AGENT", narrow)
        self.assertIn("blocked (permission)", forced)
        self.assertIn("blocked (permission)", narrow)
        blocked = next(line for line in forced.splitlines() if "permission" in line)
        self.assertLess(blocked.index("blocked"), blocked.index("website"))
        self.assertTrue(all(watch.cell_width(line) <= 40 for line in narrow.splitlines()))
        self.assertTrue(watch.compact_layout(False, 40))
        self.assertTrue(watch.compact_layout(False, 60))
        self.assertFalse(watch.compact_layout(False, 80))
        at_sixty = self.text(compact=False, width=60)
        self.assertIn("website", at_sixty)
        self.assertIn("blocked (permission)", at_sixty)

    def test_wide_characters_do_not_wrap(self):
        text = self.text({
            "sessions": [session(state="blocked", reason="permission", cwd="/work/日本語プロジェクト")],
            "today": None,
            "problems": [],
        }, width=20, compact=True)
        self.assertTrue(all(watch.cell_width(line) <= 20 for line in text.splitlines()))
        self.assertIn("blocked", text)

    def test_short_terminal_keeps_blocked_and_today(self):
        crowded = dict(SNAPSHOT)
        crowded["today"] = {
            "day": "2026-01-02",
            "agents": {f"agent{n}": {"turns": 1, "tokens": 1, "cost_usd": 0.1} for n in range(8)},
        }
        crowded["problems"] = [f"problem {n}" for n in range(8)]
        text = self.text(crowded, width=80, height=5)
        self.assertLessEqual(len(text.splitlines()), 5)
        self.assertIn("blocked", text)
        self.assertIn("today", text)

    def test_tiny_and_resized_terminals(self):
        for width, height in ((1, 1), (8, 3), (20, 5), (80, 8), (120, 40)):
            text = self.text(width=width, height=height)
            lines = text.splitlines() or [""]
            self.assertLessEqual(len(lines), height)
            self.assertTrue(all(watch.cell_width(line) <= width for line in lines))
        tall = self.text(width=100, height=24)
        short = self.text(width=80, height=6)
        self.assertIn("today", tall)
        self.assertIn("today", short)
        self.assertIn("blocked", short)
        self.assertLessEqual(len(short.splitlines()), 6)
        lines = tall.splitlines()
        session_at = [index for index, line in enumerate(lines) if any(name in line for name in ("website", "docs", "api", "notes"))]
        today_at = next(index for index, line in enumerate(lines) if line.startswith("today"))
        self.assertEqual(session_at, list(range(session_at[0], session_at[-1] + 1)))
        self.assertTrue(today_at < session_at[0] or today_at > session_at[-1])
        crowded = self.text(SNAPSHOT | {"sessions": SNAPSHOT["sessions"] * 6}, width=80, height=8)
        self.assertIn("more", crowded)

    def test_optional_highlighting(self):
        plain = self.text()
        painted = self.text(color=True)
        self.assertNotIn("\x1b", plain)
        self.assertIn(watch.BOLD, painted)
        self.assertIn("!", painted)
        self.assertTrue(watch.use_color(type("T", (), {"isatty": lambda self: True})(), {}))
        self.assertFalse(watch.use_color(type("T", (), {"isatty": lambda self: True})(), {"NO_COLOR": "1"}))

    def test_order_sessions(self):
        ordered = watch.order_sessions(SNAPSHOT["sessions"] + [session(state=["blocked"])])
        self.assertEqual([row["state"] for row in ordered], ["blocked", "blocked", "working", "idle"])
        self.assertEqual(ordered[0]["reason"], "permission")
        self.assertEqual(ordered[1]["reason"], "question")

    def test_draw_does_not_scroll_a_full_terminal(self):
        out = io.StringIO()
        watch.draw(out, "one\ntwo\nthree", height=3)
        drawn = out.getvalue()
        self.assertIn("three", drawn)
        self.assertNotIn(watch.CLEAR_DOWN, drawn)
        self.assertNotIn("three\n", drawn)

    def test_draw_keeps_a_full_width_last_character(self):
        out = io.StringIO()
        line = "x" * 20
        watch.draw(out, line, height=1)
        self.assertIn(line, out.getvalue())
        self.assertNotIn(watch.CLEAR_DOWN, out.getvalue())

    def test_standalone_empty_usage_is_unknown_and_saved_rows_are_labelled(self):
        empty = self.text({"sessions": [], "today": {"day": "2026-01-02", "agents": {}}, "problems": []},
                          source="standalone")
        self.assertIn("saved usage  unknown", empty)
        self.assertNotIn("none", empty)
        feed = self.text({"sessions": [], "today": {"day": "2026-01-02", "agents": {}}, "problems": []},
                         source="feed")
        self.assertIn("none", feed)
        saved = self.text({
            "sessions": [],
            "today": {"day": "2026-01-02", "agents": {"claude": {"turns": 2, "tokens": 9, "cost_usd": 1.5}}},
            "problems": [],
        }, source="standalone")
        self.assertIn("saved usage", saved)
        self.assertIn("known $1.50", saved)

    def test_problems_stay_visible_and_unknown_sessions(self):
        crowded = dict(SNAPSHOT)
        crowded["problems"] = ["cannot read grok sessions"]
        crowded["sessions"] = SNAPSHOT["sessions"] * 6
        text = self.text(crowded, width=80, height=6)
        self.assertIn("cannot read grok sessions", text)
        unknown = self.text({"sessions": [], "today": None, "problems": ["cannot read grok sessions"]},
                            width=80, height=5)
        self.assertNotIn("No running agent sessions.", unknown)
        self.assertIn("cannot read grok sessions", unknown)
        self.assertIn("Sessions unknown.", unknown)
        short = self.text({
            "sessions": [session(state="blocked", reason="permission", cwd="/work/website")],
            "today": SNAPSHOT["today"],
            "problems": ["cannot read grok sessions"],
        }, width=80, height=3)
        self.assertLessEqual(len(short.splitlines()), 3)
        self.assertIn("blocked (permission)", short)
        self.assertIn("cannot read grok sessions", short)
        for height in range(2, 7):
            text = self.text(SNAPSHOT | {"problems": ["cannot read grok sessions"]}, width=80, height=height)
            self.assertIn("cannot read grok sessions", text, height)


class Protocol(Timed):
    def test_unknown_protocol_is_ignored(self):
        self.assertIsNone(watch.snapshot_from_message({"protocol": 2, "sessions": [], "today": None, "problems": []}))
        self.assertIsNone(watch.parse_feed_line(b"not json"))
        snapshot = watch.parse_feed_line(json.dumps({
            "protocol": 1, "number": 1, "sessions": [session()], "today": None, "problems": ["x"],
        }))
        self.assertEqual(snapshot["sessions"][0]["agent"], "claude")
        self.assertEqual(snapshot["problems"], ["x"])

    def test_protocol_1_without_sessions_is_ignored(self):
        self.assertIsNone(watch.snapshot_from_message({"protocol": 1, "today": None, "problems": []}))
        self.assertIsNone(watch.snapshot_from_message({"protocol": 1, "sessions": "nope", "today": None}))
        snapshot = watch.snapshot_from_message({
            "protocol": 1, "sessions": [session(), {"state": ["blocked"]}, "bad"], "today": None, "problems": [],
        })
        self.assertEqual(len(snapshot["sessions"]), 1)

    def test_wait_text(self):
        self.assertEqual(watch.wait_text(None, NOW), "unknown")
        self.assertEqual(watch.wait_text(NOW - 14_000, NOW), "14s")
        self.assertEqual(watch.wait_text(NOW - 120_000, NOW), "2m")
        self.assertEqual(watch.wait_text(0, NOW), "1h02m")


class FeedAndPoll(Timed):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.path = self.temp / "stintd.sock"
        self.files = self.temp / "agent"
        self.files.mkdir()
        self.sessions, self.used = [], {"day": "2026-01-02", "agents": {}}

    def start(self):
        def read():
            return list(self.sessions), []

        self.feed = feed.Feed(self.path, lambda: self.used, lambda *_: None, read, lambda: [self.files])
        self.feed.start()
        self.addCleanup(self.feed.stop)

    def test_socket_feed_consumption(self):
        self.sessions = [Session("claude", "s", "blocked", "native", "permission", 1000, 1, "/work/demo", client="cli")]
        self.start()
        snapshot = watch.read_feed_once(self.path, wait=3)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["sessions"][0]["state"], "blocked")
        self.assertEqual(snapshot["today"]["agents"], {})
        text = watch.render(snapshot, now_ms=2000, source="feed")
        self.assertIn("blocked (permission)", text)
        self.assertIn("demo", text)

    def test_unknown_protocol_messages_are_skipped(self):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        server.bind(str(self.path))
        server.listen(1)
        server.settimeout(3)

        def serve():
            connection, _ = server.accept()
            with connection:
                connection.sendall(b'{"protocol":2,"sessions":[],"today":null,"problems":[]}\n')
                connection.sendall(json.dumps({
                    "protocol": 1, "number": 1,
                    "sessions": [session(state="working", cwd="/work/api")],
                    "today": None, "problems": [],
                }).encode() + b"\n")
                time.sleep(0.2)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        snapshot = watch.read_feed_once(self.path, wait=3)
        self.assertEqual(snapshot["sessions"][0]["state"], "working")
        thread.join(2)

    def test_standalone_polling_fallback(self):
        polls = []

        def poll():
            polls.append(True)
            return {"sessions": [session(state="working")], "today": None, "problems": []}

        watcher = watch.Watcher(poll=poll, path=self.path, refresh=0.2)
        self.addCleanup(watcher.close)
        snapshot, source = watcher.update()
        self.assertEqual(source, "standalone")
        self.assertEqual(snapshot["sessions"][0]["state"], "working")
        self.assertEqual(polls, [True])
        watcher.update()
        self.assertEqual(polls, [True])

        self.sessions = [Session("claude", "s", "idle", "native", cwd="/work/demo")]
        self.start()
        deadline = time.monotonic() + 3
        source = "standalone"
        while time.monotonic() < deadline:
            snapshot, source = watcher.update()
            if source == "feed":
                break
            time.sleep(0.05)
        self.assertEqual(source, "feed")
        self.assertEqual(snapshot["sessions"][0]["state"], "idle")

        self.feed.stop()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            snapshot, source = watcher.update()
            if source == "standalone":
                break
            time.sleep(0.05)
        self.assertEqual(source, "standalone")
        self.assertGreaterEqual(len(polls), 2)

    def test_silent_feed_falls_back_without_busy_polling(self):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        server.bind(str(self.path))
        server.listen(1)
        polls = []

        def poll():
            polls.append(time.monotonic())
            return {"sessions": [session(state="idle")], "today": None, "problems": []}

        watcher = watch.Watcher(poll=poll, path=self.path, refresh=0.3)
        self.addCleanup(watcher.close)
        snapshot, source = watcher.update()
        self.assertEqual(source, "standalone")
        self.assertEqual(len(polls), 1)
        for _ in range(5):
            watcher.update()
        self.assertEqual(len(polls), 1)
        time.sleep(0.35)
        watcher.update()
        self.assertEqual(len(polls), 2)
        self.assertEqual(snapshot["sessions"][0]["state"], "idle")

    def test_poll_reads_usage_without_writing(self):
        state = self.temp / "state"
        state.mkdir()
        store = Store(state / STATE, "host", 0)
        self.addCleanup(store.close)
        before = files_under(self.temp)
        with mock.patch("stintd.watch.live.read_all", return_value=([], [])):
            snapshot = watch.poll_snapshot(usage=lambda: watch.today_usage(state, now_ns=time.time_ns()))
        self.assertEqual(snapshot["sessions"], [])
        self.assertEqual(snapshot["today"]["agents"], {})
        self.assertEqual(files_under(self.temp), before)
        self.assertIsNone(watch.today_usage(self.temp / "missing"))
        text = watch.render(snapshot, source="standalone", now_ms=NOW)
        self.assertIn("saved usage  unknown", text)

    def test_standalone_poll_reads_configured_sources(self):
        config_home = self.temp / "xdg"
        (config_home / "stintd").mkdir(parents=True)
        (config_home / "stintd" / "config.json").write_text(
            json.dumps({"sources": {"grok": {"enabled": False}}}), encoding="utf-8")
        seen = {}

        def fake(readers=None, sources=None):
            seen["ids"] = None if sources is None else [source.id for source in sources]
            return [], []

        env = {"XDG_CONFIG_HOME": str(config_home), "HOME": str(self.temp / "home")}
        with mock.patch.dict(os.environ, env), mock.patch("stintd.watch.live.read_all", side_effect=fake):
            snapshot = watch.poll_snapshot(usage=lambda: None)
        self.assertIn("claude", seen["ids"])
        self.assertNotIn("grok", seen["ids"])
        self.assertEqual(snapshot["problems"], [])

        (config_home / "stintd" / "config.json").write_text("{", encoding="utf-8")
        with mock.patch.dict(os.environ, env), mock.patch("stintd.watch.live.read_all", side_effect=fake):
            snapshot = watch.poll_snapshot(usage=lambda: None)
        self.assertEqual(snapshot["sessions"], [])
        self.assertTrue(snapshot["problems"][0].startswith("settings: "))

    def test_real_stored_usage_is_shown_as_saved(self):
        from stintd.events import ModelCall, Tokens, Turn

        state = self.temp / "saved"
        state.mkdir()
        now = time.time_ns()
        store = Store(state / STATE, "host", 0)
        self.addCleanup(store.close)
        call = ModelCall(agent="claude", session_id="s", turn_id="t", id="c1", model="m", start_ns=now,
                         end_ns=now, complete=True, error=False, stop_reason=None,
                         tokens=Tokens(input=3, output=2), cost_nano_usd=1_500_000_000)
        turn = Turn(agent="claude", session_id="s", id="t", origin="human", start_ns=now, end_ns=now,
                    outcome="completed")
        store.record([(Path("made-up.jsonl"), (1, 1), [call, turn])], now)
        today = watch.today_usage(state, now_ns=now)
        self.assertEqual(today["agents"]["claude"]["tokens"], 5)
        text = watch.render({"sessions": [], "today": today, "problems": []}, source="standalone", now_ms=NOW)
        self.assertIn("saved usage", text)
        self.assertIn("known $1.50", text)

    def test_once_uses_feed_then_poll(self):
        out = io.StringIO()
        self.sessions = [Session("claude", "s", "working", "native", cwd="/work/api")]
        self.start()
        self.assertEqual(watch.once(out, path=self.path, now_ms=NOW, poll=lambda: SNAPSHOT), 0)
        self.assertIn("working", out.getvalue())
        self.assertIn("feed", out.getvalue())
        self.feed.stop()
        out = io.StringIO()
        code = watch.once(out, path=self.path, now_ms=NOW, poll=lambda: {
            "sessions": [session(state="idle", cwd="/work/notes")], "today": None, "problems": [],
        })
        self.assertEqual(code, 0)
        self.assertIn("standalone", out.getvalue())
        self.assertIn("idle", out.getvalue())

    def test_once_prints_every_session_and_reports_problems(self):
        sessions = [session(session_id=str(n), cwd=f"/work/project-{n:02d}", state="idle") for n in range(30)]
        long_project = "p" * 120
        out = io.StringIO()
        code = watch.once(
            out,
            path=self.path,
            now_ms=NOW,
            poll=lambda: {
                "sessions": sessions + [session(session_id="long", cwd="/work/" + long_project, state="working")],
                "today": None,
                "problems": ["cannot read grok sessions"],
            },
        )
        self.assertEqual(code, 1)
        text = out.getvalue()
        self.assertIn("project-29", text)
        self.assertIn(long_project, text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("more", text)

    def test_feed_update_redraws_before_refresh(self):
        master, slave, stdin, Tty = self.tty_pair()
        out = Tty()
        self.sessions = [Session("claude", "s", "idle", "native", cwd="/work/notes")]
        self.start()

        def later():
            deadline = time.monotonic() + 2
            while "idle" not in out.getvalue() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.sessions = [Session("claude", "s", "blocked", "native", "permission", 1000, 1, "/work/website")]
            (self.files / "change.json").write_text("{}")
            deadline = time.monotonic() + 2
            while "blocked (permission)" not in out.getvalue() and time.monotonic() < deadline:
                time.sleep(0.05)
            os.write(master, b"q")

        threading.Thread(target=later, daemon=True).start()
        began = time.monotonic()
        code = watch.run(stdin=stdin, stdout=out, stderr=io.StringIO(), poll=lambda: SNAPSHOT,
                         path=self.path, refresh=5, now_ms=NOW)
        self.assertEqual(code, 0)
        self.assertLess(time.monotonic() - began, 4)
        self.assertIn("blocked (permission)", out.getvalue())


def modes(terminal):
    """How a terminal is set up. macOS itself turns PENDIN on and off there, which says that input waits to be read again."""
    found = termios.tcgetattr(terminal)
    if sys.platform == "darwin":
        found[3] &= ~0x20000000
    return found


class Terminal(Timed):
    def test_interactive_mode_needs_a_terminal(self):
        err = io.StringIO()
        code = watch.run(stdout=io.StringIO(), stderr=err, poll=lambda: SNAPSHOT)
        self.assertEqual(code, 1)
        self.assertIn("terminal", err.getvalue())
        self.assertIn("--once", err.getvalue())

    def test_once_when_redirected(self):
        out, err = io.StringIO(), io.StringIO()
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        isolated = dict.fromkeys(
            ("CLAUDE_CONFIG_DIR", "HOME", "GROK_HOME", "CODEX_HOME", "COPILOT_HOME", "GEMINI_CLI_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"),
            empty.name,
        )
        with mock.patch.dict(os.environ, isolated):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["watch", "--once"])
        self.assertEqual(code, 0)
        self.assertTrue(out.getvalue())
        self.assertNotIn("\x1b", out.getvalue())

    def test_cli_import_does_not_load_unix_terminal_modules(self):
        self.assertNotIn("watch", cli.__dict__)

    def test_screen_is_restored_on_quit_interrupt_and_term(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        stdin = os.fdopen(slave, "r", buffering=1)
        self.addCleanup(stdin.close)
        before = modes(slave)
        previous_term = signal.getsignal(signal.SIGTERM)

        class Tty(io.StringIO):
            def isatty(self):
                return True

            def fileno(self):
                return slave

        out = Tty()

        def press():
            time.sleep(0.2)
            os.write(master, b"q")

        threading.Thread(target=press, daemon=True).start()
        code = watch.run(stdin=stdin, stdout=out, stderr=io.StringIO(), poll=lambda: SNAPSHOT,
                         path=self._missing(), refresh=0.2, now_ms=NOW)
        self.assertEqual(code, 0)
        self.assertIn(watch.ALT_ON, out.getvalue())
        self.assertIn(watch.ALT_OFF, out.getvalue())
        self.assertIn(watch.SHOW, out.getvalue())
        self.assertEqual(modes(slave), before)
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous_term)

        out = Tty()

        def boom():
            raise KeyboardInterrupt

        code = watch.run(stdin=stdin, stdout=out, stderr=io.StringIO(), poll=boom,
                         path=self._missing(), refresh=0.2)
        self.assertEqual(code, 0)
        self.assertIn(watch.ALT_OFF, out.getvalue())
        self.assertEqual(modes(slave), before)

        out = Tty()

        def fail():
            raise RuntimeError("broken")

        with self.assertRaisesRegex(RuntimeError, "broken"):
            watch.run(stdin=stdin, stdout=out, stderr=io.StringIO(), poll=fail,
                      path=self._missing(), refresh=0.2)
        self.assertIn(watch.ALT_OFF, out.getvalue())
        self.assertEqual(modes(slave), before)

        out = Tty()

        def terminate():
            time.sleep(0.2)
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=terminate, daemon=True).start()
        code = watch.run(stdin=stdin, stdout=out, stderr=io.StringIO(), poll=lambda: SNAPSHOT,
                         path=self._missing(), refresh=0.2, now_ms=NOW)
        self.assertEqual(code, 0)
        self.assertIn(watch.ALT_OFF, out.getvalue())
        self.assertEqual(modes(slave), before)
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous_term)

    def _stop_during_update(self, number, target):
        """Run the dashboard and raise the signal inside the given call to Watcher.update."""
        master, slave, stdin, Tty = self.tty_pair()
        before = modes(slave)
        previous = signal.getsignal(number)
        out = Tty()
        update = watch.Watcher.update
        calls = []

        def signalled(watcher, *args, **kwargs):
            calls.append(kwargs)
            result = update(watcher, *args, **kwargs)
            if len(calls) == target:
                signal.raise_signal(number)
            return result

        # No key arrives, so each read returns at once and the loop goes on to update.
        with mock.patch.object(watch.Watcher, "update", signalled), \
                mock.patch.object(watch, "_read_key", return_value=None):
            code = watch.run(stdin=stdin, stdout=out, stderr=io.StringIO(), poll=lambda: SNAPSHOT,
                             path=self._missing(), refresh=0.2, now_ms=NOW)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), target)
        self.assertEqual(calls[0], {"wait_for_feed": True})
        self.assertIn(watch.ALT_ON, out.getvalue())
        self.assertIn(watch.ALT_OFF, out.getvalue())
        self.assertIn(watch.SHOW, out.getvalue())
        self.assertEqual(modes(slave), before)
        self.assertEqual(signal.getsignal(number), previous)

    def test_stop_signal_during_first_update_returns_zero(self):
        for number in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=number):
                self._stop_during_update(number, 1)

    def test_stop_signal_during_later_update_returns_zero(self):
        for number in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=number):
                self._stop_during_update(number, 2)

    def test_restore_runs_if_close_fails(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        stdin = os.fdopen(slave, "r", buffering=1)
        self.addCleanup(stdin.close)

        class Tty(io.StringIO):
            def isatty(self):
                return True

            def fileno(self):
                return slave

        out = Tty()

        def press():
            time.sleep(0.2)
            os.write(master, b"q")

        threading.Thread(target=press, daemon=True).start()
        with mock.patch.object(watch.Watcher, "close", side_effect=RuntimeError("close failed")):
            with self.assertRaisesRegex(RuntimeError, "close failed"):
                watch.run(stdin=stdin, stdout=out, stderr=io.StringIO(), poll=lambda: SNAPSHOT,
                          path=self._missing(), refresh=0.2, now_ms=NOW)
        self.assertIn(watch.ALT_OFF, out.getvalue())

    def _missing(self):
        return Path("/no/such/stintd-watch.sock")

    def test_refresh_must_be_positive_and_finite(self):
        for value in ("0", "nan", "inf", "-inf"):
            err = io.StringIO()
            with self.subTest(value=value), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                cli.main(["watch", f"--refresh={value}"])
            self.assertIn("finite number from 0.1 to 3600 seconds", err.getvalue())
        for value in ("0.05", "3600.1", "1e300"):
            err = io.StringIO()
            with self.subTest(value=value), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                cli.main(["watch", f"--refresh={value}"])
            self.assertIn("0.1 to 3600", err.getvalue())
        self.assertEqual(cli.refresh_seconds("0.1"), 0.1)
        self.assertEqual(cli.refresh_seconds("3600"), 3600.0)

    def test_read_key_error_does_not_spin(self):
        began = time.monotonic()
        fake = type("S", (), {"fileno": lambda self: 0, "isatty": lambda self: True})()
        with mock.patch("stintd.watch.select.select", side_effect=OSError("bad")):
            self.assertIsNone(watch._read_key(fake, 0.1))
        self.assertGreaterEqual(time.monotonic() - began, 0.09)

    def test_stdin_eof_does_not_quit(self):
        master, slave, stdin, Tty = self.tty_pair()
        out = Tty()
        ended = []

        def stop():
            time.sleep(0.4)
            ended.append(time.monotonic())
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=stop, daemon=True).start()
        began = time.monotonic()
        with open(os.devnull) as empty:
            code = watch.run(stdin=empty, stdout=out, stderr=io.StringIO(), poll=lambda: SNAPSHOT,
                             path=self._missing(), refresh=0.2, now_ms=NOW)
        self.assertEqual(code, 0)
        self.assertGreaterEqual(time.monotonic() - began, 0.3)
        self.assertTrue(ended)

    def test_resize_and_sigterm_wake_before_refresh(self):
        master, slave, stdin, Tty = self.tty_pair()
        out = Tty()
        sizes = [(80, 24)]

        def size(_stdout, fallback=(80, 24)):
            return sizes[0]

        def later():
            time.sleep(0.3)
            sizes[0] = (40, 12)
            os.kill(os.getpid(), signal.SIGWINCH)
            time.sleep(0.4)
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=later, daemon=True).start()
        began = time.monotonic()
        with mock.patch("stintd.watch.terminal_size", side_effect=size):
            code = watch.run(stdin=stdin, stdout=out, stderr=io.StringIO(), poll=lambda: SNAPSHOT,
                             path=self._missing(), refresh=30, now_ms=NOW)
        self.assertEqual(code, 0)
        self.assertLess(time.monotonic() - began, 3)
        self.assertIn("blocked (permission)", out.getvalue())
        self.assertIn("!blocked (permission)", out.getvalue())

    def test_sigtstp_restores_and_reenters(self):
        master, slave, stdin, Tty = self.tty_pair()
        out = Tty()
        killed = []
        real_kill = os.kill

        def kill(pid, sig):
            if sig == signal.SIGTSTP and signal.getsignal(signal.SIGTSTP) == signal.SIG_DFL:
                killed.append(sig)
                return None
            return real_kill(pid, sig)

        def later():
            time.sleep(0.3)
            real_kill(os.getpid(), signal.SIGTSTP)
            time.sleep(0.3)
            os.write(master, b"q")

        threading.Thread(target=later, daemon=True).start()
        with mock.patch("stintd.watch.os.kill", side_effect=kill):
            code = watch.run(stdin=stdin, stdout=out, stderr=io.StringIO(), poll=lambda: SNAPSHOT,
                             path=self._missing(), refresh=0.2, now_ms=NOW)
        self.assertEqual(code, 0)
        self.assertIn(signal.SIGTSTP, killed)
        self.assertGreaterEqual(out.getvalue().count(watch.ALT_OFF), 2)
        self.assertGreaterEqual(out.getvalue().count(watch.ALT_ON), 2)


if __name__ == "__main__":
    unittest.main()
