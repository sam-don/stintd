"""One authoritative input per agent, so that no request is counted twice.

The same request can reach stintd as a file that the agent writes and as traces, logs
and metrics that it exports. Only one of them counts for each agent. When the user
changes which one, the old input keeps what happened until then, and the new one gets
what happens from then on. See docs/decisions/0016-loopback-otlp-receiver.md.

Calls that an agent marks as missing from its files are the exception. They count from its logs
beside the files. See docs/decisions/0020-gemini-cli-from-its-files.md.
"""

import json
from functools import cache

from stintd import registry
from stintd.session import ALIASES

SIGNALS = ("traces", "logs", "metrics")
INPUTS = ("files", *SIGNALS, "off")
KEY = "inputs"
# These put their tokens in log events of their own, with more detail than in their spans.
DEFAULTS = {"codex": "logs", "gemini-cli": "logs"}
# What the id of a received call starts with if the agent's files never have that call.
HELPER = "otlp:helper-"


@cache
def file_agents():
    """Agents whose files stintd can read without another package."""
    return {registry.source_type(source_id).agent for source_id in registry.AGENT_IDS}


def readers(sources):
    """Agents whose files these open sources read."""
    return {source.agent for source in sources if getattr(source, "id", None) != registry.RECEIVED}


def had_files(periods):
    """Agents that were counted from files at some time. Without another choice they still are."""
    return {agent for agent, spans in periods.items() if any(name == "files" for _, name in spans)}


def default_input(agent):
    """The input of an agent that nobody chose one for, and whose files no other package has read."""
    return "files" if agent in file_agents() else DEFAULTS.get(agent, "traces")


def current_input(agent, chosen, readable=()):
    """The input in use for an agent. `chosen` holds what the user picked, as {agent: input}.

    `readable` has the agents whose files other packages read.
    """
    picked = chosen.get(agent)
    if picked and picked != "files":
        return picked
    # Files are always the default of an agent that has them. One that no longer has them cannot use them.
    return "files" if agent in readable else default_input(agent)


def with_readers(periods, readable, now_ns, received_since):
    """The periods with the agents whose files this stintd, or another package, began to read.

    Until now these were counted from telemetry, if `received_since(agent)` knows of any. That time
    keeps its input, and what the files say about it does not count again.
    """
    updated = dict(periods)
    for agent in sorted(set(readable) - periods.keys()):
        # An agent without periods never left its default. Not default_input(), because that is "files"
        # as soon as stintd itself reads the agent.
        before, first = DEFAULTS.get(agent, "traces"), received_since(agent)
        if first is not None:
            updated[agent] = [[0, "files"], [first, before], [max(now_ns, first), "files"]]
        elif default_input(agent) != "files":
            updated[agent] = [[0, "files"]]
    return updated


def changed(periods, chosen, now_ns, readable=(), received_since=lambda agent: None):
    """The periods after a look at the settings: {agent: [[since_ns, input], ...]}, oldest first."""
    updated = {agent: list(spans) for agent, spans in with_readers(periods, readable, now_ns, received_since).items()}
    for agent in sorted({*updated, *chosen}):
        spans = updated.setdefault(agent, [[0, default_input(agent)]])
        # A package that is turned off or removed does not change the input of its agent.
        wanted = current_input(agent, chosen, {*readable, *had_files({agent: spans})})
        since = max(now_ns, spans[-1][0])
        if spans[-1][1] == wanted:
            continue
        if len(spans) > 1 and spans[-1][0] == since and spans[-2][1] == wanted:
            # The last one never was in use. Ending the one before it would leave out what is running now.
            spans.pop()
        else:
            spans.append([since, wanted])
    # An agent that never left its default needs no entry.
    return {agent: spans for agent, spans in updated.items() if spans != [[0, default_input(agent)]]}


def check(agent, name):
    """Refuse what is not an agent and an input."""
    if not isinstance(agent, str) or not 1 <= len(agent) <= 64 or not agent.isprintable() or agent != agent.strip():
        raise ValueError("an agent must be 1 to 64 printable characters, with no space at either end")
    if name not in INPUTS:
        raise ValueError(f"the input of an agent must be one of {', '.join(INPUTS)}")
    return name


def check_files(agent, readable):
    """Refuse files for an agent whose files nothing reads."""
    known = {*file_agents(), *readable}
    if agent not in known:
        raise ValueError(f"stintd cannot read files of {agent}. It can for {', '.join(sorted(known))}")


def received_since(db, agent):
    """When the first event of this agent that was received and saved began, or None.

    It may be saved under another name, from before stintd knew that it is the same agent. Calls that
    count beside the files do not show that the files did not count.
    """
    names = [agent, *(other for other, name in ALIASES.items() if name == agent)]
    parts = " UNION ALL ".join(
        f"SELECT min(start_ns) AS first FROM {table} WHERE agent = ? AND id >= 'otlp:' AND id < 'otlp;' "
        f"AND substr(id, 1, {len(HELPER)}) != '{HELPER}'"
        for table in ("turns", "model_calls", "tool_calls") for _ in names)
    return db.execute(f"SELECT min(first) FROM ({parts})", names * 3).fetchone()[0]


def load(db):
    """The saved periods, from an open state database."""
    row = db.execute("SELECT value FROM meta WHERE key = ?", (KEY,)).fetchone()
    saved = json.loads(row[0]) if row else {}
    return {**{ALIASES.get(agent, agent): spans for agent, spans in saved.items()},
            **{agent: spans for agent, spans in saved.items() if agent not in ALIASES}}


def counts_from(event, source_input, periods):
    """Whether this input is the one that counts for the event.

    An event that began before a change and ended after it belongs to neither. Both
    inputs can hold it, with different ids, so counting it could count it twice. A call that
    the files never have has only one id, and counts while either the files or its input do.
    """
    names = {source_input, "files"} if event.id.startswith(HELPER) else {source_input}
    # What was received before stintd knew the agent keeps the name it had.
    agent = ALIASES.get(event.agent, event.agent)
    spans = periods.get(agent)
    if spans is None:
        # Only a source that reads the files of this agent gives events from files.
        return source_input == "files" or default_input(agent) in names
    first = event.start_ns or event.end_ns or 0
    last = max(first, event.end_ns or 0)
    during = [name for (since, name), following in zip(spans, [*spans[1:], None])
              if since <= last and (following is None or first < following[0])]
    return bool(during) and names.issuperset(during)
