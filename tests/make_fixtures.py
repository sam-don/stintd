"""Write the made-up transcripts in tests/fixtures.

    PYTHONPATH=src python3 tests/make_fixtures.py

It also rewrites each expected.jsonl, which any other implementation of the parser must
reproduce byte for byte. Read the difference before committing it.
"""

import hashlib
import json
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from stintd.antigravity import LOG, AntigravityAcp
from stintd.claude_transcript import find, read, remove_copies
from stintd.cursor import Cursor, database
from stintd.events import to_json
from stintd.pricing import use as use_prices
from stintd.transcript import parse_time
from test_agents import proto

ROOT = Path(__file__).parent / "fixtures" / "claude"
# The folder that T3 Code keeps its Antigravity instances in.
ACP = Path(__file__).parent / "fixtures" / "antigravity-acp"
# The same path as in T3 Code's state, because it shows who made the folder.
ACP_SOURCE = ACP / "providers" / "antigravity"
CURSOR = Path(__file__).parent / "fixtures" / "cursor"
MAIN, FORK, OLD = "session-main", "session-a-fork", "session-old"


def at(seconds, millis=0):
    return f"2026-01-02T03:{seconds // 60:02}:{seconds % 60:02}.{millis:03}Z"


def user(when, prompt_id, content, **extra):
    return {"type": "user", "timestamp": when, "promptId": prompt_id, "uuid": f"u-{when}",
            "message": {"role": "user", "content": content}, **extra}


def prompt(when, prompt_id, text, origin="human", **extra):
    return user(when, prompt_id, text, turnOrigin=origin, **extra)


def result(when, prompt_id, tool_id, text, **extra):
    return user(when, prompt_id, [{"type": "tool_result", "tool_use_id": tool_id, "content": text, **extra}])


def reply(when, message_id, block, stop=None, model="claude-opus-5-6", usage=None, **extra):
    return {"type": "assistant", "timestamp": when, "uuid": f"a-{when}-{message_id}", **extra,
            "message": {"id": message_id, "model": model, "role": "assistant", "content": [block],
                        "stop_reason": stop, "usage": usage or {}}}


def text(value):
    return {"type": "text", "text": value}


def tool(tool_id, name, **arguments):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": arguments}


def use(new=0, read=0, five=0, hour=0, out=0, thinking=0, **extra):
    return {"input_tokens": new, "cache_read_input_tokens": read, "cache_creation_input_tokens": five + hour,
            "cache_creation": {"ephemeral_5m_input_tokens": five, "ephemeral_1h_input_tokens": hour},
            "output_tokens": out, "output_tokens_details": {"thinking_tokens": thinking}, **extra}


DONE = {"type": "system", "subtype": "turn_duration"}

shared = [
    prompt(at(0), "p1", "Größe prüfen ✓"),
    # One reply over three lines. Its token counts grow and must not be added up.
    reply(at(2, 123), "m1", {"type": "thinking", "thinking": "..."}, usage=use(10, 1000, 200, 300, 5, 5)),
    reply(at(3), "m1", text("I will look."), usage=use(10, 1000, 200, 300, 40, 25)),
    reply(at(4), "m1", tool("t1", "Bash", command="wc -c a.txt"), "tool_use", usage=use(10, 1000, 200, 300, 60, 25)),
    result(at(5), "p1", "t1", "no such file", is_error=True),
    reply(at(7), "m2", text("There is no such file."), "end_turn", usage=use(5, 1500, out=20)),
    {**DONE, "timestamp": at(8)},
    {"type": "ai-title", "aiTitle": "Check a.txt size"},
]

