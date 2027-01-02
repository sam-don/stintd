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
from contextlib import closing, contextmanager, suppress
from pathlib import Path

import otlp_payloads
from stintd.antigravity import LOG, AntigravityAcp
from stintd.claude_transcript import find, read, remove_copies
from stintd.codex import Codex
from stintd.copilot import CopilotCli
from stintd.events import to_json
from stintd.gemini_cli import GeminiCli
from stintd.grok_sdk import GrokSdk, database
from stintd.otlp_in import decode
from stintd.otlp_rows import Batch
from stintd.otlp_source import OtlpSource, Spool
from stintd.pricing import use as use_prices
from stintd.transcript import parse_time
from test_agents import proto

ROOT = Path(__file__).parent / "fixtures" / "claude"
# The folder that T3 Code keeps its Antigravity instances in.
ACP = Path(__file__).parent / "fixtures" / "antigravity-acp"
# The same path as in T3 Code's state, because it shows who made the folder.
ACP_SOURCE = ACP / "providers" / "antigravity"
GROK_SDK = Path(__file__).parent / "fixtures" / "grok-sdk"
CODEX = Path(__file__).parent / "fixtures" / "codex"
COPILOT = Path(__file__).parent / "fixtures" / "copilot-cli"
GEMINI = Path(__file__).parent / "fixtures" / "gemini-cli"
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


