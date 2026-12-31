"""Write the made-up transcripts in tests/fixtures.

    PYTHONPATH=src python3 tests/make_fixtures.py

It also rewrites each expected.jsonl, which any other implementation of the parser must
reproduce byte for byte. Read the difference before committing it.
"""

import json
import shutil
from pathlib import Path

from stintd.antigravity import LOG, AntigravityAcp
from stintd.claude_transcript import find, read, remove_copies
from stintd.events import to_json
from stintd.pricing import use as use_prices

ROOT = Path(__file__).parent / "fixtures" / "claude"
# The folder that T3 Code keeps its Antigravity instances in.
ACP = Path(__file__).parent / "fixtures" / "antigravity-acp"
# The same path as in T3 Code's state, because it shows who made the folder.
ACP_SOURCE = ACP / "providers" / "antigravity"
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


def main_():
    # Never read a developer's prices.json.
    use_prices(None)
    write_acp()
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