main = shared + [
    {"type": "custom-title", "customTitle": "Main session"},
    # Two subagents launched at the same time.
    prompt(at(20), "p2", "Compare both folders"),
    reply(at(22), "m3", tool("t2", "Agent", prompt="left"), usage=use(5, 1600, out=30)),
    reply(at(22, 500), "m3", tool("t3", "Agent", prompt="right"), "tool_use", usage=use(5, 1600, out=50)),
    result(at(40), "p2", "t2", [text("left is fine"), {"type": "image"}]),
    result(at(41), "p2", "t3", "right is fine"),
    # Text the program adds. None of it is a new turn.
    user(at(42), "p2", "<task-notification>done</task-notification>"),
    # Claude marks this as a prompt, with a time from before the turn.
    prompt(at(15), "p2", "A summary of the conversation", isCompactSummary=True),
    reply(at(44), "m4", text("Both are fine."), "end_turn", usage=use(5, 1700, out=10)),
    reply(at(45), "s1", text("No response needed."), "end_turn", model="<synthetic>"),
    {**DONE, "timestamp": at(46)},
    # Another agent sends a message, and the request fails.
    prompt(at(60), "p3", "Status?", origin="peer", isMeta=True),
    reply(at(61), "e1", text("API Error: overloaded"), "stop_sequence", model="<synthetic>", isApiErrorMessage=True),
    # The user stops a fast-mode reply.
    prompt(at(80), "p4", "Try again"),
    reply(at(82), "m5", text("Work"), usage=use(100, out=10, speed="fast"), isAbortedMidStream=True),
    user(at(83), "p4", [text("[Request interrupted by user]")]),
    # Still running, on a model with no known price.
    prompt(at(100), "p5", "And now?"),
    reply(at(102), "m6", tool("t4", "Read", path="b.txt"), "tool_use", model="made-up-model", usage=use(7, out=3)),
]


def helper(agent_id, rows):
    return [{**row, "isSidechain": True, "agentId": row.get("agentId", agent_id)} for row in rows]


left = helper("left", [
    user(at(23), "p2", "left"),
    reply(at(25), "h1", tool("t5", "Grep", pattern="x"), "tool_use", "claude-haiku-5-5", use(1000, out=100)),
    result(at(26), "p2", "t5", "none"),
    # The user has moved on, but this still belongs to p2.
    user(at(90), "p4", "More", isMeta=True),
    # Over 100,000 prompt tokens, so Haiku 5.5 costs more.
    reply(at(92), "h2", text("left is fine"), "end_turn", "claude-haiku-5-5", use(1000, 100_000, out=100)),
])
right = helper("right", [
    # Copied from the main session, which already counts it.
    {**shared[3], "agentId": "main"},
    user(at(23), "p2", "right"),
    reply(at(24), "h3", text("right is fine"), "end_turn", "claude-haiku-5-5",
          use(500, out=50, inference_geo="us", server_tool_use={"web_search_requests": 2})),
])

fork = [{"type": "derived-from", "sessions": [{"id": MAIN, "via": "fork"}]}] + shared + [
    prompt(at(200), "p6", "Carry on here"),
    reply(at(201), "m7", text("Sure."), "end_turn", usage=use(5, 1500, out=5)),
]

# Older versions do not mark turns or split cache writes.
old = [
    {"type": "summary", "summary": "Old chat"},
    user(at(0), "", "<local-command-stdout>ok</local-command-stdout>"),
    user(at(1), "", "Hello"),
    reply(at(2), "o1", text("Hi."), "end_turn", "claude-haiku-4-5-20251001",
          {"input_tokens": 3, "cache_creation_input_tokens": 400, "output_tokens": 2}),
    user(at(3), "", "Reminder", isMeta=True),
    user(at(4), "", "Bye"),
    reply(at(5), "o2", text("Bye."), "end_turn", "claude-haiku-4-5-20251001", {"input_tokens": 4, "output_tokens": 2}),
]


def with_cwd(rows, cwd, entrypoint=None):
    placed = []
    for row in rows:
        if row.get("type") in ("user", "assistant"):
            extra = {}
            if "cwd" not in row:
                extra["cwd"] = cwd
            if entrypoint and "entrypoint" not in row:
                extra["entrypoint"] = entrypoint
            placed.append({**row, **extra} if extra else row)
        else:
            placed.append(row)
    return placed


def write(path, rows, tail="", cwd="/work/demo", entrypoint=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in with_cwd(rows, cwd, entrypoint)) + tail,
        encoding="utf-8",
    )


