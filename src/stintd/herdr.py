"""Which agent sessions run in a herdr terminal, and what herdr says they are doing.

herdr-core saves its terminals in one JSON file, with the program in front of each and
the status that program reported. The file does not name the agent's session, so that is
found from the process. The format is undocumented. It was read from herdr 0.9.5 with
herdr-core 0.1.23, and a status this module does not know is left out.

This only reads. It knows nothing about stintd's store or the other orchestrators, so it
can become a plugin later.
"""

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from stintd import claude_state
from stintd.processes import PROC, above, below, command, environment, open_files, parents, process_start
from stintd.session import Session
from stintd.transcript import as_count, as_dict, as_text

NAME = "herdr"
TERMINALS = "terminals.json"
LOCK = "core.lock"
# herdr sets one of these for every program it starts.
VARIABLES = ("HC_TERMINAL_SOCKET", "HERDR_PANE_ID")
STATES = ("working", "blocked", "done", "idle", "error")
REASONS = {"permission": "permission", "question": "question"}
# What an agent keeps open during a session, the clearest sign first. Any program can read a
# conversation, so those files count only for programs with one of the names.
OPEN_FILES = (
    ("grok", "cli", None, re.compile(r"/session-(?:leases|writers)/([^/]+)\.lock")),
    ("antigravity", "cli", None, re.compile(r"/antigravity-cli/presence/([^/]+)\.lock")),
    ("antigravity", "cli", ("agy", "antigravity"), re.compile(r"/antigravity-cli/conversations/([^/]+)\.db")),
    ("copilot-cli", "cli", None, re.compile(r"/session-state/([^/]+)/inuse\.\d+\.hold")),
    ("claude", None, ("claude",), re.compile(r"/\.claude/projects/[^/]+/([^/]+)\.jsonl")),
)


def state_dir(environ=os.environ):
    home = environ.get("XDG_STATE_HOME") or Path(environ.get("HOME") or Path.home()) / ".local" / "state"
    return Path(home) / "herdr-core" / "default"


@dataclass(frozen=True)
class Terminal:
    pid: int
    # The program in front, or None when it is not known.
    front: int | None = None
    # What that program said last, or None.
    state: str | None = None
    reason: str | None = None
    since_ms: int | None = None
    app: str | None = None


def _core_runs(directory, proc):
    """Whether herdr-core holds its lock. If not, nobody updates what it saved."""
    try:
        inode = os.stat(directory / LOCK).st_ino
        lines = (proc / "locks").read_text().splitlines()
    except OSError:
        return False
    held = (line.split() for line in lines)
    return any(len(p) == 8 and p[1] == "FLOCK" and p[5].rpartition(":")[2] == str(inode) for p in held)


def terminals(directory=None, proc=PROC):
    """The terminals of this computer whose program still runs."""
    directory = directory or state_dir()
    try:
        saved = as_dict(as_dict(json.loads((directory / TERMINALS).read_bytes())).get("terminals"))
    except FileNotFoundError:
        return []
    current, found = _core_runs(directory, proc), []
    for about in map(as_dict, saved.values()):
        address, pid = about.get("address"), about.get("pid")
        # An address with a slash is on another computer, where its pid means something else.
        if not as_text(address) or "/" in address or about.get("state") != "live" or type(pid) is not int:
            continue
        root = as_dict(as_dict(about.get("resume")).get("root"))
        start = process_start(pid, proc)
        # The start time shows that the pid is still the same program. Without one, only
        # a herdr-core that runs keeps this true.
        same = str(root.get("start")) == start if root.get("pid") == pid and root.get("start") else current
        if start is None or not same:
            continue
        front = as_dict(about.get("foreground")).get("pid")
        status = as_dict(about.get("status")) if current else {}
        state = status.get("state") if status.get("state") in STATES else None
        kind = as_text(status.get("kind"))
        found.append(Terminal(
            pid, front if type(front) is int else None, state,
            REASONS.get(kind, "other") if state == "blocked" and kind else None,
            as_count(about.get("status_ms")) or None if state else None, as_text(status.get("app")),
        ))
    return found


def identify(pid, proc=PROC):
    """The agent session of one process, or None. Two possible answers count as none."""
    # Each Claude account can have a folder of its own, named in the environment.
    folder = (environment(pid, proc) or {}).get("CLAUDE_CONFIG_DIR")
    session = claude_state.read_session((Path(folder) if folder else claude_state.config_dir()) / "sessions" / f"{pid}.json", proc)
    if session:
        return session
    paths, name = open_files(pid, proc), command(pid, proc)
    for agent, client, names, pattern in OPEN_FILES:
        if names and not name.startswith(names):
            continue
        ids = {match[1] for path in paths if (match := pattern.search(path)) and match.end() == len(path)}
        if len(ids) == 1:
            return Session(agent, ids.pop(), "unknown", "inferred", pid=pid, client=client)
        if ids:
            return None
    return None


def _is_about(terminal, session):
    """Whether the program in front, which gave the status, is the agent of this session."""
    # The agent can be below another program, such as a launcher. Its name for itself is not
    # always the one used here, such as claude-code.
    return terminal.front == session.pid or terminal.app is None or session.agent in terminal.app.lower()


class Herdr:
    """One look at the terminals and the processes in them."""

    def __init__(self, directory=None, proc=PROC, parent_of=None):
        self.proc = proc
        self.terminals = terminals(directory, proc)
        self.parent_of = parents(proc) if parent_of is None else parent_of
        self.pids = {terminal.pid for terminal in self.terminals}

    def _agent(self, about, pid):
        """The session as its agent has it. A command that the agent runs can hold its files open."""
        mine = about[pid].agent, about[pid].session_id
        same = [about[p] for p in above(pid, self.parent_of) if p in about and (about[p].agent, about[p].session_id) == mine]
        return same[-1]

    def sessions(self, known=()):
        """[(session, terminal or None)]. The terminal is given when its status is about that session.

        `known` holds sessions that were already found, as {pid: session}.
        """
        known, found, seen = dict(known), [], set()
        for terminal in self.terminals:
            inside = below(terminal.pid, self.parent_of)
            front = below(terminal.front, self.parent_of) if terminal.front in inside else []
            # An agent can run another one, so only the first in front has the terminal's status.
            told = False
            about = {pid: session for pid in inside if (session := known.get(pid) or identify(pid, self.proc))}
            for pid in [*front, *(p for p in inside if p not in front)]:
                if pid not in about:
                    continue
                session = self._agent(about, pid)
                if session.pid in seen:
                    continue
                seen.add(session.pid)
                mine = pid in front and not told and terminal.state and _is_about(terminal, session)
                told = told or pid in front
                found.append((session, terminal if mine else None))
        return found
