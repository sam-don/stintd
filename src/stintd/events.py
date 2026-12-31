"""What happened, in one shape for every agent. docs/events.md is the contract.

Times are whole nanoseconds and costs are whole nano-dollars, so every
implementation gets exactly the same numbers.
"""

import json
from dataclasses import asdict, dataclass, field, fields, replace

ORIGINS = ("human", "agent", "system", "unknown")
OUTCOMES = ("completed", "error", "interrupted")
CONTENT_MODES = ("metadata_only", "no_tool_content", "full")
DEFAULT_CONTENT = "metadata_only"
# Programs that run agents for the user.
ORCHESTRATORS = ("herdr", "t3code")
MAX_PROJECT = 4096


def clean_text(value):
    """Replace lone surrogates so SQLite can store the string."""
    if not isinstance(value, str):
        return value
    return value.encode("utf-8", "replace").decode("utf-8")


def clean_project(value):
    """An absolute path of at most 4,096 characters, or None when it is unknown.

    Lone surrogates are replaced first, because SQLite refuses them and would
    stop the whole save.
    """
    if not isinstance(value, str) or not value:
        return None
    value = clean_text(value)
    if not value or len(value) > MAX_PROJECT or not value.startswith("/"):
        return None
    return value


# Content fields are not stored in the history tables.
_HISTORY_SKIP = {"prompt", "title", "output", "input", "type"}


def clean_event(event):
    """Make every history text field safe to bind to SQLite."""
    changes = {}
    for item in fields(event):
        value = getattr(event, item.name)
        if item.name == "project":
            cleaned = clean_project(value)
            if cleaned != value:
                changes[item.name] = cleaned
        elif item.name not in _HISTORY_SKIP and isinstance(value, str):
            cleaned = clean_text(value)
            if cleaned != value:
                changes[item.name] = cleaned
    return replace(event, **changes) if changes else event


@dataclass(frozen=True)
class Tokens:
    """Buckets that never overlap, except reasoning, which is part of output."""

    input: int = 0
    cache_read: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    output: int = 0
    # None when the agent does not say.
    reasoning: int | None = 0

    @property
    def prompt(self):
        return self.input + self.cache_read + self.cache_write_5m + self.cache_write_1h

    @property
    def total(self):
        return self.prompt + self.output


@dataclass(frozen=True)
class Turn:
    """One request to the agent and everything it did in response."""

    agent: str
    session_id: str
    id: str
    origin: str
    start_ns: int
    end_ns: int
    # None while the turn may still be running.
    outcome: str | None = None
    # The program it ran in, such as cli or claude-desktop, when the agent says.
    client: str | None = None
    # What ran the agent, one of ORCHESTRATORS. Filled in when the event is saved.
    orchestrator: str | None = None
    # The full local folder, or None when the agent does not record one.
    project: str | None = None
    title: str | None = field(default=None, metadata={"content": True})
    prompt: str | None = field(default=None, metadata={"content": True})
    type: str = "turn"


@dataclass(frozen=True)
class ModelCall:
    agent: str
    session_id: str
    turn_id: str | None
    id: str
    model: str | None
    start_ns: int
    end_ns: int
    # False while more output or tool results may still arrive.
    complete: bool
    error: bool
    stop_reason: str | None
    # None when the agent does not record them.
    tokens: Tokens | None
    # How many requests this covers. More than one when the agent only records a sum.
    calls: int = 1
    # None when the model has no known price. Never zero by default.
    cost_nano_usd: int | None = None
    subagent_id: str | None = None
    subagent_name: str | None = None
    # The tool call that launched this subagent.
    parent_tool_id: str | None = None
    # Who served the model, when the agent can use several.
    provider: str | None = None
    client: str | None = None
    orchestrator: str | None = None
    project: str | None = None
    output: str | None = field(default=None, metadata={"content": True})
    type: str = "model_call"


@dataclass(frozen=True)
class ToolCall:
    agent: str
    session_id: str
    turn_id: str | None
    id: str
    # None when the agent does not say which one asked for it.
    model_call_id: str | None
    name: str
    start_ns: int
    # None while there is no result.
    end_ns: int | None
    error: bool
    input: str | None = field(default=None, metadata={"content": True})
    output: str | None = field(default=None, metadata={"content": True})
    type: str = "tool_call"


def without_content(event):
    """Remove session titles, prompts, replies, and tool data."""
    names = [f for f, spec in event.__dataclass_fields__.items() if spec.metadata.get("content")]
    return replace(event, **dict.fromkeys(names))


def filter_content(event, mode):
    """Keep only the content allowed by `mode`."""
    if mode == "full":
        return event
    if mode == "metadata_only":
        return without_content(event)
    if mode == "no_tool_content":
        return without_content(event) if event.type == "tool_call" else event
    raise ValueError(f"content must be one of {', '.join(CONTENT_MODES)}")


def to_json(event):
    """One canonical line: sorted keys, no spaces, UTF-8 left as it is."""
    return json.dumps(asdict(event), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
