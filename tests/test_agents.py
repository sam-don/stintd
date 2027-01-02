"""Antigravity and Grok, with made-up sessions written the way they write them."""

import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import cli, platforms, service
from stintd.antigravity import Antigravity
from stintd.claude_transcript import Claude
from stintd.events import Tokens
from stintd.grok import Grok
from stintd.otlp import span
from stintd.pricing import cost_nano_usd, use as use_prices
from stintd.settings import Settings
from stintd.sources import source_for
from stintd.store import SECOND, Store
from stintd.sync import Collector
from stintd.transcript import parse_time
from stintd.wire import fields
from watching import check_watched, rounds

DAY = "2026-12-20T10:"
BASE = parse_time(f"{DAY}00:00Z")
MS = 1_000_000


def number(value):
    out = b""
    while value > 127:
        out, value = out + bytes([value & 127 | 128]), value >> 7
    return out + bytes([value])


def proto(**parts):
    """f1=3 is a number, f2=b"" is bytes, and a list repeats the field."""
    out = b""
    for name, values in parts.items():
        for value in values if isinstance(values, list) else [values]:
            key = int(name[1:]) << 3
            if isinstance(value, int):
                out += number(key) + number(value)
            else:
                out += number(key | 2) + number(len(value)) + value
    return out


def files_under(root):
    return sorted(str(p) for p in Path(root).rglob("*"))