# Local agents, as Grok Build's SDK writes them. Only expected.jsonl is kept, because the bytes of a
# database depend on the version of SQLite. The tests call make_sdk() to get the databases.
SDK_SCHEMA = """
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


def sdk_time(seconds, millis=0):
    return f"2026-01-02T05:{seconds // 60:02}:{seconds % 60:02}.{millis:03}Z"


def sdk_ms(seconds):
    return parse_time(sdk_time(0)) // 1_000_000 + round(seconds * 1000)


def sdk_usage(new=0, read=0, written=0, out=0, **extra):
    """The SDK counts cached tokens as input too."""
    given = new + read + written
    return {"inputTokens": given, "outputTokens": out, "cacheReadTokens": read, "cacheWriteTokens": written,
            "totalTokens": given + out, **extra}


@contextmanager
def sdk_database(path):
    with closing(sqlite3.connect(path)) as db, db:
        # Nothing here has to survive a power cut, and waiting for the disk takes most of the time.
        db.execute("PRAGMA synchronous = OFF")
        yield db


class SdkAgent:
    """One agent in the folder of a workspace."""

    def __init__(self, home, agent_id, folder="/work/demo", name=None):
        slug = folder.strip("/").replace("/", "-")
        self.id = agent_id
        self.index = home / "projects" / slug / "sdk-agent-store" / hashlib.sha256(folder.encode()).hexdigest() / "index.db"
        self.store = database(self.index, agent_id)
        self.store.parent.mkdir(parents=True, exist_ok=True)
        new = not self.index.exists()
        with sdk_database(self.index) as db:
            if new:
                db.executescript(SDK_SCHEMA)
            db.execute("INSERT INTO agents VALUES (?, ?, 'IDLE', NULL, NULL, ?, '{\"initialMode\":\"agent\"}', ?, ?)",
                       (agent_id, folder, name, sdk_time(0), sdk_time(0)))
        with sdk_database(self.store) as db:
            db.executescript("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB); CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        # The system prompt and the files of the workspace, which are not part of any request.
        self.messages = [self.say("system", "made up"), self.say("user", "made up")]
        self.turns, self.archives, self.count = [], [], 0

    def blob(self, data):
        name = hashlib.sha256(data).digest()
        with sdk_database(self.store) as db:
            db.execute("INSERT OR IGNORE INTO blobs VALUES (?, ?)", (name.hex(), data))
        return name

    def say(self, role, content, **cursor):
        return self.blob(json.dumps({"role": role, "content": content, "providerOptions": {"cursor": cursor}},
                                    ensure_ascii=False).encode())

    def ask(self, request, at, words, **asked):
        """A question, which opens a turn of the conversation."""
        self.messages.append(self.say("user", [{"type": "text", "text": words}], requestId=request))
        self.turns.append([request, self.blob(proto(f1=words.encode(), **asked, f25=sdk_ms(at), f26=sdk_ms(at))), []])

    def reply(self, began, ended, words=None, tools=(), known=True):
        """One answer of the model: a thought, perhaps a text, and tools as (id, name, start, end, result, failed)."""
        steps = self.turns[-1][2]
        steps.append(self.blob(proto(f3=proto(f1=b"hm", f2=1, f3=sdk_ms(began), f4=sdk_ms(ended)))))
        parts = [{"type": "reasoning", "text": "hm", "providerOptions": {"cursor": {"modelName": "a-longer-name"}}}]
        if words:
            steps.append(self.blob(proto(f1=proto(f1=words.encode(), f2=sdk_ms(began), f3=sdk_ms(ended)))))
            parts.append({"type": "text", "text": words})
        results = []
        for tool_id, name, start, end, result, failed in tools:
            times = {"f59": sdk_ms(start)} if start else {}
            times |= {"f60": sdk_ms(end)} if end else {}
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
                 "usage_json": json.dumps(usage) if usage else None, "created_at": sdk_time(began),
                 "updated_at": sdk_time(began if ended is None else ended),
                 "started_at": None if status == "QUEUED" else sdk_time(began, 50)}
        if status in ENDED_AT:
            known[ENDED_AT[status]] = sdk_time(ended)
        known |= columns
        with sdk_database(self.index) as db:
            row = db.execute("SELECT turn_number FROM runs WHERE run_id = ?", (known["run_id"],)).fetchone()
            self.count += row is None
            known["turn_number"] = row[0] if row else self.count
            db.execute(f"INSERT OR REPLACE INTO runs ({', '.join(known)}) VALUES ({', '.join('?' * len(known))})", [*known.values()])
        return known["run_id"]


def make_sdk(home):
    """Write the made-up agents into an empty folder."""
    sizes = SdkAgent(home, SIZES, name="Sizes")
    sizes.ask("q1", 0, "Größe prüfen ✓")
    # Some tool ids have two lines.
    sizes.reply(1, 2, "I will look.", [("call-1\nfc-1", "Read", 2, 3, "no such file", True), ("call-2", "Shell", 2, 5, "12 b.txt", False)])
    sizes.reply(6, 7, "12 bytes.")
    sizes.run("q1", "FINISHED", 0, 8, sdk_usage(100, 1000, 50, 30, reasoningTokens=10))
    # The user adds something while it runs. Fast, for which there is a price.
    sizes.ask("q2", 20, "Compare both files")
    sizes.reply(21, 22, None, [("call-1\nfc-1", "Grep", 22, 23, "b.txt", False)])
    sizes.ask("q2", 24, "And c.txt")
    sizes.reply(25, 26, "They differ.")
    sizes.run("q2", "FINISHED", 20, 27, sdk_usage(10, 2000, 0, 20), model="claude-opus-5-6", fast="true")
    # Its process was killed, and the SDK noticed later. The last tool has no end, name or result.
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
    notes = SdkAgent(home, NOTES, name="T3 Code mcp:00000000-0000-4000-8000-0000000000ff")
    notes.ask("n1", 100, "Write a note")
    notes.reply(101, 102, "Done.")
    notes.run("n1", "FINISHED", 100, 103, sdk_usage(7, 0, 0, 3), model="made-up-model")
    shutil.rmtree(notes.store.parent)

    # Another workspace. A summary replaced the first messages, and the prompts are long.
    third = SdkAgent(home, THIRD, folder="/work/api")
    third.ask("t1", 200, "Look at everything", f27=b"another-agent")
    third.reply(201, 202, None, [("", "Glob", None, None, "", False)])
    third.summarise()
    third.reply(203, 204, "Seen.")
    third.run("t1", "FINISHED", 200, 205, sdk_usage(1000, 500_000, 0, 100, reasoningTokens=0))
    third.ask("t2", 220, "A reminder", f5=1)
    third.reply(221, 222, "Noted.")
    third.run("t2", "EXPIRED", 220, 223, model=None)


def sdk_events(home):
    source = GrokSdk(home)
    return "".join(to_json(e) + "\n" for path in source.find() for e in source.read(path).events())


def write_sdk():
    GROK_SDK.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as home:
        make_sdk(Path(home))
        (GROK_SDK / "expected.jsonl").write_text(sdk_events(Path(home)), encoding="utf-8")


# OpenAI Codex. One file for each thread, and the names of threads in a file beside them.

def codex_thread(number):
    """An id with the same form as a real one."""
    return f"00000000-0000-7000-8000-{number:012}"


DEMO, CODE, BRANCH, HELPER, REVIEW, EARLIER, DESKTOP, APP, IMPORTED, UNLISTED, CONTINUED = map(codex_thread, range(1, 12))
EPOCH_SECONDS = parse_time(at(0)) // 1_000_000_000


def codex_usage(asked, cached, written, output, reasoning=0):
    return {"input_tokens": asked, "cached_input_tokens": cached, "cache_write_input_tokens": written, "output_tokens": output,
            "reasoning_output_tokens": reasoning, "total_tokens": asked + output}


class Rollout:
    """A thread, written the way Codex 0.180.0 does, or an older version when `records` is False."""

    def __init__(self, home, thread, when, folder="sessions/2026/01/02", originator="codex-tui", source="cli", cwd="/work/demo",
                 model="gpt-6.2-sol", provider="openai", records=True, name=None, **about):
        self.thread, self.model, self.records, self.turn, self.rows = thread, model, records, None, []
        self.cwd, self.total, self.written = cwd, [0] * 5, [0] * 5
        self.path = Path(home) / folder / (name or f"rollout-2026-01-02T03-00-00-{thread}.jsonl")
        mode = {"history_mode": "paginated"} if records else {}
        self.add(when, "session_meta", {
            "id": thread, "session_id": thread, "timestamp": at(when), "cwd": cwd, "originator": originator, "source": source,
            "cli_version": "0.180.0" if records else "0.150.0", "model_provider": provider, **mode, **about,
            # None of this may ever be kept.
            "creator_user_id": "SECRET-user", "base_instructions": {"text": "SECRET instructions"}})

    def add(self, when, kind, payload, millis=0):
        self.rows.append({"timestamp": at(when, millis), "ordinal": len(self.rows), "type": kind, "payload": payload})

    def event(self, when, kind, **about):
        self.add(when, "event_msg", {"type": kind, **about})

    def item(self, when, kind, **about):
        self.add(when, "response_item", {"type": kind, **about})

    def done(self, when, kind, **about):
        """An entry of the conversation that is shown to the user."""
        self.event(when, "item_completed", thread_id=self.thread, turn_id=self.turn, item={"type": kind, **about})

    def settings(self, when, tier=None, **about):
        self.event(when, "thread_settings_applied", thread_id=self.thread, thread_settings={
            "model": self.model, "model_provider_id": "openai", "service_tier": tier, "cwd": self.cwd, **about})

    def begin(self, when, turn, text=None, trigger="user", root=None, **attribution):
        self.turn, self.root = turn, root or turn
        about = {"turn_id": turn, "root_turn_id": self.root, "started_at": EPOCH_SECONDS + when} if self.records else {"turn_id": turn}
        if trigger and self.records:
            about["turn_attribution"] = {"turn_id": turn, "turn_trigger": trigger, **attribution}
        self.event(when, "task_started", **about)
        self.add(when, "turn_context", {"turn_id": turn, "cwd": self.cwd, "model": self.model, "user_instructions": "SECRET"})
        if text:
            # What Codex adds itself has the same role as the prompt.
            self.item(when, "message", role="user", content=[{"type": "input_text", "text": "<environment_context>SECRET"}])
            self.item(when, "message", role="user", content=[{"type": "input_text", "text": text}])
            if self.records:
                self.done(when, "UserMessage", id=f"item-{turn}", content=[{"type": "text", "text": text}])
            else:
                self.event(when, "user_message", message=text)

    def end(self, when, **about):
        self.event(when, "task_complete", turn_id=self.turn, last_agent_message=None,
                   **({"completed_at": EPOCH_SECONDS + when} if self.records else {}), **about)

    def abort(self, when, reason="interrupted"):
        self.event(when, "turn_aborted", turn_id=self.turn, reason=reason, completed_at=EPOCH_SECONDS + when)

    def says(self, when, text):
        self.item(when, "message", role="assistant", content=[{"type": "output_text", "text": text}])

    def thinks(self, when):
        self.item(when, "reasoning", summary=[], encrypted_content="SECRET thoughts")

    def calls(self, when, call_id, name="exec_command", arguments='{"cmd":"ls"}', kind="function_call", **about):
        given = {"arguments": arguments} if kind == "function_call" else {"input": arguments}
        self.item(when, kind, name=name, call_id=call_id, **given, **about)

    def gives(self, when, call_id, output, kind="function_call_output"):
        self.item(when, kind, call_id=call_id, output=output)

    def used(self, when, response, usage, model=None, total=None):
        """A call to the model ended: its own record, and then the running total."""
        names = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens")
        self.total = [a + usage[name] for a, name in zip(self.total, names)]
        if self.records:
            self.written = [a + usage[name] for a, name in zip(self.written, names)]
            self.add(when, "token_usage_record", {
                "thread_id": self.thread, "turn_id": self.turn, "session_id": self.thread, "root_turn_id": self.root,
                "response_id": response, "model": model or self.model, "usage": usage, "turn_token_usage": usage,
                "thread_token_usage": codex_usage(*self.written)}, 100)
        self.counted(when, usage)

    def counted(self, when, last):
        self.event(when, "token_count", info={"total_token_usage": codex_usage(*self.total), "last_token_usage": last,
                                              "model_context_window": 272000}, rate_limits=None)

    def write(self, tail="", rows=None):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lines = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows or self.rows)
        self.path.write_text("".join(lines) + tail, encoding="utf-8")


def codex_import(home, thread, when, turns=2, **about):
    """A session of another agent, as the desktop app copies it. All of it has the time of the import."""
    copy = Rollout(home, thread, when, **{"originator": "Codex Desktop", "source": "vscode", "history_mode": "legacy", **about})
    for number in range(1, turns + 1):
        turn, began = f"external-import-turn-{number}", EPOCH_SECONDS - 9000 + 60 * number
        copy.event(when, "task_started", turn_id=turn, started_at=began)
        copy.event(when, "user_message", message="SECRET question for another agent")
        copy.item(when, "message", role="user", content=[{"type": "input_text", "text": "SECRET question for another agent"}])
        copy.event(when, "agent_message", message="SECRET answer")
        copy.says(when, "SECRET answer")
        if number == turns:
            copy.event(when, "agent_message", message="<EXTERNAL SESSION IMPORTED>")
            # Codex guesses it from the length of the text. What follows is added to it.
            guess = {**codex_usage(0, 0, 0, 0), "total_tokens": 77}
            copy.event(when, "token_count", info={"total_token_usage": guess, "last_token_usage": guess}, rate_limits=None)
        copy.event(when, "task_complete", turn_id=turn, last_agent_message=None, started_at=began)
    return copy


def codex_goes_on(copy, when, turn="turn-own", usage=None, records=True):
    """The user goes on with a copied session in the app, which adds to the same file."""
    usage, copy.records = usage or codex_usage(10, 0, 0, 1), records
    copy.begin(when, turn, trigger=None)
    # The first row once more.
    copy.rows.append({**copy.rows[0], "timestamp": at(when), "ordinal": len(copy.rows)})
    copy.event(when, "user_message", message="Go on")
    copy.settings(when, "default")
    copy.item(when, "additional_tools", role="developer", tools=[{"name": "SECRET"}])
    copy.add(when, "world_state", {"state": "SECRET"})
    copy.says(when + 1, "Went on.")
    copy.used(when + 2, f"resp_{turn}", usage)
    copy.end(when + 3)


def codex_imports(home, *threads, when=0, unit=1000):
    """The list that the app keeps of them."""
    (Path(home) / "external_agent_session_imports.json").write_text(json.dumps({"records": [{
        "source_path": f"/SECRET/{thread}.jsonl", "content_sha256": "0" * 64, "imported_thread_id": thread,
        "imported_at": (EPOCH_SECONDS + when) * unit, "source_modified_at": EPOCH_SECONDS, "connector_names": [], "title": "SECRET title"}
        for thread in threads], "detected_connector_records": []}, indent=2), encoding="utf-8")


def make_codex(home):
    demo = Rollout(home, DEMO, 0)
    demo.settings(0, "default")
    demo.begin(1, "turn-a", "Größe prüfen ✓")
    demo.thinks(2)
    demo.says(2, "Looking.")
    demo.calls(3, "call_1")
    demo.calls(3, "call_2", "read", '{"path":"a.txt"}', namespace="mcp__files")
    demo.used(3, "resp_a1", codex_usage(1200, 1000, 50, 40, 10))
    demo.done(5, "CommandExecution", id="call_1", status="failed", exit_code=2)
    demo.gives(5, "call_1", "ls: cannot open")
    demo.gives(6, "call_2", [{"type": "input_text", "text": "one"}, {"type": "input_image", "image_url": "data:"}])
    # The reviewer looks at the next command instead of the user. It can end after the turn goes on.
    demo.event(7, "raw_response_completed", response_id="resp_r1", guardian={"parent_turn_id": "turn-a", "model": "codex-auto-review"},
               token_usage=codex_usage(300, 100, 0, 5))
    demo.says(8, "Two files.")
    demo.used(8, "resp_a2", codex_usage(1400, 1200, 0, 20))
    # Rate limits change, and the same total is written down again.
    demo.counted(8, codex_usage(1400, 1200, 0, 20))
    demo.end(9)
    # Fast, and more than 272,000 tokens.
    demo.settings(20, "priority")
    demo.begin(20, "turn-b", "Read everything")
    demo.says(25, "A lot.")
    demo.used(25, "resp_b1", codex_usage(300_000, 200_000, 0, 100))
    demo.settings(26, "flex")
    demo.used(30, "resp_b2", codex_usage(1000, 0, 0, 10))
    demo.settings(30)
    demo.calls(31, "call_1", arguments='{"cmd":"sleep 9"}')
    demo.used(31, "resp_b3", codex_usage(1100, 0, 0, 10), "made-up-model")
    demo.abort(33)
    # The model failed.
    demo.begin(40, "turn-c", "Again")
    demo.end(42, error={"message": "SECRET error", "codex_error_info": "other"})
    # The user asked for a summary, which is not a turn. Its tokens count.
    demo.begin(50, "turn-compact", trigger=None)
    demo.used(53, "resp_s1", codex_usage(2000, 0, 0, 300))
    demo.add(53, "compacted", {"message": "SECRET summary"})
    demo.end(53)
    # A command of the user, without a model.
    demo.begin(55, "turn-shell", trigger=None)
    demo.end(56)
    # Codex went on by itself. This provider gives every answer the same id, and its numbers contradict each other.
    demo.begin(60, "turn-d", trigger="goal")
    demo.calls(61, "call_0")
    demo.used(61, "resp_0", codex_usage(100, 0, 0, 5))
    demo.gives(62, "call_0", "a")
    demo.calls(63, "call_0")
    demo.used(63, "resp_0", codex_usage(110, 0, 0, 5))
    demo.gives(64, "call_0", "b")
    demo.used(65, "resp_0", codex_usage(10, 50, 0, 5))
    demo.end(66)
    copied = list(demo.rows)
    demo.begin(90, "turn-e", "And now?")
    demo.calls(91, "call_9")
    demo.write('[]\n{"type":"event_msg","payload":null}\n{"timestamp":"2026-01-02T03:01:32.000Z","type":"event_')

    # T3 Code runs it, and the model writes code that calls the tools.
    code = Rollout(home, CODE, 100, originator="T3 Code", source="vscode", cwd="/work/api")
    code.begin(101, "turn-f", "Search the web", trigger=None, initiating_agent_path=None)
    code.item(102, "web_search_call", id="ws_1", status="completed", action={"type": "search", "query": "made up"})
    code.calls(103, "call_x", "exec", "await tools.exec_command({cmd: 'false'})", "custom_tool_call")
    code.used(103, "resp_f1", codex_usage(500, 0, 400, 30), "gpt-5.5")
    code.done(105, "CommandExecution", id="exec-1", status="failed", exit_code=1)
    code.gives(105, "call_x", "exit 1", "custom_tool_call_output")
    code.says(107, "Nothing.")
    code.used(107, "resp_f2", codex_usage(600, 500, 0, 10), "gpt-5.5")
    code.end(108)
    code.write()

    # A fork begins with the rows of the other thread, all with the time at which it was made.
    branch = Rollout(home, BRANCH, 200, records=True, forked_from_id=DEMO, history_mode="legacy", originator="codex_exec", source="exec")
    branch.rows += [{**row, "timestamp": at(200)} for row in copied
                    if row["payload"].get("type") != "raw_response_completed"]
    branch.begin(90, "turn-e", "And now?")
    branch.rows = [{**row, "timestamp": at(200)} for row in branch.rows]
    # It cuts off the turn that the other thread still works on.
    branch.abort(200)
    branch.begin(201, "turn-g", "Try it another way", trigger="exec")
    branch.says(203, "Done.")
    branch.used(203, "resp_g1", codex_usage(700, 0, 0, 7))
    branch.end(204)
    branch.write()

    helper = Rollout(home, HELPER, 110, session_id=CODE, parent_thread_id=CODE, agent_role="explorer", thread_source="subagent",
                     source={"subagent": {"thread_spawn": {"parent_thread_id": CODE, "depth": 1}}}, originator="T3 Code")
    helper.begin(111, "turn-h", trigger=None, root="turn-f", parent_turn_id="turn-f")
    helper.calls(112, "call_y")
    helper.used(112, "resp_h1", codex_usage(800, 0, 0, 8))
    helper.gives(113, "call_y", "ok")
    helper.end(114)
    helper.write()

    # The reviewer has a file too, with the same answer as the thread that asked for it.
    review = Rollout(home, REVIEW, 6, session_id=DEMO, parent_thread_id=DEMO, thread_source="guardian_review",
                     source={"subagent": {"other": "guardian"}}, model="codex-auto-review")
    review.begin(6, "turn-i", trigger="guardian_review", root="turn-a", parent_turn_id="turn-a")
    review.used(7, "resp_r1", codex_usage(300, 100, 0, 5))
    review.end(7)
    review.write()

    # An older version only has the running total.
    old = Rollout(home, EARLIER, 300, "archived_sessions", "codex_vscode", "vscode", "/work/old", "gpt-5.4", records=False)
    old.begin(301, "turn-j", "Write a note")
    old.calls(303, "call_z", "shell", '{"command":["ls"]}')
    old.used(303, None, codex_usage(1000, 600, 0, 50, 20))
    old.gives(305, "call_z", "a.txt")
    old.counted(305, codex_usage(1000, 600, 0, 50, 20))
    old.says(307, "Noted.")
    old.used(307, None, codex_usage(1100, 1000, 0, 30))
    # The prompt was too long. Codex then writes the size of the window as the total, which nobody used.
    old.total = [0] * 5
    old.event(308, "token_count", info={"total_token_usage": {**codex_usage(0, 0, 0, 0), "total_tokens": 272000},
                                        "last_token_usage": {**codex_usage(0, 0, 0, 0), "total_tokens": 1000}})
    old.end(309)
    old.write()

    # The desktop app says that its source is an editor.
    luna = Rollout(home, APP, 500, originator="Codex Desktop", source="vscode", cwd="/work/app", model="gpt-6-luna")
    luna.begin(501, "turn-l", "Hello, app")
    luna.calls(503, "call_l")
    luna.used(503, "resp_l1", codex_usage(1000, 0, 200, 50, 20))
    luna.gives(504, "call_l", "ok")
    luna.says(506, "Hello.")
    luna.used(506, "resp_l2", codex_usage(1300, 1000, 0, 10))
    luna.end(507)
    luna.write()

    # It also copies sessions of other agents, and lists them when all are written. Neither of these may give anything.
    codex_import(home, IMPORTED, 600).write()
    codex_import(home, UNLISTED, 601).write()
    # Only the turn after the copy may.
    went_on = codex_import(home, CONTINUED, 602, model="gpt-6-luna")
    codex_goes_on(went_on, 700, "turn-m", codex_usage(2000, 500, 0, 30, 5))
    went_on.write()
    codex_imports(home, IMPORTED, CONTINUED, when=605)

    # An answer that says nothing about its tokens, from another provider.
    app = Rollout(home, DESKTOP, 400, originator="Codex Desktop", source="vscode", provider="made-up-provider", cwd="relative")
    app.begin(401, "turn-k", "Hello")
    app.says(402, "Hi.")
    app.used(402, "resp_k1", codex_usage(0, 0, 0, 0))
    app.write()

    names = ((DEMO, "Old name"), (CODE, "Suche im Netz"), (DEMO, "Größe"))
    (Path(home) / "session_index.jsonl").write_text("".join(
        json.dumps({"id": thread, "thread_name": name, "updated_at": at(9)}, ensure_ascii=False) + "\n" for thread, name in names),
        encoding="utf-8")


def codex_events(home):
    source = Codex(home)
    return "".join(to_json(e) + "\n" for _, t in source.originals([source.read(p) for p in source.find()]) for e in t.events())


def write_codex():
    shutil.rmtree(CODEX, ignore_errors=True)
    make_codex(CODEX)
    (CODEX / "expected.jsonl").write_text(codex_events(CODEX), encoding="utf-8")


def copilot_session(number):
    return f"c0b17000-0000-4000-8000-{number:012}"


def copilot_usage(asked, cached, written, output, reasoning=None):
    found = {"inputTokens": asked, "cacheReadTokens": cached, "cacheWriteTokens": written, "outputTokens": output}
    return found if reasoning is None else {**found, "reasoningTokens": reasoning}


class CopilotLog:
    """The folder of one session of GitHub Copilot CLI, with what version 1.0.129 writes."""

    def __init__(self, home, number, when, client="github/cli", name=None, cwd="/work/demo", start=True):
        self.id, self.number = copilot_session(number), number
        self.folder = Path(home) / "session-state" / self.id
        self.path = self.folder / "events.jsonl"
        self.about = {"id": self.id, "cwd": cwd, "client_name": client, "last_client_name": client, "name": name, "fork_count": 0}
        self.rows, self.made, self.used = [], 0, {}
        self.turn = self.usage_id = None
        self.provider = {"id": "copilot", "kind": "copilot", "label": "GitHub Copilot"}
        if start:
            self.start(when)

    def add(self, when, kind, data, agent=None, millis=0, **more):
        self.made += 1
        row = {"type": kind, "data": data, "id": f"{self.number:08}-0000-4000-8000-{self.made:012}", "timestamp": at(when, millis),
               "parentId": None, **more}
        self.rows.append({**row, "agentId": agent} if agent else row)

    def start(self, when):
        self.add(when, "session.start", {"sessionId": self.id, "version": 1, "producer": "copilot-agent", "copilotVersion": "1.0.129",
                                         "startTime": at(when), "context": {"cwd": self.about["cwd"]}})
        self.add(when, "system.message", {"role": "system", "content": "SECRET instructions"})

    def resume(self, when, **more):
        self.add(when, "session.resume", {"resumeTime": at(when), "eventCount": len(self.rows), "context": {"cwd": self.about["cwd"]},
                                          "alreadyInUse": False, **more})

    def asks(self, when, turn, text, agent=None, **more):
        """A prompt, and the start of the first loop."""
        if not agent:
            self.turn = turn
        self.add(when, "user.message", {"content": text, "transformedContent": f"SECRET {text}", "delivery": "idle", "interactionId": turn,
                                        "turnId": "0", **more}, agent)
        if more.get("delivery") != "steering":
            self.loops(when, turn, agent=agent)

    def loops(self, when, turn=None, number=0, agent=None):
        self.add(when, "assistant.turn_start", {"turnId": str(number), "interactionId": turn or self.turn}, agent)

    def used_tokens(self, when, usage, model="gpt-6.2-sol", agent=None, session=None, usage_id=None, stop="stop", duration=1500):
        session = session or self.id
        self.used[session] = number = self.used.get(session, 0) + 1
        self.usage_id = usage_id or f"resp_{session[-1]}_{number}"
        about = {"accounting": {"sourceSessionId": session, "sequence": number, "usageId": self.usage_id}, "model": model,
                 "aiCreditsStatus": "complete", "copilotUsage": {"totalNanoAiu": 123456}, "cost": 1, "duration": duration,
                 "finishReason": stop, **usage}
        self.add(when, "session.usage_record", {"usage": {**about, "provider": self.provider} if self.provider else about}, agent)

    def says(self, when, text="", *tools, agent=None, turn=None):
        """A reply. `tools` has (id, name, arguments) of what it asks for."""
        self.add(when, "assistant.message", {
            "content": text, "toolRequests": [{"toolCallId": i, "name": name, "arguments": asked} for i, name, asked in tools],
            "interactionId": turn or self.turn, "turnId": "0", "apiCallId": self.usage_id}, agent, millis=5)
        for i, name, asked in tools:
            self.add(when, "tool.execution_start", {"toolCallId": i, "toolName": name, "arguments": asked, "turnId": "0"}, agent, millis=10)

    def gives(self, when, call_id, text=None, error=None, agent=None, turn=None):
        about = {"error": {"message": error}} if error else {"result": {"content": text}}
        self.add(when, "tool.execution_complete", {
            "toolCallId": call_id, "interactionId": turn or self.turn, "success": error is None, **about}, agent)

    def ends(self, when, agent=None):
        self.add(when, "assistant.turn_end", {"turnId": "0"}, agent, millis=20)

    def shuts(self, when):
        self.add(when, "session.shutdown", {"shutdownType": "routine", "totalPremiumRequests": 1})

    def write(self, tail="", name="events.jsonl"):
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / name).write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in self.rows) + tail, encoding="utf-8")
        (self.folder / "workspace.yaml").write_text(
            "".join(f"{key}: {value}\n" for key, value in self.about.items() if value is not None), encoding="utf-8")


COPILOT_DEMO, COPILOT_FORK, COPILOT_ROTATED, COPILOT_IDE, COPILOT_EMPTY = map(copilot_session, range(1, 6))


def make_copilot(home):
    demo = CopilotLog(home, 1, 0, name="Größe prüfen ✓")
    demo.asks(1, "turn-a", "Größe prüfen ✓")
    demo.used_tokens(3, copilot_usage(1200, 1000, 50, 40, 10), stop="tool_calls")
    demo.says(3, "Looking.", ("call_1", "bash", {"command": "ls"}), ("call_2", "files-read", {"path": "a.txt"}))
    demo.gives(5, "call_1", error="ls: cannot open")
    demo.gives(6, "call_2", "one")
    demo.ends(6)
    demo.loops(6, number=1)
    demo.used_tokens(8, copilot_usage(1400, 1200, 0, 20, 0))
    demo.says(8, "Two files.")
    demo.ends(8)
    demo.add(8, "session.usage_checkpoint", {"totalNanoAiu": 246912, "totalPremiumRequests": 1})
    # The user writes more while the agent works. Its subagent gets the same id for a tool call as the agent.
    demo.asks(20, "turn-b", "Search everywhere")
    demo.used_tokens(21, copilot_usage(300_000, 200_000, 0, 100), stop="tool_calls")
    demo.says(21, "", ("call_1", "task", {"prompt": "Search"}))
    helper, own = "helper-1", copilot_session(99)
    demo.add(22, "subagent.started", {"toolCallId": "call_1", "agentName": "explore", "interactionId": "turn-b"}, helper)
    demo.asks(22, "turn-b", "Search", helper, source=f"agent-{demo.id}")
    demo.used_tokens(23, copilot_usage(800, 0, 0, 8), "claude-haiku-5.5", helper, own, stop="tool_calls")
    demo.says(23, "", ("call_1", "grep", {"pattern": "x"}), agent=helper, turn="turn-b")
    demo.gives(24, "call_1", "a.txt", agent=helper, turn="turn-b")
    demo.ends(24, helper)
    demo.loops(24, "turn-b", 1, helper)
    demo.used_tokens(25, copilot_usage(900, 800, 0, 9), "claude-haiku-5.5", helper, own)
    demo.says(25, "In a.txt.", agent=helper, turn="turn-b")
    demo.ends(25, helper)
    demo.add(25, "subagent.completed", {"toolCallId": "call_1", "agentName": "explore", "interactionId": "turn-b"}, helper)
    demo.gives(26, "call_1", "In a.txt.")
    demo.asks(26, "turn-b", "And in b.txt", delivery="steering", turnId="1")
    demo.ends(26)
    demo.loops(26, number=1)
    demo.used_tokens(28, copilot_usage(1000, 0, 0, 10), "made-up-model")
    demo.says(28, "Only there.")
    demo.ends(28)
    # The user stops it, so the tool has no end.
    demo.asks(40, "turn-c", "Wait")
    demo.used_tokens(41, copilot_usage(1000, 0, 0, 10), "mai-code-2-flash", stop="tool_calls")
    demo.says(41, "", ("call_9", "bash", {"command": "sleep 9"}))
    demo.add(43, "abort", {"reason": "user_initiated"})
    demo.ends(43)
    # The model failed.
    demo.asks(50, "turn-d", "Again")
    demo.ends(51)
    demo.add(51, "session.error", {"errorType": "query", "message": "SECRET error", "statusCode": 400, "turnId": "0"}, millis=30)
    # The user asked for a summary, which is not a turn. Its tokens count.
    demo.add(60, "session.compaction_complete", {
        "success": True, "summaryContent": "SECRET summary",
        "compactionTokensUsed": {"requestCount": 2, "model": "gpt-6.2-sol", "duration": 2000, **copilot_usage(2000, 0, 0, 300)}})
    # A command of the user, without a model.
    demo.add(62, "tool.user_requested", {"toolCallId": "own-1", "toolName": "local_shell", "arguments": {"command": "SECRET"}})
    demo.add(63, "tool.execution_complete", {"toolCallId": "own-1", "success": True, "result": {"content": "SECRET"}})
    # Copilot goes on by itself, and these numbers contradict each other.
    demo.asks(70, "turn-e", "Continue", isAutopilotContinuation=True)
    demo.used_tokens(71, copilot_usage(10, 50, 0, 5))
    demo.says(71, "Done.")
    demo.ends(71)
    copied = list(demo.rows)
    demo.asks(90, "turn-f", "And now?")
    demo.used_tokens(91, copilot_usage(1000, 500, 0, 10))
    demo.write('[]\n{"type":"user.message","data":null}\n{"type":"assistant.mess')

    # A fork begins with the rows of the other session, and only its first row is its own.
    fork = CopilotLog(home, 2, 200, name="'It''s: another'")
    fork.rows = [{**copied[0], "data": {**copied[0]["data"], "sessionId": fork.id}, "timestamp": at(200)}, *copied[1:]]
    # It was made while the agent worked.
    fork.asks(90, "turn-f", "And now?")
    fork.resume(201)
    fork.asks(202, "turn-g", "Try it another way")
    fork.used_tokens(203, copilot_usage(700, 0, 0, 7))
    fork.says(203, "Done.")
    fork.ends(203)
    fork.shuts(204)
    fork.write()

    # The user has turned on that large files are split. What moved leaves a copy, without what the calls used.
    split = CopilotLog(home, 3, 300, cwd="/work/api", name='"Two: \\"parts\\""')
    split.asks(301, "turn-h", "First")
    split.used_tokens(302, copilot_usage(3000, 1000, 1000, 50), "claude-sonnet-4.6")
    split.says(302, "One.")
    split.ends(302)
    moved = list(split.rows)
    split.write(name="events.1.jsonl")

    def goes_on(previous):
        split.rows = []
        split.add(310, "session.journal_link", {"version": 1, "sessionId": split.id, "previousFile": previous})
        split.rows += [{**row, "checkpoint": True} for row in moved if row["type"] != "session.usage_record"]

    goes_on("events.1.jsonl")
    # The computer stopped while a tool was running. Nobody knows when that ended.
    split.asks(311, "turn-i", "Second")
    split.used_tokens(312, copilot_usage(3100, 3000, 0, 20), "claude-sonnet-4.6", stop="tool_calls")
    split.says(312, "", ("call_1", "bash", {"command": "sleep 99"}))
    moved += split.rows[len(moved):]
    split.write(name="events.2.jsonl")
    goes_on("events.2.jsonl")
    split.resume(320)
    split.add(320, "tool.execution_complete", {"toolCallId": "call_1", "model": "resumed", "interactionId": "resume", "success": False,
                                               "error": {"message": "Tool execution was interrupted", "code": "interrupted"}})
    split.asks(321, "turn-j", "Third")
    split.used_tokens(322, copilot_usage(3200, 3100, 0, 10), "claude-sonnet-4.6")
    split.says(322, "Three.")
    split.ends(322)
    split.write()

    # An editor, with a model that the user brought. Nobody says for how long its cache keeps a prompt.
    ide = CopilotLog(home, 4, 400, client="vscode-agent-host", cwd="relative")
    ide.provider = None
    ide.asks(401, "turn-k", "Hello")
    ide.used_tokens(402, copilot_usage(500, 0, 400, 30), "claude-sonnet-5-6", usage_id="msg_0", stop="tool_calls")
    ide.says(402, "", ("call_0", "view", {"path": "a"}))
    ide.gives(403, "call_0", "a")
    ide.ends(403)
    ide.loops(403, number=1)
    ide.used_tokens(404, copilot_usage(600, 400, 0, 10), "claude-sonnet-5-6", usage_id="msg_0", stop="tool_calls")
    ide.says(404, "", ("call_0", "view", {"path": "b"}))
    ide.gives(405, "call_0", "b")
    ide.ends(405)
    ide.loops(405, number=2)
    ide.used_tokens(406, copilot_usage(0, 0, 0, 0), "claude-sonnet-5-6", usage_id="msg_0")
    ide.says(406, "Hi.")
    ide.ends(406)
    # Another agent wrote this prompt.
    ide.asks(410, "turn-l", "Report", agentAuthored=True)
    ide.shuts(411)
    ide.write()

    # It was opened and never used.
    CopilotLog(home, 5, 500).write()


def copilot_events(home):
    source = CopilotCli(home)
    return "".join(to_json(e) + "\n" for _, t in source.originals([source.read(p) for p in source.find()]) for e in t.events())


def write_copilot():
    shutil.rmtree(COPILOT, ignore_errors=True)
    make_copilot(COPILOT)
    (COPILOT / "expected.jsonl").write_text(copilot_events(COPILOT), encoding="utf-8")


# Gemini CLI. One file for each session and each subagent, below a folder for each project.

def gemini_id(number):
    return f"{number:08}-0000-4000-8000-000000000000"


G_DEMO, G_TEAM, G_IMPORT, G_OLD, G_SHORT, G_FIND, G_CHECK = map(gemini_id, range(1, 8))
G_MODEL = "gemini-3.5-flash-lite"


def gemini_usage(asked, cached, output, thoughts=0, tool=0):
    return {"input": asked, "output": output, "cached": cached, "thoughts": thoughts, "tool": tool,
            "total": asked + output + thoughts + tool}


def gemini_result(tool_id, name, output, key="output"):
    return [{"functionResponse": {"id": tool_id, "name": name, "response": {key: output}}}]


class Chat:
    """A session, written the way Gemini CLI 0.74.1 does."""

    def __init__(self, home, session, when, folder="demo", cwd="/work/demo", parent=None, **about):
        self.project = home / "tmp" / folder
        self.cwd, chats = cwd, self.project / "chats"
        self.path = chats / parent / f"{session}.jsonl" if parent else \
            chats / f"session-{at(when)[:16].replace(':', '-')}-{session[:8]}.jsonl"
        self.header = {"sessionId": session, "projectHash": hashlib.sha256((cwd or "/work/gone").encode()).hexdigest(),
                       "startTime": at(when), "lastUpdated": at(when), "kind": "subagent" if parent else "main", **about}
        self.rows, self.answers = [], {}

    def change(self, when, **values):
        self.rows.append({"$set": values or {"lastUpdated": at(when)}})

    def say(self, kind, row_id, when, content, **more):
        """One message. What is new is always followed by the time."""
        row = {"id": row_id, "timestamp": at(when), "type": kind, "content": content, **more}
        self.rows.append(row)
        self.change(when)
        return row

    def context(self, when):
        # Its id comes from its text, so every session of a project has the same one.
        self.say("user", "context", when, [{"text": "<session_context>\nSECRET context\n</session_context>"}])

    def ask(self, row_id, when, text, **more):
        self.say("user", row_id, when, [{"text": text}], **more)

    def answer(self, row_id, when, text="", usage=None, model=G_MODEL, tools=()):
        """`tools` are (id, name, arguments). They come a moment after the answer, in a new copy of it."""
        row = self.say("gemini", row_id, when, text, thoughts=[{"subject": "SECRET", "description": "thought", "timestamp": at(when)}],
                       tokens=usage, model=model)
        self.answers[row_id] = row
        if tools:
            row = self.again(row_id, toolCalls=[
                {"id": tool_id, "name": name, "args": args, "status": "scheduled", "timestamp": at(when), "displayName": name,
                 "description": "SECRET description", "renderOutputAsMarkdown": False} for tool_id, name, args in tools])
        return row

    def again(self, row_id, **more):
        self.answers[row_id] = {**self.answers[row_id], **more}
        self.rows.append(self.answers[row_id])
        return self.answers[row_id]

    def end(self, row_id, when, results, returned=True, **more):
        """The tools of an answer end. `results` are {id: (status, output)}."""
        tools, parts = [], []
        for tool in self.answers[row_id]["toolCalls"]:
            if tool["id"] in results:
                status, output = results[tool["id"]]
                result = gemini_result(tool["id"], tool["name"], output, "output" if status == "success" else "error")
                tool = {**tool, "status": status, "timestamp": at(when), "result": result, "resultDisplay": "SECRET display", **more}
                parts += result
            tools.append(tool)
        self.again(row_id, toolCalls=tools)
        if returned:
            self.say("user", f"{row_id}-back", when, parts)

    def shorten(self, when, number, kept=()):
        """The conversation is summarised. What is left of it is written again, with new ids and the time of now."""
        before = [row["id"] for row in self.rows if row.get("type") in ("user", "gemini")]
        self.change(when, sessionId=self.header["sessionId"])
        copies = [("user", "SECRET summary"), ("gemini", "Got it. Thanks for the additional context!"), *kept]
        for place, (kind, text) in enumerate(copies):
            self.rows.append({"id": f"copy-{number}-{place}", "timestamp": at(when), "type": kind, "content": [{"text": text}]})
        self.rows.append({"$patch": {"removeIds": list(dict.fromkeys(before))}})
        self.change(when)

    def write(self, tail=""):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.cwd:
            (self.project / ".project_root").write_text(self.cwd, encoding="utf-8")
        lines = [json.dumps(row, ensure_ascii=False) + "\n" for row in (self.header, *self.rows)]
        self.path.write_text("".join(lines) + tail, encoding="utf-8")
        return self.path

    def write_old(self):
        """One JSON object, with the newest copy of each message, as older versions did."""
        messages = {row["id"]: row for row in self.rows if "type" in row}
        path = self.path.with_suffix(".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**self.header, "messages": list(messages.values())}, ensure_ascii=False, indent=2), encoding="utf-8")
        return path


def gemini_copy(chat, home, session, when):
    """What `--session-file` makes of a session: a new one that begins with the same messages."""
    copy = Chat(home, session, when)
    copy.path = copy.path.with_name(f"session-1767322800000-{session[:8]}.jsonl")
    copy.rows = [{"id": "import-1", "timestamp": at(when), "type": "info", "content": "SECRET path"}]
    copy.rows += {row["id"]: row for row in chat.rows if "type" in row}.values()
    copy.change(when, sessionId=session)
    return copy


def make_gemini(home):
    """Sessions of Gemini CLI, with what goes wrong in practice. SECRET marks what must never be kept."""
    demo = Chat(home, G_DEMO, 0)
    demo.context(1)
    demo.ask("p1", 2, "SECRET file\nGröße prüfen ✓", displayContent=[{"text": "Größe prüfen ✓"}])
    demo.answer("a1", 4, "Looking.", gemini_usage(1000, 0, 40, 10), tools=[("t1", "run_shell_command", {"command": "ls"})])
    demo.end("a1", 7, {"t1": ("success", "one\ntwo")})
    # What the search read is not in the prompt. Its own model call is not written down.
    demo.answer("a2", 9, "", gemini_usage(1200, 1000, 20, 5, 300), tools=[
        ("t2", "google_web_search", {"query": "größe"}), ("t3", "read_file", {"file_path": "gone"})])
    demo.end("a2", 12, {"t2": ("success", "found"), "t3": ("error", "no such file")})
    demo.answer("a3", 14, "Done ✓", gemini_usage(1500, 1200, 8))
    # Esc, before there was an answer. Gemini CLI takes the request back.
    demo.ask("p2", 20, "never mind")
    demo.rows.append({"$rewindTo": "p2"})
    demo.change(21)
    # The user refused the tool.
    demo.ask("p3", 30, "remove it")
    demo.answer("a4", 32, "", gemini_usage(1600, 1500, 9), tools=[("t4", "run_shell_command", {"command": "rm x"})])
    demo.end("a4", 35, {"t4": ("cancelled", "the user said no")})
    # A command that the user ran. It is only context for what comes next.
    demo.ask("shell", 38, "I ran the following shell command: SECRET")
    demo.ask("p4", 40, "a long one")
    demo.answer("a5", 42, "", gemini_usage(250_000, 0, 10), "gemini-3.1-pro-preview", [("t5", "read_file", {"file_path": "a"})])
    demo.end("a5", 43, {"t5": ("success", "text")}, returned=False)
    demo.shorten(50, 1, [("user", "SECRET a long one"), ("gemini", "SECRET copy")])
    demo.say("user", "a5-back", 51, gemini_result("t5", "read_file", "text"))
    # No price, an answer with nothing in it, and numbers that contradict each other.
    demo.answer("a6", 53, "", gemini_usage(900, 0, 10), "made-up-model", [("t6", "list_directory", {})])
    demo.end("a6", 54, {"t6": ("success", "")})
    demo.rows.append({"id": "a7", "timestamp": at(55), "type": "gemini", "content": [], "thoughts": [], "tokens": gemini_usage(950, 0, 0)})
    demo.change(55)
    demo.ask("nudge", 56, "[System: You successfully executed a tool but returned an empty response. SECRET]")
    demo.answer("a8", 58, "Yes.", gemini_usage(10, 50, 1))
    demo.change(59, summary="Größe")
    # It still runs.
    demo.ask("p5", 60, "and now?")
    demo.answer("a9", 62, "", gemini_usage(1000, 0, 5), tools=[("t7", "run_shell_command", {"command": "sleep 9"})])
    demo.write('[]\n\n{"id":"a10","timest')

    team = Chat(home, G_TEAM, 100, "api", "/work/api")
    team.context(101)
    team.ask("p6", 102, "find it")
    team.answer("b1", 104, "", gemini_usage(2000, 0, 30), "gemini-3-flash-preview", [
        ("t1", "invoke_agent", {"agent_name": "codebase_investigator", "prompt": "find it"}),
        ("t2", "invoke_agent", {"agent_name": "generalist", "prompt": "check it"})])
    # The first one has ended. The second one runs, and nothing says yet which of the files it has.
    team.end("b1", 115, {"t1": ("success", "here")}, returned=False)
    team.again("b1", toolCalls=[{**tool, **({"agentId": G_FIND} if tool["id"] == "t1" else {})} for tool in team.answers["b1"]["toolCalls"]])
    team.write()
    for session, when, text in ((G_FIND, 105, "SECRET task"), (G_CHECK, 106, "SECRET check")):
        helper = Chat(home, session, when, "api", "/work/api", parent=G_TEAM, directories=["/work/api"])
        helper.ask(f"{session[:8]}-p", when, text)
        helper.answer(f"{session[:8]}-a", when + 3, "", gemini_usage(700, 100, 7), tools=[("t1", "read_file", {"file_path": "b"})])
        helper.end(f"{session[:8]}-a", when + 4, {"t1": ("success", "b")})
        helper.answer(f"{session[:8]}-b", when + 8, "", gemini_usage(800, 700, 9), tools=[("t2", "complete_task", {"result": "here"})])
        helper.end(f"{session[:8]}-b", when + 8, {"t2": ("success", "here")})
        helper.write()

    # What was in the other session counts there. What the user added counts here.
    short = Chat(home, G_SHORT, 200)
    short.ask("p7", 202, "hello")
    short.answer("c1", 203, "Hi.", gemini_usage(100, 0, 2))
    short.ask("p8", 205, "go on")
    short.answer("c2", 206, "", gemini_usage(110, 0, 3), tools=[("t1", "list_directory", {})])
    short.write()
    imported = gemini_copy(short, home, G_IMPORT, 300)
    imported.ask("p9", 302, "once more")
    imported.answer("c3", 304, "Hi again.", gemini_usage(120, 100, 4), "gemini-2.5-pro")
    imported.write()

    # An older version, which did not write the folder down. The session went on in a newer one.
    old = Chat(home, G_OLD, 400, "0" * 64, None, summary="Old")
    old.say("user", "p10", 402, "an old one")
    old.answer("d1", 404, "", gemini_usage(300, 0, 6), "gemini-2.5-flash-lite", [("t1", "read_file", {"file_path": "c"})])
    old.end("d1", 405, {"t1": ("success", "c")})
    old.answer("d2", 407, "Old answer.", gemini_usage(400, 300, 7), "gemini-2.5-flash-lite")
    old.write_old()
    newer = Chat(home, G_OLD, 400, "0" * 64, None, summary="Old")
    newer.rows = list({row["id"]: row for row in old.rows if "type" in row}.values())
    newer.change(500, sessionId=G_OLD)
    newer.ask("p11", 501, "and a new one")
    newer.answer("d3", 503, "New answer.", gemini_usage(500, 400, 8))
    newer.write()
    # Not sessions.
    (old.path.parent / f"{old.path.name}.unreadable-1767322800000").write_text("SECRET")
    (home / "tmp" / "demo" / "logs.json").write_text('[{"message": "SECRET"}]')


def gemini_events(home):
    source = GeminiCli(home)
    return "".join(to_json(e) + "\n" for _, t in source.originals([source.read(p) for p in source.find()]) for e in t.events())


def gemini_record(event, when, **attributes):
    """A log record, `when` seconds after the first session began. Attribute names have __ for a dot."""
    time = at(int(when), round(when % 1 * 1000))
    values = {"event.name": event, "event.timestamp": time, **{name.replace("__", "."): v for name, v in attributes.items()}}
    return {"timeUnixNano": str(parse_time(time)), "body": {"stringValue": "SECRET body"}, "attributes": otlp_payloads.pairs(values)}


def gemini_response(session, when, role, usage, model=G_MODEL, prompt=None, took=1000):
    """The two records of one request. `usage` is from gemini_usage()."""
    about = {"session__id": session, "interactive": True, "user__email": "SECRET@example.invalid"}
    return [
        gemini_record("gemini_cli.api_response", when, **about, model=model, duration_ms=took, input_token_count=usage["input"],
                      output_token_count=usage["output"], cached_content_token_count=usage["cached"],
                      thoughts_token_count=usage["thoughts"], tool_token_count=usage["tool"], total_token_count=usage["total"],
                      prompt_id=prompt or f"{session}########1", status_code=200, finish_reasons=["stop"], role=role),
        gemini_record("gen_ai.client.inference.operation.details", when, **about, gen_ai__usage__input_tokens=usage["input"],
                      gen_ai__usage__output_tokens=usage["output"], gen_ai__request__model=model),
    ]


def gemini_request(*records):
    return otlp_payloads.logs(*records, service="gemini-cli")


def gemini_repeated(home):
    """The records of the calls that are in the files too."""
    records = []
    for path in sorted(home.glob("tmp/*/chats/**/*.jsonl")):
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            with suppress(ValueError):
                rows.append(json.loads(line))
        header, calls = rows[0], {}
        for row in rows:
            # A session that was copied or went on begins with answers from before. Those were not requested again.
            if isinstance(row, dict) and row.get("model") and row["timestamp"] >= header["startTime"]:
                calls[row["id"]] = row
        helper = header["kind"] == "subagent"
        for row in calls.values():
            records += gemini_response(
                path.parent.name if helper else header["sessionId"], (parse_time(row["timestamp"]) - parse_time(at(0))) / otlp_payloads.SECOND,
                "subagent" if helper else "main", row["tokens"], row["model"], f"{path.stem}#0" if helper else None)
    return records


def gemini_helpers():
    """The records of calls that are in no file: those that Gemini CLI makes for itself."""
    return [
        # It picks a model before it writes the request of the user down.
        *gemini_response(G_DEMO, 1.5, "utility_router", gemini_usage(400, 0, 6, 20), took=900),
        *gemini_response(G_DEMO, 11, "utility_tool", gemini_usage(60, 0, 70, 0, 900), "gemini-3-flash-preview"),
        *gemini_response(G_DEMO, 46, "utility_compressor", gemini_usage(250_100, 1000, 300), took=3000),
        # The second request checks the summary.
        *gemini_response(G_DEMO, 49, "utility_compressor", gemini_usage(250_500, 250_000, 310), took=2000, prompt=f"{G_DEMO}-verify"),
        *gemini_response(G_TEAM, 109, "utility_tool", gemini_usage(50, 0, 5), "gemini-3-flash-preview", f"{G_FIND}#0"),
        # The check of a command. Its role is wrong, but no subagent ran.
        *gemini_response(G_TEAM, 103, "subagent", gemini_usage(80, 0, 8), "gemini-2.5-flash", "conseca-policy-generation"),
    ]


def gemini_failed():
    """An answer that Gemini CLI could not use, so it asked again. It looks like the answer that is in the file."""
    return [
        *gemini_response(G_DEMO, 13, "main", gemini_usage(1500, 1200, 3)),
        gemini_record("gemini_cli.chat.content_retry", 13, session__id=G_DEMO, attempt_number=0, error_type="MALFORMED_FUNCTION_CALL",
                      retry_delay_ms=500, model=G_MODEL),
        gemini_record("gemini_cli.api_error", 13.2, session__id=G_DEMO, model=G_MODEL, role="main", error="SECRET", duration_ms=5),
    ]


def gemini_outfile(*records):
    """The same log records as Gemini CLI writes them to a file, with the spans and metrics that it writes there too."""
    resource = {"_rawAttributes": [["service.name", "gemini-cli"], ["process.command_args", ["gemini", "-p", "SECRET prompt"]]],
                "_asyncAttributesPending": False}
    about = {"resource": resource, "instrumentationScope": {"name": "gemini-cli"}}
    span = {**about, "name": "llm_call", "attributes": {"gen_ai.system_instructions": "SECRET\n{\n}\n gemini_cli.api_response"}}
    metric = {"resource": resource, "scopeMetrics": [{"scope": {"name": "gemini-cli"}, "metrics": []}]}
    rows = [span, metric]
    for log in decode("logs", json.dumps(gemini_request(*records)).encode(), True):
        rows.append({**about, "attributes": log.attributes, "_hrTime": [*divmod(log.end_ns, otlp_payloads.SECOND)], "_body": log.body,
                     "_isReadonly": True, "_logRecordLimits": {"attributeCountLimit": 128}})
    return [json.dumps(row, indent=2, ensure_ascii=False) + "\n" for row in rows]


def received(payload, folder, chosen=None):
    """Save an OTLP request as the receiver does. Return what it left out, and the source that reads it."""
    signal = {"resourceLogs": "logs", "resourceSpans": "traces"}[next(iter(payload))]
    batch = Batch(chosen or {}, "full", parse_time(at(0)) + 3600 * otlp_payloads.SECOND)
    batch.add(signal, decode(signal, json.dumps(payload).encode(), True))
    spool = Spool(folder)
    spool.prepare()
    spool.add(batch)
    return batch, OtlpSource(folder)


def telemetry_events(payload):
    with tempfile.TemporaryDirectory() as folder:
        _, source = received(payload, Path(folder) / "otlp")
        return "".join(to_json(e) + "\n" for path in source.find() for e in source.read(path, "full").events())


def write_gemini():
    shutil.rmtree(GEMINI, ignore_errors=True)
    make_gemini(GEMINI)
    sent = gemini_request(*gemini_repeated(GEMINI), *gemini_failed(), *gemini_helpers())
    # One record on each line.
    text = json.dumps(sent).replace('{"timeUnixNano"', '\n{"timeUnixNano"')
    (GEMINI / "telemetry.json").write_text(text + "\n", encoding="utf-8")
    texts = gemini_outfile(*gemini_repeated(GEMINI), *gemini_failed(), *gemini_helpers())
    # One session was killed while it wrote, and another is still writing.
    texts.insert(5, "".join(texts[4].splitlines(True)[:9]))
    (GEMINI / "outfile.log").write_text("".join(texts) + "".join(texts[-1].splitlines(True)[:12]), encoding="utf-8")
    (GEMINI / "expected-telemetry.jsonl").write_text(telemetry_events(sent), encoding="utf-8")
    (GEMINI / "expected.jsonl").write_text(gemini_events(GEMINI), encoding="utf-8")


def main_():
    # Never read a developer's prices.json.
    use_prices(None)
    write_acp()
    write_sdk()
    write_codex()
    write_copilot()
    write_gemini()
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
