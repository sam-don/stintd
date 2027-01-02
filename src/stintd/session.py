"""The live state of one agent session, the same shape for every agent."""

from dataclasses import asdict, dataclass

from stintd.events import ORCHESTRATORS

STATES = ("blocked", "working", "done", "idle", "error", "unknown")
REASONS = ("permission", "question", "approval", "dialog", "background", "other")
# Other names of an agent, such as the one in its telemetry, and the one that stintd uses.
ALIASES = {"copilot": "copilot-cli", "github-copilot": "copilot-cli"}
STATE_SOURCES = ("native", "log", "herdr", "t3code", "hook", "inferred")


@dataclass(frozen=True)
class Session:
    agent: str
    session_id: str
    state: str
    state_source: str
    reason: str | None = None
    # Milliseconds since the Unix epoch, or None when the agent does not say.
    since_ms: int | None = None
    pid: int | None = None
    cwd: str | None = None
    parent_session: str | None = None
    # The program it runs in, such as cli or app, when the agent has several.
    client: str | None = None
    # What ran the agent, such as herdr or t3code, or None when that is not known.
    orchestrator: str | None = None

    def __post_init__(self):
        if self.state not in STATES:
            raise ValueError(f"unknown state: {self.state!r}")
        if self.reason is not None and self.reason not in REASONS:
            raise ValueError(f"unknown reason: {self.reason!r}")
        if self.state_source not in STATE_SOURCES:
            raise ValueError(f"unknown state source: {self.state_source!r}")
        if self.orchestrator is not None and self.orchestrator not in ORCHESTRATORS:
            raise ValueError(f"unknown orchestrator: {self.orchestrator!r}")

    def to_dict(self):
        return asdict(self)
