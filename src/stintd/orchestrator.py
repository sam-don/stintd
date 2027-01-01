"""Which program ran each agent session: herdr, T3 Code, or not known.

herdr.py and t3code.py each read one program. This joins what they say with the sessions
that the agents report themselves. See docs/decisions/0011-orchestrator-field-and-label.md.
"""

import sqlite3
from dataclasses import dataclass, replace

from stintd import herdr, t3code
from stintd.processes import PROC, above, environment, parents, started_ms
from stintd.sources import is_dir

ERRORS = (OSError, ValueError, RecursionError, sqlite3.Error)
MILLISECOND = 1_000_000


@dataclass(frozen=True)
class Origin:
    """What ran a session, for the events that ended since then."""

    # None when the session was seen to run in neither.
    orchestrator: str | None
    # 0 when it is not known since when.
    since_ns: int = 0
    # When it was seen to run in neither, which says nothing about what started later. None is now.
    seen_ns: int | None = None


def folders():
    """The folders whose files change when an orchestrator changes the state of a session."""
    t3, terminals = t3code.state_dir(), herdr.state_dir()
    return [folder for folder in (t3, t3 / t3code.PROCESSES, terminals) if is_dir(folder)]


def own_process(session):
    """Whether the pid is the session's alone. Apps, servers, and programs that use an SDK can run many."""
    return bool(session.pid) and session.client not in ("app", "sdk") and session.agent != "opencode"


class Look:
    """One look at both programs."""

    def __init__(self, proc=PROC, t3_dir=None, herdr_dir=None):
        self.proc = proc
        self.problems = []
        self.server = self._try("T3 Code", lambda: t3code.server(t3_dir, proc), None)
        self.ran, self.open = self._try("T3 Code", lambda: t3code.read(t3_dir, self.server), (None, []))
        self.parent_of = self._try("processes", lambda: parents(proc), {})
        self.herdr = self._try("herdr", lambda: herdr.Herdr(herdr_dir, proc, self.parent_of), None)

    def _try(self, name, read, otherwise):
        try:
            return read()
        except ERRORS as error:
            problem = f"cannot read {name} sessions: {error}"
            if problem not in self.problems:
                self.problems.append(problem)
            return otherwise

    def _started_by(self, pid):
        """The nearest program that started a process, "" for neither, or None when it is not known."""
        about = environment(pid, self.proc)
        thread = (about or {}).get(t3code.VARIABLE)
        for parent in above(pid, self.parent_of):
            if self.server and parent in self.server.pids:
                return t3code.NAME
            if self.herdr and parent in self.herdr.pids:
                # T3 Code can run in this terminal without a server that is known here. If the
                # terminal has the same variable, herdr itself was started from T3 Code.
                terminal = environment(parent, self.proc) if thread else None
                between = terminal is not None and terminal.get(t3code.VARIABLE) != thread
                return t3code.NAME if between else herdr.NAME
        if about is None:
            return None
        # First, because T3 Code passes on what it got from herdr when it runs there itself.
        if thread:
            return t3code.NAME
        if any(about.get(name) for name in herdr.VARIABLES):
            return herdr.NAME
        # Something that could not be read may have started it.
        return None if self.problems else ""

    def _orchestrator(self, session):
        """The orchestrator of a session, "" if it runs in neither, or None when that is not known."""
        started = self._started_by(session.pid) if own_process(session) else None
        # The same session can be opened in a terminal after T3 Code ran it.
        if started == herdr.NAME:
            return started
        if self.ran is None:
            return None
        if (session.agent, session.session_id) in self.ran:
            return t3code.NAME
        # T3 Code names every session it runs, so one that it does not name is not known.
        return None if started == t3code.NAME else started

    def _in_terminals(self, sessions):
        known = {s.pid: s for s in sessions if own_process(s)}
        return self.herdr.sessions(known) if self.herdr else []

    def add_to(self, sessions, sources=None):
        """The same sessions with their orchestrator, and those that only an orchestrator knows about.

        `sources` are the ids of the sources to show the latter for, or None for all of them.
        """
        in_terminals = self._in_terminals(sessions)
        told = {session.pid: terminal for session, terminal in in_terminals if terminal}
        in_t3 = {(s.agent, s.session_id): s for s in self.open}
        found = []
        for session in sessions:
            name = self._orchestrator(session) or None
            session = replace(session, orchestrator=name)
            if name == herdr.NAME:
                session = _from_terminal(session, told.get(session.pid))
            elif name == t3code.NAME:
                session = _from_t3(session, in_t3.get((session.agent, session.session_id)))
            found.append(session)
        shown = {(s.agent, s.session_id) for s in sessions}
        extra = [_from_terminal(replace(session, orchestrator=herdr.NAME), terminal) for session, terminal in in_terminals
                 if self._orchestrator(session) == herdr.NAME]
        # T3 Code runs Antigravity in folders of its own, and Grok Build with its SDK. Each is a source
        # of its own.
        apart = {"antigravity": "antigravity-acp", "grok": "grok-sdk"}
        named = [(session, session.agent) for session in extra]
        named += [(session, apart.get(session.agent, session.agent)) for session in self.open]
        for session, source in named:
            key = session.agent, session.session_id
            if key not in shown and (sources is None or source in sources):
                shown.add(key)
                found.append(session)
        return found

    def origins(self, sessions):
        """{(agent, session id): Origin} for running sessions and those T3 Code remembers."""
        found = {key: Origin(t3code.NAME, began * MILLISECOND) for key, began in (self.ran or {}).items()}
        in_terminals = [session for session, _ in self._in_terminals(sessions)]
        for session in [*sessions, *in_terminals]:
            if not own_process(session):
                continue
            key, name = (session.agent, session.session_id), self._orchestrator(session)
            old = found.get(key)
            if name == "" and old is None:
                found[key] = Origin(None)
            if not name or (name == t3code.NAME and (
                    # Open in both, or a process that may be in herdr.
                    (old and old.orchestrator == herdr.NAME) or self._started_by(session.pid) is None)):
                continue
            # What the session did before this process started may have been elsewhere.
            since = started_ms(session.pid, self.proc) * MILLISECOND
            if not since:
                # It ended just now.
                continue
            if old and old.orchestrator == name:
                # Open twice in herdr: the first counts. In T3 Code: the last thing that happened.
                since = (min if name == herdr.NAME else max)(since, old.since_ns)
            found[key] = Origin(name, since)
        return found