# Folder name is Claude's encoding of /work/api. A later turn cds into src.
MOVED = "-work-api"
moved = [
    prompt(at(0), "c1", "Start here", cwd="/work/api"),
    reply(at(2), "c-m1", text("Working."), "end_turn", usage=use(4, out=2), cwd="/work/api"),
    {**DONE, "timestamp": at(3)},
    prompt(at(10), "c2", "Now in src", cwd="/work/api/src"),
    reply(at(12), "c-m2", text("Still the same project."), "end_turn", usage=use(4, out=2), cwd="/work/api/src"),
    {**DONE, "timestamp": at(13)},
]

CLI_FOLDER = "-work-cli"
cli_session = [
    prompt(at(0), "cli-p1", "Check status", cwd="/work/cli"),
    reply(at(2), "cli-m1", text("All clear."), "end_turn", model="claude-sonnet-5-6", usage=use(4, out=2), cwd="/work/cli"),
    {**DONE, "timestamp": at(3)},
]


# Antigravity, as its ACP server writes it for T3 Code. The databases beside the transcripts are
# left out, because their bytes depend on the version of SQLite. So times are whole seconds.
FIRST, SECOND = "1" * 64, "2" * 64


def step(index, kind, when, **extra):
    return {"step_index": index, "source": "MODEL", "type": kind, "status": "DONE",
            "created_at": f"2026-01-02T04:{when // 60:02}:{when % 60:02}Z", **extra}


def ask(index, when, content):
    return step(index, "USER_INPUT", when, source="USER_EXPLICIT", content=content)


def answer(index, when, new, read, out, tools=(), model="gemini-4-neon-high", **extra):
    return step(index, "PLANNER_RESPONSE", when, model=model, input_tokens=new, cache_read_tokens=read, output_tokens=out,
                tool_calls=[{"name": name, "args": {"path": "b.txt"}} for name in tools], **extra)


acp_main = [
    ask(0, 0, "Größe prüfen ✓"),
    answer(1, 1, 100, 1000, 50, ["run_command", "view_file"], thinking="..."),
    step(2, "GENERIC", 3, content="12 b.txt", exit_code=0),
    step(3, "GENERIC", 4, status="ERROR", content="", error="no such file"),
    # A summary has tokens but no model.
    step(4, "CHECKPOINT", 6, input_tokens=7, cache_read_tokens=0, output_tokens=3),
    answer(5, 8, 20, 1100, 10, content="Done."),
    step(6, "SYSTEM_MESSAGE", 9, source="SYSTEM", content="A reminder"),
    # The user asks something else before this has a final answer. The model is another one.
    ask(7, 20, "Compare both files"),
    answer(8, 21, 30, 1200, 40, ["invoke_subagent"], model="claude-opus-5-5-high"),
    step(9, "GENERIC", 22, content="launched"),
    ask(10, 60, "Stop, do this"),
    answer(11, 61, 5, 1300, 5, ["run_command"], model="made-up-model"),
    step(12, "GENERIC", 62, status="RUNNING", content=""),
]
acp_helper = [
    step(0, "SYSTEM_MESSAGE", 22, source="SYSTEM", content="left"),
    answer(1, 23, 50, 0, 8, ["view_file"]),
    step(2, "GENERIC", 24, content="the same"),
    answer(3, 26, 9, 50, 4, content="Both are the same."),
]
acp_other = [
    ask(0, 100, "Hello"),
    answer(1, 101, 11, 0, 2, content="Hi."),
]


def write_acp():
    shutil.rmtree(ACP, ignore_errors=True)
    brain = lambda instance: ACP_SOURCE / instance / "antigravity-acp" / "brain"
    for instance, conversation, rows, tail in (
        # The last line is still being written.
        (FIRST, "acp-main", acp_main, '{"step_index":13,"type":"PLAN'), (FIRST, "acp-helper", acp_helper, ""),
        (SECOND, "acp-other", acp_other, "[]\n"),
    ):
        path = brain(instance).joinpath(conversation, *LOG)
        path.parent.mkdir(parents=True)
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows) + tail, encoding="utf-8")
    path = brain(FIRST) / "acp-main" / ".system_generated" / "subagents" / "acp-helper.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"spawnStepIndex": 9, "subagentDescriptor": {"typeName": "research"}}) + "\n")
    source = AntigravityAcp(ACP_SOURCE)
    events = [e for path in source.find() for e in source.read(path).events()]
    (ACP / "expected.jsonl").write_text("".join(to_json(e) + "\n" for e in events), encoding="utf-8")


