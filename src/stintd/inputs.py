"""One authoritative input per agent, so that no request is counted twice.

The same request can reach stintd as a file that the agent writes and as traces, logs
and metrics that it exports. Only one of them counts for each agent. When the user
changes which one, the old input keeps what happened until then, and the new one gets
what happens from then on. See docs/decisions/0016-loopback-otlp-receiver.md.
"""

import json
from functools import cache

SIGNALS = ("traces", "logs", "metrics")
INPUTS = ("files", *SIGNALS, "off")
KEY = "inputs"
# These put their tokens in log events of their own, with more detail than in their spans.
DEFAULTS = {"codex": "logs", "gemini-cli": "logs"}


@cache
def file_agents():
    """Agents whose files stintd can read."""
    from stintd.sources import TYPES

    return {kind.agent for kind in TYPES.values()}


def default_input(agent):
    return "files" if agent in file_agents() else DEFAULTS.get(agent, "traces")


def current_input(agent, chosen):
    """The input in use for an agent. `chosen` holds what the user picked, as {agent: input}."""
    return chosen.get(agent) or default_input(agent)


def changed(periods, chosen, now_ns):
    """The periods after a look at the settings: {agent: [[since_ns, input], ...]}, oldest first."""
    updated = {agent: list(spans) for agent, spans in periods.items()}
    for agent in sorted({*periods, *chosen}):
        spans = updated.setdefault(agent, [[0, default_input(agent)]])
        wanted = current_input(agent, chosen)
        if spans[-1][1] != wanted:
            spans.append([max(now_ns, spans[-1][0]), wanted])
    # An agent that never left its default needs no entry.
    return {agent: spans for agent, spans in updated.items() if spans != [[0, default_input(agent)]]}


def check(agent, name):
    """Refuse an input that cannot work for this agent."""
    if not isinstance(agent, str) or not 1 <= len(agent) <= 64 or not agent.isprintable() or agent != agent.strip():
        raise ValueError("an agent must be 1 to 64 printable characters, with no space at either end")
    if name not in INPUTS:
        raise ValueError(f"the input of an agent must be one of {', '.join(INPUTS)}")
    if name == "files" and agent not in file_agents():
        raise ValueError(f"stintd cannot read files of {agent}. It can for {', '.join(sorted(file_agents()))}")
    return name


def load(db):
    """The saved periods, from an open state database."""
    row = db.execute("SELECT value FROM meta WHERE key = ?", (KEY,)).fetchone()
    return json.loads(row[0]) if row else {}


def counts_from(event, source_input, periods):
    """Whether this input is the one that counts for the event.

    An event that began before a change and ended after it belongs to neither. Both
    inputs can hold it, with different ids, so counting it could count it twice.
    """
    spans = periods.get(event.agent)
    if spans is None:
        return source_input == default_input(event.agent)
    first = event.start_ns or event.end_ns or 0
    last = max(first, event.end_ns or 0)
    for (since, name), following in zip(spans, [*spans[1:], None]):
        if name == source_input and since <= first and (following is None or last < following[0]):
            return True
    return False