class AgyHome:
    def __init__(self, root):
        self.root, self.source = Path(root), Antigravity(root)

    def log(self, conversation):
        return self.source.root / conversation / ".system_generated" / "logs" / "transcript.jsonl"

    def add(self, conversation, index, kind, at, **extra):
        """Add a step that started at `at` seconds. The transcript drops the fraction."""
        row = {"step_index": index, "source": "MODEL", "type": kind, "status": "DONE",
               "created_at": f"{DAY}{int(at) // 60:02}:{int(at) % 60:02}Z", **extra}
        path = self.log(conversation)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(row) + "\n")

    def ask(self, conversation, index, at, text="SECRET question"):
        self.add(conversation, index, "USER_INPUT", at, source="USER_EXPLICIT", content=text)

    def model(self, conversation, index, at, tools=(), tokens=(10, 100, 5), **extra):
        self.add(conversation, index, "PLANNER_RESPONSE", at, **{
            "model": "gemini-4-neon-high", "input_tokens": tokens[0], "cache_read_tokens": tokens[1],
            "output_tokens": tokens[2], "content": "SECRET reply",
            "tool_calls": [{"name": t, "args": {"x": "SECRET"}} for t in tools], **extra})

    def exact(self, conversation, times):
        """Write {step: (start, end)} in seconds to the database."""
        path = self.root / "conversations" / f"{conversation}.db"
        path.parent.mkdir(exist_ok=True)

        def stamp(at):
            nanos = BASE + round(at * 1000) * MS
            return proto(f1=nanos // SECOND, f2=nanos % SECOND)

        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("CREATE TABLE IF NOT EXISTS steps (idx integer PRIMARY KEY, metadata blob)")
            for index, (start, end) in times.items():
                data = proto(f1=stamp(start), **({} if end is None else {"f8": stamp(end)}))
                db.execute("INSERT OR REPLACE INTO steps VALUES (?, ?)", (index, data))


class GrokHome:
    def __init__(self, root):
        self.source, self.root = Grok(root), Path(root) / "agent-host" / "sessions"

    def save(self, session, turns, messages=(), archived=(), usage=()):
        """turns: (id, start ms, [(tool id, start ms, end ms)]), or None if no model answered."""
        folder, blobs = self.root / session, {}
        folder.mkdir(parents=True, exist_ok=True)

        def put(data):
            digest = hashlib.sha256(data).digest()
            blobs[digest.hex()] = data
            return digest

        built = []
        for turn_id, start, tools in turns:
            asked = put(proto(f1=b"SECRET", f25=BASE // MS + start, f26=BASE // MS + start))
            steps = [] if tools is None else [put(proto(f1=proto(f1=b"SECRET", f2=BASE // MS + start + 1)))]
            for tool_id, began, ended in tools or ():
                tool = proto(f8=b"SECRET", f57=tool_id.encode(), f59=BASE // MS + began,
                             **({"f60": BASE // MS + ended} if ended is not None else {}))
                steps.append(put(proto(f2=tool)))
            built.append(put(proto(f1=proto(f1=asked, f2=steps, f3=turn_id.encode()))))
        names = [put(json.dumps(m).encode()) for m in messages]
        old = [put(proto(f1=[put(json.dumps(m).encode()) for m in archived]))] if archived else []
        root = put(proto(f1=names, f8=built, f13=old)).hex()
        with closing(sqlite3.connect(folder / "session.sqlite")) as db, db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("CREATE TABLE IF NOT EXISTS ItemTable (key TEXT PRIMARY KEY, value)")
            db.execute("CREATE TABLE IF NOT EXISTS cursorDiskKV (key TEXT PRIMARY KEY, value)")
            db.executemany("INSERT OR REPLACE INTO cursorDiskKV VALUES (?, ?)",
                           [(f"agentKv:blob:{k}", v) for k, v in blobs.items()])
            db.execute("INSERT OR REPLACE INTO ItemTable VALUES ('agentHost:sessionManifest', ?)",
                       (json.dumps({"latestRootBlobIdHex": root}),))
        self.usage(session, usage)
        return folder

    def usage(self, session, usage):
        """usage: (turn id, end second, model calls, input, cached, output)."""
        rows = [{"turnId": i, "endedAt": f"{DAY}{end // 60:02}:{end % 60:02}.5Z",
                 "modelUsage": {"grok-4.7": {"modelCalls": n, "inputTokens": new, "cachedReadTokens": cached,
                                             "outputTokens": out, "reasoningTokens": 1}} if n else {}}
                for i, end, n, new, cached, out in usage]
        path = self.root / session / "usage.json"
        path.with_suffix(".new").write_text(json.dumps({"turns": rows}))
        os.replace(path.with_suffix(".new"), path)


def used(tool_id, name):
    return {"role": "assistant", "content": [{"type": "tool-call", "toolCallId": tool_id, "toolName": name, "args": "SECRET"}]}


def answered(tool_id, name, failed=False):
    return {"role": "tool", "content": [{"type": "tool-result", "toolCallId": tool_id, "toolName": name, "result": "SECRET"}],
            "providerOptions": {"cursor": {"highLevelToolCallResult": {"isError": failed}}}}


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.agy, self.grok = AgyHome(self.temp / "agy"), GrokHome(self.temp / "grok")


class AntigravityCase(Case):
    def conversation(self):
        self.agy.ask("main", 0, 0.4)
        self.agy.model("main", 1, 1.2, ["run_command", "read_file"])
        self.agy.add("main", 2, "GENERIC", 5.1, content="SECRET")
        self.agy.add("main", 3, "GENERIC", 5.2, status="ERROR", error="SECRET")
        self.agy.model("main", 4, 9.0)

    def read(self, name="main"):
        return self.agy.source.read(self.agy.log(name))

    def test_exact_times_come_from_the_database(self):
        self.conversation()
        self.agy.exact("main", {0: (0.4, 0.4), 1: (1.2, 5.0), 2: (5.1, 8.5), 3: (5.2, 6.0), 4: (9.0, 12.25)})
        out = self.read()
        ms = lambda event: ((event.start_ns - BASE) // MS, (event.end_ns - BASE) // MS)
        self.assertEqual([ms(t) for t in out.turns], [(400, 12250)])
        self.assertEqual([ms(c) for c in out.model_calls], [(1200, 5000), (9000, 12250)])
        self.assertEqual([(t.name, ms(t), t.error) for t in out.tool_calls],
                         [("run_command", (5100, 8500), False), ("read_file", (5200, 6000), True)])
        self.assertEqual({t.model_call_id for t in out.tool_calls}, {"main/1"})
        self.assertEqual((out.turns[0].outcome, out.turns[0].origin), ("completed", "human"))
        self.assertEqual(out.model_calls[0].tokens, Tokens(input=10, cache_read=100, output=5, reasoning=None))
        self.assertEqual(out.model_calls[0].cost_nano_usd, 10 * 3000 + 100 * 150 + 5 * 15000)

    def test_without_the_database_a_step_ends_when_the_next_begins(self):
        self.conversation()
        out = self.read()
        self.assertEqual([(c.end_ns - BASE) // SECOND for c in out.model_calls], [5, 9])
        self.assertEqual([c.complete for c in out.model_calls], [True, False])
        self.assertEqual([(t.end_ns - BASE) // SECOND for t in out.tool_calls], [9, 9])

    def test_a_command_left_running_ends_when_the_model_carries_on(self):
        self.agy.ask("main", 0, 0)
        self.agy.model("main", 1, 1, ["run_command"])
        self.agy.add("main", 2, "GENERIC", 3, status="RUNNING")
        self.assertIsNone(self.read().tool_calls[0].end_ns)
        self.agy.model("main", 3, 6)
        self.agy.exact("main", {2: (3, 5000), 3: (6, 7)})
        self.assertEqual((self.read().tool_calls[0].end_ns - BASE) // SECOND, 6)

    def test_outcomes(self):
        self.agy.ask("main", 0, 0)
        self.agy.model("main", 1, 1, status="CANCELED")
        self.agy.ask("main", 2, 5)
        self.agy.model("main", 3, 6, ["read_file"])
        self.agy.add("main", 4, "GENERIC", 7)
        self.agy.ask("main", 5, 10)
        self.agy.model("main", 6, 11)
        self.agy.ask("main", 7, 20)
        self.assertEqual([t.outcome for t in self.read().turns], ["interrupted", "interrupted", "completed", None])

    def test_a_summary_is_a_model_call_without_a_model(self):
        self.conversation()
        self.agy.add("main", 5, "CHECKPOINT", 13, input_tokens=7, cache_read_tokens=0, output_tokens=3)
        call = self.read().model_calls[-1]
        self.assertEqual((call.model, call.tokens.total, call.cost_nano_usd), (None, 10, None))
        self.assertEqual(self.read().turns[0].outcome, "completed")

    def test_a_subagent_belongs_to_the_turn_that_launched_it(self):
        self.conversation()
        self.agy.ask("main", 5, 20)
        self.agy.model("main", 6, 21, ["invoke_subagent"])
        self.agy.add("main", 7, "GENERIC", 22)
        self.agy.ask("main", 8, 40)
        self.agy.add("child", 0, "SYSTEM_MESSAGE", 22)
        self.agy.model("child", 1, 23)
        follower = self.agy.source.follow(self.agy.log("child"))
        self.assertIsNone(follower.update().subagent)
        for parent, child, step in (("main", "child", 7), ("child", "grandchild", 1)):
            path = self.agy.source.root / parent / ".system_generated" / "subagents" / f"{child}.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"spawnStepIndex": step, "subagentDescriptor": {"typeName": "research", "role": "SECRET"}}))
        self.agy.add("grandchild", 0, "SYSTEM_MESSAGE", 24)
        self.agy.model("grandchild", 1, 25)
        for transcript, launched_by in ((follower.update(), "main/7"), (self.read("grandchild"), "child/1")):
            call = transcript.model_calls[0]
            self.assertEqual((call.session_id, call.turn_id, call.parent_tool_id, call.subagent_name),
                             ("main", "main/5", launched_by, "research"))
            self.assertEqual(transcript.turns, [])

    def test_a_loop_of_parents_ends(self):
        for parent, child in (("a", "b"), ("b", "a")):
            self.agy.model(parent, 1, 1)
            path = self.agy.source.root / parent / ".system_generated" / "subagents" / f"{child}.json"
            path.parent.mkdir()
            path.write_text('{"spawnStepIndex": 1}')
        self.assertEqual(len(self.read("a").model_calls), 1)

    def test_odd_lines_and_databases_are_survived(self):
        self.conversation()
        with self.agy.log("main").open("a") as handle:
            handle.write('[]\nnot json\n{"step_index": "x"}\n{"step_index": 9, "type": 5, "tool_calls": 3}\n')
            handle.write('{"step_index": 10, "type": "PLANNER_RESPONSE", "tool_calls": 3, "output_tokens": -1}\n{"half')
        (self.agy.root / "conversations").mkdir()
        (self.agy.root / "conversations" / "main.db").write_bytes(b"not a database, but long enough to look at")
        out = self.read()
        self.assertEqual((out.bad_lines, len(out.model_calls)), (3, 3))


class GrokCase(Case):
    def session(self):
        return self.grok.save(
            "s1",
            [("t1", 1000, [("a", 2000, 3000), ("b", 2000, 2500)]), ("t2", 60_000, [("c", 61_000, 62_000)]),
             ("t3", 90_000, [])],
            messages=[used("b", "Shell"), answered("b", "Shell", failed=True), used("c", "Grep")],
            archived=[used("a", "Read"), answered("a", "Read")],
            usage=[("t1", 10, 3, 1000, 900, 50), ("undone", 30, 1, 200_000, 0, 1), ("summary", 31, 0, 0, 0, 0)],
        )

    def test_a_session(self):
        out = self.grok.source.read(self.session())
        turns = {t.id: t for t in out.turns}
        self.assertEqual({i: (t.outcome, t.origin) for i, t in turns.items()}, {
            "t1": ("completed", "human"), "t2": ("interrupted", "human"), "t3": (None, "human"),
            "undone": ("completed", "unknown"),
        })
        self.assertEqual((turns["t1"].start_ns - BASE, turns["t1"].end_ns - BASE), (SECOND, 10_500 * MS))
        self.assertEqual(turns["t2"].end_ns - BASE, 62 * SECOND)
        first, cut_off, undone = out.model_calls
        self.assertEqual((cut_off.turn_id, cut_off.model, cut_off.tokens, cut_off.complete), ("t2", None, None, True))
        self.assertEqual((first.calls, first.tokens), (3, Tokens(input=100, cache_read=900, output=50, reasoning=1)))
        self.assertEqual(first.cost_nano_usd, 100 * 2000 + 900 * 500 + 50 * 6000)
        self.assertEqual(undone.cost_nano_usd, 200_000 * 4000 + 12000)
        self.assertEqual({t.id: (t.name, t.error) for t in out.tool_calls},
                         {"a": ("Read", False), "b": ("Shell", True), "c": ("Grep", False)})
        self.assertEqual({t.model_call_id for t in out.tool_calls}, {None})
        spans = [span(e) for e in out.events()]
        turn_span = next(s for s in spans if s["name"] == "invoke_agent grok")
        tool_span = next(s for s in spans if s["name"] == "execute_tool Read")
        self.assertEqual(tool_span["parentSpanId"], turn_span["spanId"])

    def test_a_turn_that_was_cut_off_ends_with_unknown_tokens(self):
        turns = [("t1", 1000, [("a", 2000, 3000), ("b", 2500, None)])]
        for prefix, outcome in (("unfinished", "interrupted"), ("failed", "error")):
            with self.subTest(prefix):
                folder = self.grok.save(prefix, turns, usage=[(f"{prefix}:t1", 10, 0, 0, 0, 0)])
                out = self.grok.source.read(folder)
                self.assertEqual([(t.id, t.outcome, t.origin, t.end_ns - BASE) for t in out.turns],
                                 [("t1", outcome, "human", 10_500 * MS)])
                self.assertEqual([(c.id, c.tokens, c.cost_nano_usd, c.error, c.client, c.output) for c in out.model_calls],
                                 [("t1/unknown", None, None, outcome == "error", "cli", "SECRET")])
                self.assertEqual([(t.id, t.end_ns - BASE) for t in out.tool_calls],
                                 [("a", 3000 * MS), ("b", 10_500 * MS)])

    def test_a_cut_off_turn_is_saved_once_without_waiting_for_another(self):
        store = Store(self.temp / "state.db", "host", 0)
        self.addCleanup(store.close)
        collector = Collector(store, [self.grok.source])
        first = ("t1", 1000, [("a", 2000, 3000), ("b", 2500, None)])
        cut = ("unfinished:t1", 10, 0, 0, 0, 0)
        folder = self.grok.save("s1", [first], usage=[cut])
        self.assertEqual(collector.collect(BASE + 60 * SECOND), (4, []))
        self.assertIn("t1", collector.followers[folder][0].saved)
        self.assertEqual({(c.name, c.labels.get("outcome")) for c in store.counters()}, {("stintd.turns", "interrupted")})
        self.grok.save("s1", [first, ("t2", 70_000, [])], usage=[cut, ("t2", 80, 1, 100, 20, 7)])
        self.assertEqual(collector.collect(BASE + 120 * SECOND), (2, []))

    def test_tokens_that_grok_adds_later_are_not_also_unknown(self):
        for usage in (
            [("unfinished:t1", 10, 0, 0, 0, 0), ("usage:t1", 10, 1, 100, 20, 7), ("t2", 70, 1, 100, 20, 7)],
            [("usage:t1", 10, 1, 100, 20, 7), ("unfinished:t1", 10, 0, 0, 0, 0), ("t2", 70, 1, 100, 20, 7)],
        ):
            with self.subTest(first=usage[0][0]):
                folder = self.grok.save("s1", [("t1", 1000, []), ("t2", 60_000, [])], usage=usage)
                out = self.grok.source.read(folder)
                self.assertEqual([(t.id, t.outcome, t.origin) for t in out.turns],
                                 [("t1", "interrupted", "human"), ("t2", "completed", "human")])
                self.assertEqual([(c.id, c.turn_id, c.start_ns - BASE, c.tokens.output, c.output) for c in out.model_calls],
                                 [("t1/grok-4.7", "t1", SECOND, 7, "SECRET"), ("t2/grok-4.7", "t2", 60 * SECOND, 7, "SECRET")])
        # When usage: arrives during the settle window, t1/unknown is never saved.
        store = Store(self.temp / "late.db", "host", 0)
        self.addCleanup(store.close)
        collector = Collector(store, [self.grok.source])
        late = self.grok.save("s2", [("t1", 1000, [])], usage=[("unfinished:t1", 10, 0, 0, 0, 0)])
        self.assertEqual(collector.collect(BASE + 15 * SECOND, [late]), (0, []))
        self.grok.usage("s2", [("unfinished:t1", 10, 0, 0, 0, 0), ("usage:t1", 10, 1, 100, 20, 7)])
        self.assertEqual(collector.collect(BASE + 20 * SECOND, [late]), (1, []))
        self.assertEqual(collector.collect(BASE + 60 * SECOND, [late]), (1, []))
        self.assertEqual(sorted(store.db.execute("SELECT type, id FROM seen")),
                         [("model_call", "t1/grok-4.7"), ("turn", "t1")])
        # A completed entry beats an unfinished one, and failed with tokens marks the call as an error.
        mixed = self.grok.save("s3", [("t1", 1000, []), ("t2", 2000, [])], usage=[
            ("t1", 10, 1, 100, 20, 7), ("unfinished:t1", 10, 0, 0, 0, 0), ("failed:t2", 20, 1, 100, 20, 5)])
        out = self.grok.source.read(mixed)
        self.assertEqual([(t.id, t.outcome) for t in out.turns], [("t1", "completed"), ("t2", "error")])
        self.assertEqual([(c.id, c.error) for c in out.model_calls], [("t1/grok-4.7", False), ("t2/grok-4.7", True)])
        # A usage: entry without a database still ends cleanly.
        solo = self.grok.save("s4", [], usage=[("usage:t1", 10, 1, 100, 20, 7)])
        (solo / "session.sqlite").unlink()
        out = self.grok.source.read(solo)
        self.assertEqual([(t.id, t.outcome, t.origin) for t in out.turns], [("t1", "interrupted", "unknown")])
        self.assertEqual([(c.id, c.turn_id, c.tokens.output) for c in out.model_calls], [("t1/grok-4.7", "t1", 7)])

    def test_a_turn_that_failed_before_an_answer_used_nothing(self):
        folder = self.grok.save("s1", [("t1", 1000, None)], usage=[("failed:t1", 10, 0, 0, 0, 0)])
        out = self.grok.source.read(folder)
        self.assertEqual(([t.outcome for t in out.turns], out.model_calls), (["error"], []))

    def test_usage_says_which_turns_are_missing(self):
        self.grok.save("s1", [("t1", 1000, [])], usage=[("unfinished:t1", 10, 0, 0, 0, 0)])
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("stintd.cli.configured_sources", return_value=[self.grok.source]), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main(["usage"]), 0)
        self.assertIn("1 turns that were cut off in the Grok CLI are not included", err.getvalue())
        self.assertNotIn("app", err.getvalue())

    def test_only_usage_or_only_a_database(self):
        folder = self.session()
        (folder / "usage.json").unlink()
        self.assertEqual([(c.turn_id, c.tokens) for c in self.grok.source.read(folder).model_calls], [("t1", None), ("t2", None)])
        self.session()
        (folder / "session.sqlite").unlink()
        self.assertEqual(len(self.grok.source.read(folder).model_calls), 2)
        self.assertEqual(self.grok.source.find(), [folder])

    def test_damage_is_reported_and_does_not_stop_the_others(self):
        folder = self.session()
        self.grok.save("s2", [("t9", 1000, [])], usage=[("t9", 10, 1, 5, 0, 5)])
        whole = (folder / "session.sqlite").read_bytes()
        for name, data in (("usage.json", b"{"), ("session.sqlite", b"x" * 5000), ("session.sqlite", whole[:9000])):
            with self.subTest(name=name, size=len(data)):
                before = (folder / name).read_bytes()
                (folder / name).write_bytes(data)
                store = Store(self.temp / f"{len(data)}.db", "host", 0)
                new, problems = Collector(store, [self.grok.source]).collect(BASE + 3600 * SECOND)
                store.close()
                self.assertEqual((new, len(problems)), (2, 1))
                self.assertNotIn("SECRET", problems[0])
                (folder / name).write_bytes(before)


class Everything(Case):
    def test_reading_writes_nothing_beside_the_agents_files(self):
        AntigravityCase.conversation(self)
        self.agy.exact("main", {1: (1, 2)})
        GrokCase.session(self)
        before = files_under(self.temp)
        for source in (self.agy.source, self.grok.source):
            for path in source.find():
                source.read(path)
        self.assertEqual(files_under(self.temp), before)

    def test_new_data_in_an_open_database_is_seen(self):
        folder = GrokCase.session(self)
        with closing(sqlite3.connect(folder / "session.sqlite")) as held:
            held.execute("SELECT * FROM ItemTable").fetchall()
            self.grok.save("s1", [("t1", 1000, []), ("new", 95_000, [])])
            self.assertTrue((folder / "session.sqlite-wal").stat().st_size)
            self.assertEqual([t.id for t in self.grok.source.read(folder).turns], ["t1", "new"])

    def test_no_content_is_kept(self):
        AntigravityCase.conversation(self)
        GrokCase.session(self)
        for source in (self.agy.source, self.grok.source):
            for path in source.find():
                follower = source.follow(path)
                out = follower.update()
                self.assertNotIn("SECRET", repr(out) + repr(vars(follower)))

    def test_the_source_is_chosen_from_the_path(self):
        AntigravityCase.conversation(self)
        folder = GrokCase.session(self)
        self.assertEqual(source_for(self.agy.log("main"))[0].root, self.agy.source.root)
        for path in (folder, folder / "usage.json", folder / "session.sqlite"):
            self.assertEqual((source_for(path)[0].agent, source_for(path)[1]), ("grok", folder))
        self.assertEqual(source_for("/x/y.jsonl")[0].agent, "claude")

    def test_step_by_step_gives_the_same_as_at_once(self):
        """The service forgets what it saved, which must not change anything."""
        sources = [self.agy.source, self.grok.source]
        steps = Store(self.temp / "steps.db", "host", 0)
        self.addCleanup(steps.close)
        collector = Collector(steps, sources)
        actions = [
            lambda: self.agy.ask("main", 0, 0), lambda: self.agy.model("main", 1, 1, ["a", "b"]),
            lambda: self.agy.add("main", 2, "GENERIC", 3), lambda: self.agy.add("main", 3, "GENERIC", 4),
            lambda: self.agy.add("main", 4, "SYSTEM_MESSAGE", 5), lambda: self.agy.model("main", 5, 6),
            lambda: self.agy.ask("main", 6, 8), lambda: self.agy.model("main", 7, 9),
            lambda: self.agy.exact("main", {i: (s, s + 0.5) for i, s in enumerate((0, 1, 3, 4, 5, 6, 8, 9))}),
        ]
        for i in range(1, 5):
            turns = [(f"t{n}", n * 10_000, [(f"x{n}", n * 10_000 + 5, n * 10_000 + 9)]) for n in range(1, i + 1)]
            spent = [(f"t{n}", n * 10 + 5, 2, 100, 50, 10) for n in range(1, i + 1)]
            actions += [lambda t=turns, u=spent: self.grok.save("s1", t, [used(x[2][0][0], "Read") for x in t], usage=u[:-1]),
                        lambda u=spent: self.grok.usage("s1", u)]
        for number_, action in enumerate(actions):
            action()
            collector.collect(BASE + (number_ + 1) * 40 * SECOND)
        end = BASE + 1200 * SECOND
        collector.collect(end)
        once = Store(self.temp / "once.db", "host", 0)
        self.addCleanup(once.close)
        Collector(once, sources).collect(end)
        rows = [sorted(s.db.execute("SELECT * FROM seen")) for s in (steps, once)]
        self.assertEqual(*rows)
        self.assertEqual(len(rows[0]), 2 + 3 + 2 + 4 * 3)
        self.assertEqual(*[{(c.name, *c.labels.values()): c.value for c in s.counters()} for s in (steps, once)])
        self.assertLessEqual(len(collector.followers[self.agy.log("main")][0].steps), 1)

    def test_the_service_notices_each_agent(self):
        AntigravityCase.conversation(self)
        GrokCase.session(self)
        (self.agy.source.root / "main/.system_generated/steps/1").mkdir(parents=True)
        now = [BASE + 3600 * SECOND]
        store, watcher = Store(self.temp / "state.db", "host", 0), platforms.watcher()
        self.addCleanup(store.close)
        self.addCleanup(watcher.close)
        sources = [Claude(self.temp / "not-installed"), self.agy.source, self.grok.source]
        running = service.Service(sources, Settings(self.temp / "settings"), store, watcher, lambda: now[0], [].append)
        running.work()
        check_watched(self, watcher, [self.agy.log("main").parent], [self.agy.source.root / "main/.system_generated/steps"])
        # Agents that are not installed do not make it check often.
        self.assertGreater(running.next_ns(), now[0] + 60 * SECOND)
        self.agy.ask("fresh", 0, 100)
        self.agy.model("fresh", 1, 101)
        self.grok.usage("s1", [("t1", 10, 3, 1000, 900, 50), ("t3", 99, 1, 7, 0, 7)])

        def step():
            running.file_events()
            now[0] = max(now[0], min(running.next_ns(), now[0] + 2 * SECOND))
            running.work()

        def sessions():
            return {session for session, in store.db.execute("SELECT session_id FROM model_calls")}

        rounds(watcher, step, lambda: store.db.execute("SELECT 1 FROM seen WHERE type = 'turn' AND id = 't3'").fetchone()
               and "fresh" in sessions())
        check_watched(self, watcher, [self.agy.log("fresh").parent])


class Prices(unittest.TestCase):
    def setUp(self):
        use_prices(None)
        self.addCleanup(use_prices, None)

    def test_names_dates_and_long_prompts(self):
        million = Tokens(input=1_000_000)
        usd = lambda *a, **k: cost_nano_usd(*a, **k) / 1e9
        for name in ("gemini-4-neon", "gemini-4-neon-high", "gemini-4-neon-xhigh"):
            self.assertEqual(usd(name, million), 3)
        self.assertEqual(usd("gemini-3.8-flash-high", million, at_ns=parse_time("2026-12-31T23:59:59Z")), 0.75)
        self.assertEqual(usd("gemini-3.8-flash-high", million, at_ns=parse_time("2027-01-01T00:00:00Z")), 1.5)
        self.assertEqual(usd("grok-4.7-build", million, calls=6), 2)
        self.assertEqual(usd("grok-4.7", million, calls=5), 4)
        # Antigravity itself shows this one as "Gemini 4 Hydrogen (High)".
        self.assertEqual(usd("gemini-4-hydrogen-tiered-high", million), 1.5)
        self.assertIsNone(cost_nano_usd("gemini-4-argon-high", million))
        # A kind of token without a price makes the whole price unknown.
        self.assertIsNone(cost_nano_usd("grok-4.7", Tokens(cache_write_5m=1)))


class Wire(unittest.TestCase):
    def test_damaged_data_is_refused(self):
        self.assertEqual(fields(proto(f1=300, f2=[b"a", b""])), {1: [300], 2: [b"a", b""]})
        for data in (b"\x80", b"\x0a\x05ab", b"\x0b", b"\x09abc", b"\x08" + b"\xff" * 12):
            with self.subTest(data=data), self.assertRaises(ValueError):
                fields(data)


if __name__ == "__main__":
    unittest.main()