# Cursor's local agents, as its SDK writes them. Only expected.jsonl is kept, because the bytes of a
# database depend on the version of SQLite. The tests call make_cursor() to get the databases.
CURSOR_SCHEMA = """
    PRAGMA journal_mode = WAL;
    CREATE TABLE agents (agent_id TEXT PRIMARY KEY, workspace_ref TEXT NOT NULL, status TEXT NOT NULL, active_run_id TEXT,
        latest_checkpoint_ref_json TEXT, name TEXT, metadata_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL);
    CREATE TABLE runs (run_id TEXT PRIMARY KEY, request_id TEXT, agent_id TEXT NOT NULL, turn_number INTEGER NOT NULL,
        status TEXT NOT NULL, model TEXT, model_params_json TEXT, start_checkpoint_ref_json TEXT,
        latest_checkpoint_ref_json TEXT, error_code TEXT, usage_ref TEXT, usage_json TEXT, result TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, cancelled_at TEXT,
        expired_at TEXT, model_max_mode INTEGER, result_json TEXT, resume TEXT, UNIQUE (agent_id, turn_number));
"""
SIZES, NOTES, THIRD = (f"agent-00000000-0000-4000-8000-00000000000{n}" for n in (1, 2, 3))
ENDED_AT = {"FINISHED": "finished_at", "CANCELLED": "cancelled_at", "EXPIRED": "expired_at"}


def cursor_time(seconds, millis=0):
    return f"2026-01-02T05:{seconds // 60:02}:{seconds % 60:02}.{millis:03}Z"


def cursor_ms(seconds):
    return parse_time(cursor_time(0)) // 1_000_000 + round(seconds * 1000)


def cursor_usage(new=0, read=0, written=0, out=0, **extra):
    """Cursor counts cached tokens as input too."""
    given = new + read + written
    return {"inputTokens": given, "outputTokens": out, "cacheReadTokens": read, "cacheWriteTokens": written,
            "totalTokens": given + out, **extra}


@contextmanager
def cursor_database(path):
    with closing(sqlite3.connect(path)) as db, db:
        # Nothing here has to survive a power cut, and waiting for the disk takes most of the time.
        db.execute("PRAGMA synchronous = OFF")
        yield db


