"""Gemini CLI, with the made-up sessions of make_fixtures.py."""

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import isolated  # noqa: F401
from make_fixtures import (
    G_CHECK, G_DEMO, G_FIND, G_IMPORT, G_MODEL, G_OLD, G_SHORT, G_TEAM, GEMINI, Chat, at, gemini_copy, gemini_events, gemini_id,
    gemini_result, gemini_usage, make_gemini)
from stintd import cli, doctor, gemini_cli, inputs
from stintd.events import Tokens
from stintd.gemini_cli import GeminiCli
from stintd.guard import Guarded
from stintd.otlp import span
from stintd.pricing import cost_nano_usd
from stintd.pricing import use as use_prices
from stintd.sources import default_directory, inner_folder_hint, source_for
from stintd.store import SECOND, Store
from stintd.sync import Collector
from stintd.transcript import parse_time

START = parse_time(at(0))
LATER = START + 3600 * SECOND


class Case(unittest.TestCase):
    def setUp(self):
        use_prices(None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.temp = Path(folder.name)
        self.source = GeminiCli(self.temp / ".gemini")

    def chat(self, number=50, when=0, **about):
        return Chat(self.source.directory, gemini_id(number), when, **about)

    def read(self, *chats, content="full"):
        for one in chats:
            one.write()
        found = self.source.originals([self.source.read(path, content=content) for path in self.source.find()])
        return [event for _, transcript in found for event in transcript.events()]

    def of(self, kind, *chats, content="full"):
        return [event for event in self.read(*chats, content=content) if event.type == kind]

    def outcomes(self, *chats):
        return {turn.id: turn.outcome for turn in self.of("turn", *chats)}

    def store(self, name="state.db"):
        store = Store(self.temp / name, "host", START - SECOND)
        self.addCleanup(store.close)
        return store

    def collect(self, store, now_ns=LATER):
        new, problems = Collector(store, [self.source], origins=lambda _: {}).collect(now_ns)
        self.assertEqual(problems, [])
        return new


def saved(store):
    return {table: sorted(map(repr, store.db.execute(f"SELECT * FROM {table}"))) for table in ("turns", "model_calls", "tool_calls", "seen")}


class Fixtures(Case):
    """The facts a reader would check by hand, apart from expected.jsonl."""

    def setUp(self):
        super().setUp()
        self.source = GeminiCli(GEMINI)
        self.events = self.read()
        self.turns = {e.id: e for e in self.events if e.type == "turn"}
        self.calls = {e.id: e for e in self.events if e.type == "model_call"}
        self.tools = {e.id: e for e in self.events if e.type == "tool_call"}

    def test_matches_the_expected_events(self):
        self.assertEqual(gemini_events(GEMINI).encode(), (GEMINI / "expected.jsonl").read_bytes())
        make_gemini(self.temp)
        files = lambda home: {p.relative_to(home): p.read_bytes() for p in (home / "tmp").rglob("*") if p.is_file()}
        self.assertEqual(files(self.temp), files(GEMINI))

    def test_the_events_command_finds_the_source_from_the_name(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["events", "--content", *map(str, self.source.find())]), 0)
        self.assertEqual(sorted(out.getvalue().splitlines()), sorted((GEMINI / "expected.jsonl").read_text("utf-8").splitlines()))

    def test_turns(self):
        self.assertEqual({i: (t.session_id, t.outcome, t.project) for i, t in self.turns.items()}, {
            "p1": (G_DEMO, "completed", "/work/demo"), "p2": (G_DEMO, "interrupted", "/work/demo"),
            "p3": (G_DEMO, "interrupted", "/work/demo"), "p4": (G_DEMO, "completed", "/work/demo"), "p5": (G_DEMO, None, "/work/demo"),
            "p6": (G_TEAM, None, "/work/api"), "p7": (G_SHORT, "completed", "/work/demo"), "p8": (G_SHORT, None, "/work/demo"),
            "p9": (G_IMPORT, "completed", "/work/demo"), "p10": (G_OLD, "completed", None), "p11": (G_OLD, "completed", None)})
        first = self.turns["p1"]
        # What the user typed, not the file that it stands for.
        self.assertEqual((first.prompt, first.title, first.end_ns - first.start_ns), ("Größe prüfen ✓", "Größe", 12 * SECOND))
        self.assertEqual({(t.origin, t.client) for t in self.turns.values()}, {("human", None)})

    def test_tokens_never_overlap(self):
        # Thoughts are output, and what the search read is input.
        self.assertEqual(self.calls["a1"].tokens, Tokens(1000, 0, 0, 0, 50, 10))
        self.assertEqual(self.calls["a2"].tokens, Tokens(500, 1000, 0, 0, 25, 5))
        # More cached tokens than there were.
        self.assertIsNone(self.calls["a8"].tokens)
        # An answer with nothing in it has no model either, but it used tokens.
        self.assertEqual((self.calls["a7"].model, self.calls["a7"].tokens, self.calls["a7"].cost_nano_usd), (None, Tokens(950), None))

    def test_costs(self):
        # By hand, in nano-dollars: each bucket at its own price.
        self.assertEqual(self.calls["a2"].cost_nano_usd, 500 * 300 + 1000 * 30 + 25 * 2500)
        # A long prompt.
        self.assertEqual(self.calls["a5"].cost_nano_usd, 250_000 * 4000 + 10 * 18_000)
        # Google's page has no price for these.
        self.assertEqual([self.calls[i].cost_nano_usd for i in ("a6", "c3")], [None, None])

    def test_a_conversation_that_was_shortened_is_still_one_turn(self):
        """Gemini CLI writes the request again, with a new id, and the summary as if the user had said it."""
        self.assertFalse([i for i in self.turns if i.startswith("copy") or i in ("shell", "context", "nudge")])
        self.assertEqual([i for i, c in self.calls.items() if c.turn_id == "p4"], ["a5", "a6", "a7", "a8"])
        self.assertEqual(self.turns["p4"].end_ns, START + 58 * SECOND)

    def test_tools(self):
        first, search, failed = (self.tools[i] for i in ("a1/t1", "a2/t2", "a2/t3"))
        self.assertEqual((first.name, first.error, first.model_call_id, first.turn_id), ("run_shell_command", False, "a1", "p1"))
        self.assertEqual((first.input, first.output, first.end_ns - first.start_ns), ('{"command":"ls"}', "one\ntwo", 3 * SECOND))
        self.assertEqual((search.name, search.output, failed.error, failed.output), ("google_web_search", "found", True, "no such file"))
        self.assertEqual((self.tools["a4/t4"].error, self.tools["a9/t7"].end_ns), (True, None))

    def test_calls_start_with_the_request_or_the_result(self):
        self.assertEqual([(self.calls[i].start_ns - START) // SECOND for i in ("a1", "a2", "a3", "a6")], [2, 7, 12, 51])

    def test_a_subagent_belongs_to_the_turn_that_launched_it(self):
        for session, tool, name in ((G_FIND, "b1/t1", "codebase_investigator"), (G_CHECK, "b1/t2", "generalist")):
            for call in (c for i, c in self.calls.items() if i.startswith(session[:8])):
                self.assertEqual((call.session_id, call.turn_id, call.subagent_id, call.subagent_name, call.parent_tool_id, call.complete),
                                 (G_TEAM, "p6", session, name, tool, True))
            used = self.tools[f"{session[:8]}-a/t1"]
            self.assertEqual((used.session_id, used.turn_id, used.model_call_id), (G_TEAM, "p6", f"{session[:8]}-a"))

    def test_content(self):
        for mode in ("metadata_only", "no_tool_content", "full"):
            events = repr(self.read(content=mode))
            # Context, thoughts, summaries, copies, and the request to a subagent.
            self.assertNotIn("SECRET", events)
            self.assertEqual(["Größe prüfen" in events, "Looking." in events, "title='Größe'" in events], [mode != "metadata_only"] * 3)
            self.assertEqual(["no such file" in events, "sleep 9" in events], [mode == "full"] * 2)

    def test_what_is_sent(self):
        def sent(event):
            return {a["key"]: next(iter(a["value"].values())) for a in span(event)["attributes"]}

        self.assertEqual(sent(self.calls["a1"])["gen_ai.response.id"], "a1")
        self.assertEqual(sent(self.tools["a1/t1"])["gen_ai.tool.call.id"], "t1")
        # What the receiver saved has nothing in front of it.
        self.assertEqual(sent(replace(self.tools["a1/t1"], id="t1"))["gen_ai.tool.call.id"], "t1")
        # The ids of other agents can look like this.
        self.assertEqual(sent(replace(self.tools["a1/t1"], agent="opencode"))["gen_ai.tool.call.id"], "a1/t1")
        self.assertEqual({sent(e)["gen_ai.provider.name"] for e in self.events}, {"gcp.gen_ai"})

    def test_the_guard_accepts_all_of_it(self):
        source = Guarded(GeminiCli, GEMINI)
        pairs = source.originals([source.read(path) for path in source.find()])
        self.assertEqual(sorted(map(repr, self.events)), sorted(repr(e) for _, kept in pairs for e in kept.events()))
        self.assertEqual(source.problems, [])


class Copies(Case):
    def test_an_import_keeps_its_copy_when_the_original_is_gone(self):
        make_gemini(self.source.directory)
        for path in self.source.find():
            if G_SHORT[:8] in path.name:
                path.unlink()
        found = {e.id: e for e in self.read() if e.session_id == G_IMPORT}
        self.assertEqual(found.keys(), {"p7", "c1", "p8", "c2", "c2/t1", "p9", "c3"})
        self.assertEqual((found["p7"].start_ns, found["p7"].outcome), (START + 202 * SECOND, "completed"))
        # It was cut off there, but may have gone on in the other session.
        self.assertIsNone(found["p8"].outcome)

    def test_the_original_wins_in_any_order(self):
        make_gemini(self.source.directory)
        transcripts = [self.source.read(path) for path in self.source.find()]
        self.assertEqual([t.session_id for t in transcripts if t.fork], [G_IMPORT])
        for order in (transcripts, transcripts[::-1]):
            found = [e for _, t in self.source.originals(order) for e in t.events()]
            self.assertEqual({e.session_id for e in found if e.id in ("p7", "c1", "c2", "c2/t1")}, {G_SHORT})
            self.assertEqual(len({(e.type, e.id) for e in found}), len(found))

    def test_the_service_counts_a_copy_once(self):
        """The import is only seen after the original was saved."""
        short = self.chat()
        short.ask("p1", 1, "Go")
        short.answer("a1", 2, "Yes.", gemini_usage(10, 0, 1))
        short.write()
        store = self.store()
        self.assertEqual(self.collect(store), 2)
        gemini_copy(short, self.source.directory, gemini_id(51), 100).write()
        self.assertEqual(self.collect(store, LATER + SECOND), 0)


class Reading(Case):
    def test_each_line_as_it_is_written(self):
        """However often a session is looked at, what is saved is the same."""
        make_gemini(self.source.directory)
        # An import is made after the session that it copies.
        imported = next(path for path in self.source.find() if G_IMPORT[:8] in path.name)
        content = imported.read_bytes()
        imported.unlink()
        paths = [path for path in self.source.find() if path.suffix == ".jsonl"]
        for number, path in enumerate([*paths, imported]):
            if path is imported:
                path.write_bytes(content)
            with self.subTest(path=path.name):
                lines = path.read_bytes().splitlines(keepends=True)
                whole, grown = self.store(f"{number}-whole.db"), self.store(f"{number}-grown.db")
                self.collect(whole)
                collector, now = Collector(grown, [self.source], origins=lambda _: {}), START
                path.write_bytes(b"")
                for line in lines:
                    with path.open("ab") as handle:
                        handle.write(line)
                    row = gemini_cli.load(line)
                    now = max(now, parse_time(row.get("timestamp")) if isinstance(row, dict) else 0)
                    self.assertEqual(collector.collect(now + SECOND)[1], [])
                collector.collect(LATER)
                self.assertEqual(saved(grown), saved(whole))

    def test_the_service_counts_each_call_once(self):
        make_gemini(self.source.directory)
        store = self.store()
        self.collect(store)
        self.assertEqual(self.collect(store), 0)
        total = sum(c.value for c in store.counters() if c.name == "stintd.tokens" and c.labels["type"] != "reasoning")
        self.assertEqual(total, sum(e.tokens.total for e in self.read() if e.type == "model_call" and e.tokens))

    def test_a_tool_that_ends_after_all_else_was_saved(self):
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        chat.answer("a1", 2, "", gemini_usage(10, 0, 1), tools=[("t1", "run_shell_command", {})])
        follower = self.source.follow(chat.write())
        self.assertFalse(follower.keep)
        transcript = follower.update()
        follower.forget([*transcript.turns, *transcript.model_calls])
        chat.end("a1", 9, {"t1": ("success", "ok")})
        chat.write()
        transcript = follower.update()
        self.assertEqual((transcript.turns, transcript.model_calls), ([], []))
        tool, = transcript.tool_calls
        self.assertEqual((tool.turn_id, tool.model_call_id, tool.end_ns), ("p1", "a1", START + 9 * SECOND))
        follower.forget([tool])
        chat.again("a1")
        chat.write()
        self.assertEqual(follower.update().events(), [])

    def test_an_older_file_is_read_again_when_it_changes(self):
        chat = self.chat(cwd=None, folder="0" * 64)
        chat.ask("p1", 1, "Go")
        path = chat.write_old()
        follower = self.source.follow(path, "full")
        self.assertEqual([(t.id, t.outcome) for t in follower.update().turns], [("p1", None)])
        chat.answer("a1", 2, "Yes.", gemini_usage(10, 0, 1))
        chat.write_old()
        self.assertEqual([(t.id, t.outcome) for t in follower.update().turns], [("p1", "completed")])
        # It is written in place, so it can be cut off.
        for text in ("{", "[]", ""):
            path.write_text(text)
            transcript = follower.update()
            self.assertEqual((transcript.events(), transcript.bad_lines), ([], 1))

    def test_a_file_that_was_replaced(self):
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        follower = self.source.follow(chat.write(), "full")
        follower.update()
        other = self.chat()
        other.ask("p2", 1, "Other")
        other.write()
        self.assertEqual([t.id for t in follower.update().turns], ["p2"])

    def test_a_file_without_its_first_line(self):
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        chat.path.parent.mkdir(parents=True)
        # The second one has no time at all.
        lines = [chat.rows[0], {"id": "p2", "type": "user", "content": "Go"}]
        chat.path.write_text("".join(json.dumps(line) + "\n" for line in lines) + "{\n")
        transcript = self.source.read(chat.path)
        self.assertEqual((transcript.session_id, transcript.subagent, transcript.bad_lines), (chat.path.stem, None, 1))
        self.assertEqual([t.start_ns for t in transcript.turns], [START + SECOND])
        chat.path.write_text(json.dumps(lines[1]) + "\n")
        self.assertEqual(self.source.read(chat.path).events(), [])
        helper = self.chat(60, parent=gemini_id(50))
        helper.path.parent.mkdir()
        helper.path.write_text(json.dumps(chat.rows[0]) + "\n")
        transcript = self.source.read(helper.path)
        self.assertEqual((transcript.session_id, transcript.subagent.id, transcript.turns), (gemini_id(50), gemini_id(60), []))

    def test_a_title_comes_late(self):
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        self.assertIsNone(self.of("turn", chat)[0].title)
        # The next start of Gemini CLI writes it.
        chat.change(2, summary="First")
        self.assertEqual(self.of("turn", chat)[0].title, "First")
        chat.change(3, summary=None)
        self.assertEqual(self.of("turn", chat)[0].title, "First")
        self.assertIsNone(self.of("turn", chat, content="metadata_only")[0].title)


class Turns(Case):
    def test_only_what_the_model_answered_or_the_user_took_back_is_over(self):
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        chat.answer("a1", 2, "", gemini_usage(10, 0, 1), tools=[("t1", "run_shell_command", {})])
        self.assertEqual(self.outcomes(chat), {"p1": None})
        # It could be something that Gemini CLI adds before the next request.
        chat.ask("note", 3, "User has manually exited Plan Mode.")
        self.assertEqual(self.outcomes(chat), {"p1": None, "note": None})
        chat.ask("p2", 4, "Again")
        self.assertEqual(self.outcomes(chat), {"p1": None, "p2": None})
        chat.answer("a2", 5, "Yes.", gemini_usage(10, 0, 1))
        self.assertEqual(self.outcomes(chat), {"p1": "interrupted", "p2": "completed"})

    def test_going_back(self):
        chat = self.chat()
        chat.ask("p1", 1, "One")
        chat.answer("a1", 2, "Yes.", gemini_usage(10, 0, 1))
        chat.ask("p2", 3, "Two")
        chat.answer("a2", 4, "", gemini_usage(10, 0, 1), tools=[("t1", "run_shell_command", {})])
        chat.ask("note", 5, "I ran the following shell command:")
        chat.ask("p3", 6, "Three")
        for target in ("gone", None, 5):
            chat.rows.append({"$rewindTo": target})
        self.assertEqual(self.outcomes(chat), {"p1": "completed", "p2": None, "p3": None})
        chat.rows.append({"$rewindTo": "p2"})
        # What the first one used still counts, and it stays completed.
        self.assertEqual(self.outcomes(chat), {"p1": "completed", "p2": "interrupted", "p3": "interrupted"})
        chat.rows.append({"$rewindTo": "p1"})
        self.assertEqual(self.outcomes(chat), {"p1": "completed", "p2": "interrupted", "p3": "interrupted"})
        self.assertEqual(len(self.of("model_call", chat)), 2)

    def test_going_back_to_a_point_inside_of_a_turn(self):
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        chat.answer("a1", 2, "", gemini_usage(10, 0, 1), tools=[("t1", "run_shell_command", {})])
        chat.ask("note", 3, "I ran the following shell command:")
        chat.say("user", "back", 4, gemini_result("t1", "run_shell_command", "ok"))
        chat.rows.append({"$rewindTo": "back"})
        self.assertEqual(self.outcomes(chat), {"p1": None, "note": None})

    def test_a_request_in_the_moment_that_the_session_began_is_no_copy(self):
        chat = self.chat(when=1)
        chat.ask("p1", 1, "Go")
        chat.rows.append({"$rewindTo": "p1"})
        self.assertEqual(self.outcomes(chat), {"p1": "interrupted"})
        self.assertFalse(self.source.read(chat.path).fork)

    def test_one_tool_that_was_not_cancelled_goes_on(self):
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        chat.answer("a1", 2, "", gemini_usage(10, 0, 1), tools=[("t1", "read_file", {}), ("t2", "run_shell_command", {})])
        chat.end("a1", 3, {"t2": ("cancelled", "no")}, returned=False)
        self.assertEqual(self.outcomes(chat), {"p1": None})
        chat.end("a1", 4, {"t1": ("success", "ok")})
        self.assertEqual(self.outcomes(chat), {"p1": None})

    def test_a_request_just_before_the_conversation_changes_is_one(self):
        """Only rows that come without a time after them are copies."""
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        chat.rows.append({"$patch": {"removeIds": ["p0"]}})
        chat.answer("a1", 2, "Yes.", gemini_usage(10, 0, 1))
        self.assertEqual(self.outcomes(chat), {"p1": "completed"})

    def test_shortening_before_the_first_answer(self):
        chat = self.chat()
        chat.ask("p1", 1, "One")
        chat.answer("a1", 2, "", gemini_usage(10, 0, 1), tools=[("t1", "run_shell_command", {})])
        chat.shorten(3, 1, [("user", "SECRET One"), ("gemini", "copy"), ("user", "SECRET more")])
        self.assertEqual(self.outcomes(chat), {"p1": None})
        chat.shorten(4, 2)
        chat.ask("p2", 5, "Two")
        chat.answer("a2", 6, "Yes.", gemini_usage(10, 0, 1))
        self.assertEqual(self.outcomes(chat), {"p1": "interrupted", "p2": "completed"})
        self.assertEqual([c.turn_id for c in self.of("model_call", chat)], ["p1", "p2"])

    def test_shortening_a_session_that_was_written_again(self):
        """Gemini CLI writes a file that it could not read again, with the messages alone and no time after them."""
        chat = self.chat()
        for number in (1, 2):
            chat.ask(f"p{number}", number * 10, f"Request {number}")
            chat.answer(f"a{number}", number * 10 + 1, "Yes.", gemini_usage(10, 0, 1))
        chat.rows = [row for row in chat.rows if "$set" not in row]
        whole = {"p1": "completed", "p2": "completed"}
        self.assertEqual(self.outcomes(chat), whole)
        # The copies come right after them.
        chat.rows += [{"id": f"copy-{kind}", "timestamp": at(30), "type": kind, "content": [{"text": "SECRET summary"}]}
                      for kind in ("user", "gemini")]
        chat.rows.append({"$patch": {"removeIds": ["p1", "a1", "p2", "a2"]}})
        self.assertEqual(self.outcomes(chat), whole)
        chat.change(30)
        chat.ask("p3", 40, "Request 3")
        chat.answer("a3", 41, "Yes.", gemini_usage(10, 0, 1))
        self.assertEqual(self.outcomes(chat), {**whole, "p3": "completed"})
        self.assertEqual([call.turn_id for call in self.of("model_call", chat)], ["p1", "p2", "p3"])
        self.assertNotIn("SECRET", repr(self.read(chat)))

    def test_a_reminder_goes_on_with_the_turn(self):
        for first in (True, False):
            chat = self.chat()
            if first:
                chat.ask("p1", 1, "Go")
                chat.answer("a1", 2, "", gemini_usage(10, 0, 0, 5))
            chat.ask("nudge", 3, "[System: You previously returned an empty response with no text or thoughts.]")
            self.assertEqual(self.outcomes(chat), {"p1": None} if first else {})
        chat.answer("a2", 4, "Yes.", gemini_usage(10, 0, 1))
        self.assertEqual([c.turn_id for c in self.of("model_call", chat)], [None])

    def test_what_gemini_cli_adds_is_not_a_turn(self):
        chat = self.chat()
        for number, text in enumerate(("<session_context>", "<hook_context>x</hook_context>",
                                       "Here is the user's editor context as a JSON object. This is for your information only.",
                                       "Here is a summary of changes in the user's editor context, in JSON format.")):
            chat.ask(f"c{number}", 1, text)
        for content in ([], "", None, 5, gemini_result("t1", "x", "y"), [{"text": "User steering update:"}, *gemini_result("t1", "x", "y")]):
            chat.say("user", f"c{content}", 1, content)
        self.assertEqual(self.outcomes(chat), {})
        # A picture without words is a request.
        chat.say("user", "p1", 2, [{"inlineData": {"data": "SECRET"}}])
        turn, = self.of("turn", chat)
        self.assertEqual((turn.id, turn.prompt), ("p1", None))

    def test_the_same_row_twice_is_one_turn(self):
        chat = self.chat()
        for _ in range(2):
            chat.ask("p1", 1, "Go")
        chat.answer("a1", 2, "Yes.", gemini_usage(10, 0, 1))
        chat.ask("p1", 3, "Go")
        self.assertEqual(self.outcomes(chat), {"p1": "completed"})


class Calls(Case):
    def test_a_tool_that_the_user_ran_has_no_call_and_no_turn(self):
        """A command such as `/memory add` runs a tool. Gemini CLI writes down the model that it would have used."""
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        chat.answer("a1", 2, "Yes.", gemini_usage(10, 0, 1))
        tool = {"id": "t1", "name": "save_memory", "args": {}, "status": "success", "timestamp": at(9), "result": None}
        chat.say("gemini", "a2", 8, "", model=G_MODEL, thoughts=[], tokens=None, toolCalls=[tool])
        found = self.read(chat)
        self.assertEqual([(e.id, e.end_ns - START) for e in found], [("p1", 2 * SECOND), ("a1", 2 * SECOND), ("a2/t1", 9 * SECOND)])
        self.assertEqual((found[2].turn_id, found[2].model_call_id, found[0].outcome), (None, None, "completed"))

    def test_an_answer_that_has_its_tools_from_the_start(self):
        """As in an older file, or an import."""
        chat = self.chat()
        tool = {"id": "t1", "name": "read_file", "args": {}, "status": "success", "timestamp": at(3)}
        for number, more in enumerate(({"tokens": gemini_usage(5, 0, 1)}, {"content": "Looking."}, {"thoughts": [{}]}, {})):
            chat.say("gemini", f"a{number}", 2, **{"content": "", "model": G_MODEL, "thoughts": [], "tokens": None, "toolCalls": [tool], **more})
        self.assertEqual([c.id for c in self.of("model_call", chat)], ["a0", "a1", "a2"])
        self.assertEqual([t.model_call_id for t in self.of("tool_call", chat)], ["a0", "a1", "a2", None])

    def test_thoughts_in_an_answer_are_not_kept(self):
        chat = self.chat()
        chat.answer("a1", 2, [{"text": "SECRET", "thought": True}, {"text": "Yes."}, {"text": "No.", "thought": False}], gemini_usage(5, 0, 1))
        self.assertEqual([c.output for c in self.of("model_call", chat)], ["Yes.\nNo."])

    def test_an_answer_counts_without_tokens_and_tokens_count_without_an_answer(self):
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        chat.answer("a1", 2, "", tools=[("t1", "read_file", {})])
        # Gemini CLI gives the tokens to the last answer without any, which can be one that it made up.
        chat.say("gemini", "made", 3, [{"text": "Binary content received."}])
        calls = lambda: [(c.id, c.model, c.tokens and c.tokens.total) for c in self.of("model_call", chat)]
        self.assertEqual(calls(), [("a1", G_MODEL, None)])
        chat.say("gemini", "made", 3, [{"text": "Binary content received."}], tokens=gemini_usage(10, 0, 1))
        self.assertEqual(calls(), [("a1", G_MODEL, None), ("made", None, 11)])

    def test_numbers_that_are_not_counts(self):
        good = gemini_usage(100, 10, 20, 3, 5)
        cases = [({**good, **change}, None) for change in (
            {"input": None}, {"cached": -1}, {"output": "20"}, {"input": True}, {"cached": 106}, {"thoughts": 1.5}, {"tool": []})]
        cases += [(good, Tokens(95, 10, 0, 0, 23, 3)), ({**good, "cached": 105}, Tokens(0, 105, 0, 0, 23, 3)),
                  ({**good, "thoughts": None}, Tokens(95, 10, 0, 0, 20, None)), ({"input": 1, "output": 0}, Tokens(1, reasoning=None)),
                  ({"input": 1}, None), ({}, None), (5, None), (gemini_usage(0, 0, 0), None)]
        chat = self.chat()
        for number, (usage, _) in enumerate(cases):
            chat.answer(f"a{number:02}", 2, "Yes.", usage)
        self.assertEqual([call.tokens for call in self.of("model_call", chat)], [expected for _, expected in cases])

    def test_what_a_tool_gives_back(self):
        answer = lambda response: [{"functionResponse": {"response": response}}]
        cases = (
            (answer({"output": "text"}), "text"), (answer({"output": {"b": 1, "a": 2}}), '{"a":2,"b":1}'),
            (answer({"output": "one", "more": 2}), '{"more":2,"output":"one"}'), (answer({}), "{}"), (answer(None), None),
            (answer({"error": "no"}) + [{"inlineData": {"data": "SECRET"}}, {"text": "and"}, 5], "no\nand"), ("plain", "plain"), ([], None),
            (None, None))
        chat = self.chat()
        tools = [(f"t{number}", "read_file", {}) for number in range(len(cases))]
        chat.answer("a1", 2, "", gemini_usage(1, 0, 1), tools=tools)
        chat.again("a1", toolCalls=[{**tool, "status": "success", "result": result}
                                    for tool, (result, _) in zip(chat.answers["a1"]["toolCalls"], cases)])
        self.assertEqual([tool.output for tool in self.of("tool_call", chat)], [expected for _, expected in cases])

    def test_a_tool_without_an_id(self):
        chat = self.chat()
        chat.answer("a1", 2, "", gemini_usage(1, 0, 1), tools=[(None, None, None)])
        tool, = self.of("tool_call", chat)
        self.assertEqual((tool.id, tool.name, tool.input), ("a1/#0", "unknown", None))
        self.assertNotIn("gen_ai.tool.call.id", {a["key"] for a in span(tool)["attributes"]})

    def test_strange_rows_are_skipped(self):
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        for value in (None, 7, "text", [], [5], {}, {"messages": 5, "summary": 5}, {"messages": [5, {}]}, {"id": "p1"}):
            for name in ("$set", "$patch", "$rewindTo", "sessionId"):
                chat.rows.append({name: value})
            chat.rows += [{"id": value, "type": "user"}, {"id": "x", "timestamp": value, "type": value}, {"new": value}]
            chat.say("info", "i1", 1, value)
            chat.say("gemini", f"g{value}", 1, value, model=value, tokens=value, thoughts=value, toolCalls=value)
        self.assertEqual([t.id for t in self.of("turn", chat)], ["p1"])
        # The text is the name of a model, and nothing else is.
        self.assertEqual([c.model for c in self.of("model_call", chat)], ["text"])
        source = Guarded(GeminiCli, self.source.directory)
        source.read(source.find()[0])
        self.assertEqual(self.source.read(chat.path).session_id, gemini_id(50))

    def test_a_row_without_a_time_has_that_of_the_one_before(self):
        chat = self.chat(when=1)
        chat.ask("p1", 2, "Go")
        chat.answer("a1", 3, "Yes.", gemini_usage(1, 0, 1))
        for row in chat.rows:
            row.pop("timestamp", None)
        self.assertEqual({(e.start_ns, e.end_ns) for e in self.read(chat)}, {(START + SECOND, START + SECOND)})
        del chat.header["startTime"]
        self.assertEqual(self.read(chat), [])

    def test_messages_that_come_all_at_once(self):
        """Gemini CLI can read this, although this version does not write it."""
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        chat.answer("a1", 2, "Yes.", gemini_usage(1, 0, 1))
        messages = [row for row in chat.rows if "type" in row]
        chat.rows = [messages[0], {"$set": {"messages": messages}}]
        self.assertEqual([(e.type, e.id) for e in self.read(chat)], [("turn", "p1"), ("model_call", "a1")])


class Helpers(Case):
    def helper(self, number, when, parent):
        helper = self.chat(number, when, parent=gemini_id(parent))
        helper.ask(f"h{number}", when, "SECRET")
        helper.answer(f"h{number}-a", when + 1, "ok", gemini_usage(5, 0, 1))
        helper.write()
        return helper

    def launcher(self, *tools):
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        chat.answer("a1", 2, "", gemini_usage(10, 0, 1), tools=tools)
        chat.write()
        return chat

    def call(self, number):
        return next(c for c in self.of("model_call", content="metadata_only") if c.id == f"h{number}-a")

    def test_which_of_several_it_is(self):
        """While two of them run, nothing says which one has which file. So its calls wait."""
        tools = [(f"t{n}", "invoke_agent", {"agent_name": f"kind-{n}"}) for n in (1, 2)]
        chat = self.launcher(*tools)
        self.helper(60, 3, 50)
        self.helper(61, 4, 50)
        for number in (60, 61):
            call = self.call(number)
            self.assertEqual((call.turn_id, call.subagent_id, call.subagent_name, call.parent_tool_id, call.complete),
                             ("p1", gemini_id(number), None, None, False))
        store = self.store()
        self.collect(store, START + 20 * SECOND)
        self.assertNotIn("h60-a", repr(saved(store)["model_calls"]))
        chat.end("a1", 9, {"t2": ("success", "ok")}, agentId=gemini_id(60))
        chat.write()
        self.assertEqual([(self.call(n).subagent_name, self.call(n).parent_tool_id, self.call(n).complete) for n in (60, 61)],
                         [("kind-2", "a1/t2", True), ("kind-1", "a1/t1", True)])
        self.collect(store)
        self.assertEqual(store.db.execute("SELECT count(*) FROM model_calls").fetchone(), (3,))

    def test_one_that_failed_says_no_id(self):
        chat = self.launcher(("t1", "invoke_agent", {"agent_name": "one"}), ("t2", "read_file", {}))
        self.helper(60, 3, 50)
        chat.end("a1", 5, {"t1": ("error", "no")})
        chat.ask("p2", 20, "Again")
        chat.write()
        self.helper(61, 21, 50)
        self.assertEqual((self.call(60).parent_tool_id, self.call(60).turn_id), ("a1/t1", "p1"))
        # It began when that one had ended.
        self.assertEqual((self.call(61).parent_tool_id, self.call(61).turn_id, self.call(61).complete), (None, "p2", True))

    def test_one_that_goes_on_after_its_tool_has_ended(self):
        """When it began decides, not when it was last heard from."""
        chat = self.launcher(("t1", "invoke_agent", {"agent_name": "one"}))
        helper = self.chat(60, 2, parent=gemini_id(50))
        helper.answer("h60-a", 3, "", gemini_usage(5, 0, 1), tools=[("t1", "read_file", {})])
        helper.end("h60-a", 30, {"t1": ("success", "ok")})
        helper.write()
        chat.end("a1", 5, {"t1": ("error", "no")})
        chat.write()
        self.assertEqual(self.call(60).parent_tool_id, "a1/t1")

    def test_one_that_began_with_the_request(self):
        chat = self.chat()
        chat.ask("p1", 3, "Go")
        chat.write()
        self.helper(60, 3, 50)
        self.assertEqual(self.call(60).turn_id, "p1")

    def test_two_that_failed_stay_unknown(self):
        chat = self.launcher(("t1", "invoke_agent", {}), ("t2", "invoke_agent", {}))
        self.helper(60, 3, 50)
        chat.end("a1", 5, {"t1": ("error", "no"), "t2": ("error", "no")})
        chat.write()
        self.assertEqual((self.call(60).parent_tool_id, self.call(60).turn_id, self.call(60).complete), (None, "p1", True))

    def test_a_tool_of_an_older_version(self):
        chat = self.launcher(("t1", "codebase_investigator", {"objective": "SECRET"}))
        self.helper(60, 3, 50)
        chat.end("a1", 5, {"t1": ("success", "ok")}, agentId=gemini_id(60))
        chat.write()
        self.assertEqual((self.call(60).subagent_name, self.call(60).parent_tool_id), ("codebase_investigator", "a1/t1"))

    def test_a_tool_of_an_older_version_that_was_seen_while_it_ran(self):
        """Nothing says that it launches a subagent until it has ended."""
        chat = self.launcher(("t1", "codebase_investigator", {"objective": "SECRET"}))
        # It can begin at the same moment as its tool.
        helper, store = self.helper(60, 2, 50), self.store()
        call = self.call(60)
        self.assertEqual((call.turn_id, call.subagent_name, call.parent_tool_id, call.complete), ("p1", None, None, False))
        # So its calls wait.
        self.collect(store, START + 5 * SECOND)
        self.assertNotIn("h60-a", repr(saved(store)["model_calls"]))
        chat.end("a1", 9, {"t1": ("success", "ok")}, agentId=gemini_id(60))
        chat.write()
        helper.answer("h60-b", 8, "ok", gemini_usage(7, 0, 1))
        helper.write()
        for call in (call for call in self.of("model_call") if call.subagent_id):
            self.assertEqual((call.turn_id, call.subagent_name, call.parent_tool_id, call.complete),
                             ("p1", "codebase_investigator", "a1/t1", True))
        # Only what still runs stays in memory.
        self.assertEqual([follower.parser.tools for follower in self.source._parents.values()], [{}])
        self.collect(store)
        self.assertEqual(store.db.execute("SELECT id FROM model_calls ORDER BY id").fetchall(), [("a1",), ("h60-a",), ("h60-b",)])

    def test_without_the_session_that_launched_it(self):
        helper = self.helper(60, 3, 50)
        call = self.call(60)
        self.assertEqual((call.session_id, call.turn_id, call.subagent_id, call.subagent_name, call.complete),
                         (gemini_id(50), None, gemini_id(60), None, True))
        # Another session whose id begins in the same way.
        other = Chat(self.source.directory, gemini_id(50)[:-1] + "9", 0)
        other.ask("p9", 1, "Other")
        other.write()
        other.path.with_name(f"session-x-{gemini_id(50)[:8]}.json").write_text("{}")
        self.assertIsNone(self.call(60).turn_id)
        other.path.with_name(f"session-9-{gemini_id(50)[:8]}.jsonl").mkdir()
        # The right one comes after all of these. An older file of it knows less.
        chat = self.chat()
        chat.path = chat.path.with_name(f"session-1-{gemini_id(50)[:8]}.jsonl")
        chat.write_old()
        chat.ask("p1", 1, "Go")
        chat.write()
        self.assertEqual(self.source.read(helper.path).model_calls[0].turn_id, "p1")

    def test_an_older_version_kept_it_beside_the_others(self):
        helper = self.chat(60, 3, kind="subagent")
        helper.ask("h60", 3, "SECRET")
        helper.answer("h60-a", 4, "ok", gemini_usage(5, 0, 1), tools=[("t1", "read_file", {})])
        call, tool = self.read(helper)
        self.assertEqual((call.session_id, call.subagent_id, call.turn_id, tool.turn_id), (gemini_id(60), gemini_id(60), None, None))

    def test_only_some_sessions_stay_open(self):
        for number in range(70, 80):
            chat = self.chat(number)
            chat.ask(f"p{number}", 1, "Go")
            chat.write()
            self.helper(number + 20, 3, number)
        self.assertEqual([self.call(number + 20).turn_id for number in range(70, 80)], [f"p{number}" for number in range(70, 80)])
        self.assertEqual(len(self.source._parents), gemini_cli.MAX_PARENTS)
        self.assertEqual(next(iter(self.source._parents)).name[-14:-6], gemini_id(72)[:8])


class Folders(Case):
    def test_the_project_is_only_known_when_it_is_the_one(self):
        chat = self.chat()
        chat.ask("p1", 1, "Go")
        chat.write()
        marker, project = chat.project / ".project_root", lambda: self.source.read(chat.path).turns[0].project
        self.assertEqual(project(), "/work/demo")
        marker.write_text("/work/demo\n")
        self.assertEqual(project(), "/work/demo")
        for content in (b"/work/other", b"", b"\xff\xfe"):
            marker.write_bytes(content)
            self.assertIsNone(project())
        marker.unlink()
        self.assertIsNone(project())
        # It can come after the session.
        follower = self.source.follow(chat.path)
        self.assertIsNone(follower.update().turns[0].project)
        marker.write_text("/work/demo")
        self.assertEqual(follower.update().turns[0].project, "/work/demo")
        alone = self.temp / "elsewhere" / chat.path.name
        alone.parent.mkdir()
        shutil.copy(chat.path, alone)
        (self.temp / ".project_root").write_text("/work/demo")
        self.assertIsNone(self.source.follow(alone).update().turns[0].project)
        self.assertIsNone(gemini_cli.project_of(chat.path.parent / "one" / "two" / "x.jsonl", None))
        self.assertEqual(gemini_cli.project_of(chat.path.parent / "one" / "x.jsonl", None), "/work/demo")

    def test_the_folders(self):
        make_gemini(self.source.directory)
        found = self.source.find()
        self.assertEqual(len(found), 8)
        for path in found:
            self.assertEqual(self.source.source_of(path), path)
            source, read = source_for(path)
            self.assertEqual((source.id, source.directory, read), ("gemini-cli", self.source.directory, path))
        chats = self.source.root / "demo" / "chats"
        for path in (chats, chats / "notes.jsonl", chats.parent / found[1].name, chats.parent / "logs.json", self.source.directory / found[1].name,
                     chats / f"{found[1].name}.unreadable-1", chats / G_TEAM / "x.json", chats / G_TEAM / "x" / "y.jsonl",
                     self.source.directory / "antigravity-cli" / "chats" / found[1].name, Path("/elsewhere") / found[1].name):
            self.assertIsNone(self.source.source_of(path), path)
        self.assertEqual([self.source.watches(parts) for parts in (("demo",), ("demo", "chats"), ("demo", "chats", G_TEAM), ("demo", "logs"))],
                         [True, True, True, False])
        self.assertEqual(GeminiCli(self.temp / "none").find(), [])

    def test_a_session_that_was_moved(self):
        name = "session-2026-01-02T03-00-00000001.jsonl"
        self.assertEqual(gemini_cli.home_of(f"/backup/{name}"), Path("/backup"))
        self.assertEqual(gemini_cli.home_of(f"/chats/{name}"), Path("/"))
        self.assertEqual(gemini_cli.home_of(f"/h/tmp/demo/chats/{G_TEAM}/{G_FIND}.jsonl"), Path("/h"))
        for other in ("/backup/session-main.jsonl", "/h/tmp/demo/chats/notes.jsonl", f"/h/tmp/demo/chats/{G_TEAM}/x.json", "/x.jsonl"):
            self.assertIsNone(gemini_cli.home_of(other))

    def test_the_usual_folder(self):
        self.assertEqual(default_directory("gemini-cli", {"HOME": "/h", "GEMINI_CLI_HOME": "/g"}), Path("/g/.gemini"))
        self.assertEqual(default_directory("gemini-cli", {"HOME": "/h"}), Path("/h/.gemini"))
        self.assertEqual(inner_folder_hint("gemini-cli", "/g/.gemini/tmp"), Path("/g/.gemini"))
        self.assertIsNone(inner_folder_hint("gemini-cli", "/tmp"))
        self.assertIsNone(inner_folder_hint("gemini-cli", "/g/.gemini"))

    def test_doctor_and_the_default_input(self):
        self.assertEqual(doctor.check_agent(self.source, LATER).status, "off")
        make_gemini(self.source.directory)
        self.assertEqual(doctor.check_agent(self.source, LATER).status, "ok")
        self.assertEqual(inputs.default_input("gemini-cli"), "files")
        # Only hooks know what it does.
        self.assertEqual((self.source.live(), self.source.live_folders()), ([], []))


class Prices(unittest.TestCase):
    def test_the_models_of_gemini_cli(self):
        """What Google's page says, in nano-dollars for each token."""
        use_prices(None)
        for model, rates in {
            "gemini-3.5-flash-lite": (300, 30, 2500), "gemini-3.1-flash-lite": (250, 25, 1500), "gemini-3-flash-preview": (500, 50, 3000),
            "gemini-2.5-flash-lite": (100, 10, 400), "gemini-3.1-pro-preview": (2000, 200, 12_000),
            "gemini-3.1-pro-preview-customtools": (2000, 200, 12_000),
        }.items():
            with self.subTest(model=model):
                self.assertEqual([cost_nano_usd(model, tokens) for tokens in (Tokens(10), Tokens(cache_read=10), Tokens(output=10))],
                                 [10 * rate for rate in rates])
        for model in ("gemini-3.1-pro-preview", "gemini-3.1-pro-preview-customtools"):
            self.assertEqual(cost_nano_usd(model, Tokens(200_000, output=1)), 200_000 * 2000 + 12_000)
            self.assertEqual(cost_nano_usd(model, Tokens(200_000, 1, output=1)), 200_000 * 4000 + 400 + 18_000)
        # These are not on the page.
        for model in ("gemini-2.5-pro", "gemini-2.5-flash", "gemini-3.5-flash", "gemini-3-pro-preview", "gemma-3-27b-it"):
            self.assertIsNone(cost_nano_usd(model, Tokens(10)), model)


if __name__ == "__main__":
    unittest.main()