def _from_terminal(session, terminal):
    if terminal is None:
        return session
    reason = terminal.reason
    if terminal.state == "blocked" and reason is None and session.state == "blocked":
        reason = session.reason
    return replace(session, state=terminal.state, state_source=herdr.NAME, reason=reason, since_ms=terminal.since_ms)


def _from_t3(session, other):
    """The agent knows best what it does, but T3 Code holds its questions and its errors."""
    if other is None or other.state == "unknown":
        return session
    better = (session.state == "unknown" or (other.state == "blocked" and session.state != "blocked")
              or (other.state == "error" and session.state == "idle")
              # It was answered in T3 Code, and the next hook only runs when the tool ends.
              or (other.state == "working" and session.state == "blocked" and session.state_source == "hook"))
    if not better:
        return session
    return replace(session, state=other.state, state_source=other.state_source, reason=other.reason, since_ms=other.since_ms)


def remember(known, found):
    """Join what was saved with what was just seen. Both are {(agent, session id): Origin}."""
    joined = dict(known)
    for key, new in found.items():
        old = joined.get(key)
        if new.orchestrator is None:
            joined.pop(key, None)
        elif old is None:
            # T3 Code keeps the ids of its sessions, so what they did before this process was there too.
            joined[key] = replace(new, since_ns=0) if new.orchestrator == t3code.NAME else new
        elif new.orchestrator == herdr.NAME:
            # A process that runs now.
            if old.orchestrator != herdr.NAME or new.since_ns < old.since_ns:
                joined[key] = new
        elif old.orchestrator == herdr.NAME and new.since_ns > old.since_ns:
            # T3 Code remembers every session it ever ran, so only what is newer than herdr counts.
            joined[key] = new
    return joined


def label(event, origins, hints=None):
    """The event with its orchestrator, if that is known for the time it happened.

    `hints` maps (agent, type, id) to a fallback orchestrator from the transcript itself.
    A saved or live orchestrator wins over it, and so does an Origin(None), "seen running in
    neither", for every event that had started by then.
    """
    if event.type == "tool_call" or event.orchestrator:
        return event
    key = event.agent, event.session_id
    origin = origins.get(key)
    if origin and origin.orchestrator:
        # Something that still goes on has no end.
        at = event.start_ns if event.end_ns is None else event.end_ns
        if origin.since_ns and (at is None or at < origin.since_ns):
            return event
        return replace(event, orchestrator=origin.orchestrator)
    if origin and (origin.seen_ns is None or event.start_ns is None or event.start_ns <= origin.seen_ns):
        return event
    hint = (hints or {}).get((event.agent, event.type, event.id))
    return replace(event, orchestrator=hint) if hint else event