class CursorAgent:
    """One agent in the folder of a workspace."""

    def __init__(self, home, agent_id, folder="/work/demo", name=None):
        slug = folder.strip("/").replace("/", "-")
        self.id = agent_id
        self.index = home / "projects" / slug / "sdk-agent-store" / hashlib.sha256(folder.encode()).hexdigest() / "index.db"
        self.store = database(self.index, agent_id)
        self.store.parent.mkdir(parents=True, exist_ok=True)
        new = not self.index.exists()
        with cursor_database(self.index) as db:
            if new:
                db.executescript(CURSOR_SCHEMA)
            db.execute("INSERT INTO agents VALUES (?, ?, 'IDLE', NULL, NULL, ?, '{\"initialMode\":\"agent\"}', ?, ?)",
                       (agent_id, folder, name, cursor_time(0), cursor_time(0)))
        with cursor_database(self.store) as db:
            db.executescript("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB); CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        # The system prompt and the files of the workspace, which are not part of any request.
        self.messages = [self.say("system", "made up"), self.say("user", "made up")]
        self.turns, self.archives, self.count = [], [], 0

    def blob(self, data):
        name = hashlib.sha256(data).digest()
        with cursor_database(self.store) as db:
            db.execute("INSERT OR IGNORE INTO blobs VALUES (?, ?)", (name.hex(), data))
        return name

    def say(self, role, content, **cursor):
        return self.blob(json.dumps({"role": role, "content": content, "providerOptions": {"cursor": cursor}},
                                    ensure_ascii=False).encode())

    def ask(self, request, at, words, **asked):
        """A question, which opens a turn of the conversation."""
        self.messages.append(self.say("user", [{"type": "text", "text": words}], requestId=request))
        self.turns.append([request, self.blob(proto(f1=words.encode(), **asked, f25=cursor_ms(at), f26=cursor_ms(at))), []])

    def reply(self, began, ended, words=None, tools=(), known=True):
        """One answer of the model: a thought, perhaps a text, and tools as (id, name, start, end, result, failed)."""
        steps = self.turns[-1][2]
        steps.append(self.blob(proto(f3=proto(f1=b"hm", f2=1, f3=cursor_ms(began), f4=cursor_ms(ended)))))
        parts = [{"type": "reasoning", "text": "hm", "providerOptions": {"cursor": {"modelName": "a-longer-name"}}}]
        if words:
            steps.append(self.blob(proto(f1=proto(f1=words.encode(), f2=cursor_ms(began), f3=cursor_ms(ended)))))
            parts.append({"type": "text", "text": words})
        results = []
        for tool_id, name, start, end, result, failed in tools:
            times = {"f59": cursor_ms(start)} if start else {}
            times |= {"f60": cursor_ms(end)} if end else {}
            steps.append(self.blob(proto(f2=proto(f8=b"", f57=tool_id.encode(), **times))))
            parts.append({"type": "tool-call", "toolCallId": tool_id, "toolName": name, "args": {"path": "b.txt"}})
            if end:
                results.append(self.say("tool", [{"type": "tool-result", "toolCallId": tool_id, "toolName": name, "result": result}],
                                        highLevelToolCallResult={"output": {}, "isError": failed}))
        if known:
            self.messages += [self.say("assistant", parts), *results]

    def summarise(self):
        """Replace the messages so far by a summary."""
        self.archives.append(self.blob(proto(f1=self.messages, f2=b"made up")))
        self.messages = [self.messages[0], self.say("user", "A summary")]

    def checkpoint(self):
        turns = [self.blob(proto(f1=proto(f1=asked, f2=steps, f3=request.encode()))) for request, asked, steps in self.turns]
        return {"blobId": self.blob(proto(f1=self.messages, f8=turns, f13=self.archives)).hex(), "storeKind": "local-agent-store"}

    def run(self, request, status, began, ended=None, usage=None, model="grok-4.7", fast="false", checkpoint=True, **columns):
        """Write the row of a run, or write it again after it changed."""
        known = {"run_id": f"run-{self.id[-1]}-{request}", "request_id": request, "agent_id": self.id, "status": status,
                 "model": model, "model_params_json": json.dumps([{"id": "context", "value": "500k"}, {"id": "fast", "value": fast}]),
                 "latest_checkpoint_ref_json": json.dumps(self.checkpoint()) if checkpoint else None,
                 "usage_json": json.dumps(usage) if usage else None, "created_at": cursor_time(began),
                 "updated_at": cursor_time(began if ended is None else ended),
                 "started_at": None if status == "QUEUED" else cursor_time(began, 50)}
        if status in ENDED_AT:
            known[ENDED_AT[status]] = cursor_time(ended)
        known |= columns
        with cursor_database(self.index) as db:
            row = db.execute("SELECT turn_number FROM runs WHERE run_id = ?", (known["run_id"],)).fetchone()
            self.count += row is None
            known["turn_number"] = row[0] if row else self.count
            db.execute(f"INSERT OR REPLACE INTO runs ({', '.join(known)}) VALUES ({', '.join('?' * len(known))})", [*known.values()])
        return known["run_id"]


def make_cursor(home):
    """Write the made-up agents into an empty folder."""
    sizes = CursorAgent(home, SIZES, name="Sizes")
    sizes.ask("q1", 0, "Größe prüfen ✓")
    # Some tool ids have two lines.
    sizes.reply(1, 2, "I will look.", [("call-1\nfc-1", "Read", 2, 3, "no such file", True), ("call-2", "Shell", 2, 5, "12 b.txt", False)])
    sizes.reply(6, 7, "12 bytes.")
    sizes.run("q1", "FINISHED", 0, 8, cursor_usage(100, 1000, 50, 30, reasoningTokens=10))
    # The user adds something while it runs. Fast, for which there is a price.
    sizes.ask("q2", 20, "Compare both files")
    sizes.reply(21, 22, None, [("call-1\nfc-1", "Grep", 22, 23, "b.txt", False)])
    sizes.ask("q2", 24, "And c.txt")
    sizes.reply(25, 26, "They differ.")
    sizes.run("q2", "FINISHED", 20, 27, cursor_usage(10, 2000, 0, 20), model="claude-opus-5-6", fast="true")
    # Its process was killed, and Cursor noticed later. The last tool has no end, name or result.
    sizes.ask("q3", 40, "Count the lines")
    sizes.reply(41, 42, "Counting.")
    sizes.reply(43, 44, None, [("call-3", "Shell", 45, None, "", False)], known=False)
    sizes.run("q3", "CANCELLED", 40, 3000, error_code="orphaned_process")
    # It failed before the model was asked.
    sizes.run("q4", "ERROR", 60, 61, checkpoint=False, error_code="made-up secret error")
    sizes.ask("q5", 80, "And now?")
    sizes.reply(81, 82, "Working.")
    sizes.run("q5", "RUNNING", 80)
    sizes.run("q6", "QUEUED", 90, checkpoint=False)

    # T3 Code gives it a name that is not a title. Its messages are gone, but its tokens were used.
    notes = CursorAgent(home, NOTES, name="T3 Code mcp:00000000-0000-4000-8000-0000000000ff")
    notes.ask("n1", 100, "Write a note")
    notes.reply(101, 102, "Done.")
    notes.run("n1", "FINISHED", 100, 103, cursor_usage(7, 0, 0, 3), model="made-up-model")
    shutil.rmtree(notes.store.parent)

    # Another workspace. A summary replaced the first messages, and the prompts are long.
    third = CursorAgent(home, THIRD, folder="/work/api")
    third.ask("t1", 200, "Look at everything", f27=b"another-agent")
    third.reply(201, 202, None, [("", "Glob", None, None, "", False)])
    third.summarise()
    third.reply(203, 204, "Seen.")
    third.run("t1", "FINISHED", 200, 205, cursor_usage(1000, 500_000, 0, 100, reasoningTokens=0))
    third.ask("t2", 220, "A reminder", f5=1)
    third.reply(221, 222, "Noted.")
    third.run("t2", "EXPIRED", 220, 223, model=None)


def cursor_events(home):
    source = Cursor(home)
    return "".join(to_json(e) + "\n" for path in source.find() for e in source.read(path).events())


def write_cursor():
    CURSOR.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as home:
        make_cursor(Path(home))
        (CURSOR / "expected.jsonl").write_text(cursor_events(Path(home)), encoding="utf-8")


def main_():
    # Never read a developer's prices.json.
    use_prices(None)
    write_acp()
    write_cursor()
    project = ROOT / "projects" / "demo"
    shutil.rmtree(ROOT, ignore_errors=True)
    # The last line is still being written.
    write(project / f"{MAIN}.jsonl", main, tail='{"type":"assistant","mess')
    write(project / f"{FORK}.jsonl", fork)
    write(project / f"{OLD}.jsonl", old, tail='[]\n{"type":"assistant","message":null}\n')
    for name, rows, tool_id in (("left", left, "t2"), ("right", right, "t3")):
        path = project / MAIN / "subagents" / f"agent-{name}.jsonl"
        write(path, rows)
        path.with_suffix(".meta.json").write_text(json.dumps({"agentType": "explorer", "toolUseId": tool_id}) + "\n")
    write(ROOT / "projects" / MOVED / "session-moved.jsonl", moved, cwd="/work/api", entrypoint="t3-code")
    write(ROOT / "projects" / CLI_FOLDER / "session-cli.jsonl", cli_session, cwd="/work/cli", entrypoint="cli")
    events = [e for _, t in remove_copies([read(p) for p in find(ROOT)]) for e in t.events()]
    (ROOT / "expected.jsonl").write_text("".join(to_json(e) + "\n" for e in events), encoding="utf-8")


if __name__ == "__main__":
    main_()
