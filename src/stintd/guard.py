"""Keeps a source from another package from breaking anything but itself.

`Guarded` has the methods of the source inside it. Whatever that one raises becomes a
SourceError, which the rest of stintd handles like an unreadable file. Whatever it returns is
checked, because one wrong value could stop everything from being saved or shown.

This protects against mistakes, not against bad intentions or code that never returns: a
package runs with the same rights as stintd.
"""

import errno
import os
from dataclasses import fields, replace
from pathlib import Path

from stintd.events import (
    DEFAULT_CONTENT, ORCHESTRATORS, ORIGINS, OUTCOMES, ModelCall, Tokens, ToolCall, Turn, filter_content,
)
from stintd.inputs import INPUTS
from stintd.processes import PROC
from stintd.registry import STOPS, reason
from stintd.session import REASONS, STATES, Session
from stintd.source import SourceError
from stintd.transcript import Subagent, Transcript, clip, originals_first

# SQLite and OTLP have signed 64-bit numbers, and these are also added up.
MAX_TIME = 1 << 62
MAX_COUNT = 1 << 40
MAX_COST = 1 << 50
MAX_TEXT = 4096
# The others are for what herdr and T3 Code say.
STATE_SOURCES = ("native", "log", "hook", "inferred")


def _is_text(value):
    return type(value) is str and 0 < len(value) <= MAX_TEXT


def _is_one_of(value, words):
    return type(value) is str and value in words


def _is_count(value, most=MAX_COUNT):
    return type(value) is int and 0 <= value <= most


def _is_tokens(value):
    if type(value) is not Tokens:
        return False
    known = (value.input, value.cache_read, value.cache_write_5m, value.cache_write_1h, value.output)
    return all(map(_is_count, known)) and (value.reasoning is None or _is_count(value.reasoning))


def _is_time(value):
    return _is_count(value, MAX_TIME)


# What each field of an event must be. Those not named here are a text or None.
RULES = {
    "session_id": _is_text, "id": _is_text, "name": _is_text,
    "origin": lambda v: _is_one_of(v, ORIGINS),
    "outcome": lambda v: v is None or _is_one_of(v, OUTCOMES),
    "start_ns": _is_time, "end_ns": _is_time,
    "complete": lambda v: type(v) is bool, "error": lambda v: type(v) is bool,
    "tokens": lambda v: v is None or _is_tokens(v),
    "calls": lambda v: _is_count(v) and v > 0,
    "cost_nano_usd": lambda v: v is None or _is_count(v, MAX_COST),
    # stintd fills this in.
    "orchestrator": lambda v: v is None,
}


def _is_optional_text(value):
    return value is None or type(value) is str and len(value) <= MAX_TEXT


def check_event(event, kind, agent):
    """The event with long content shortened. SourceError if a value could not be saved.

    `agent` is None for a source with many agents.
    """
    if type(event) is not kind:
        raise SourceError(f"a {kind.type} is a {type(event).__name__}")
    long = {}
    for spec in fields(kind):
        name, value = spec.name, getattr(event, spec.name)
        if name == "agent":
            good = _is_text(value) if agent is None else value == agent and type(value) is str
        elif name == "type":
            good = value == kind.type and type(value) is str
        elif name == "end_ns" and kind is ToolCall and value is None:
            good = True
        elif spec.metadata.get("content") or name == "project":
            # A project that is not a path, or is too long, becomes unknown later.
            good = value is None or type(value) is str
            if good and value and name != "project" and (short := clip(value)) != value:
                long[name] = short
        else:
            good = RULES.get(name, _is_optional_text)(value)
            if name == "id" and good and agent is not None and value.startswith("otlp:"):
                # Only what the receiver saved has such ids, which say how to count and send it.
                good = False
        if not good:
            # Not the value, because it can be content.
            raise SourceError(f"a {kind.type} has a wrong {name}")
    if event.end_ns is not None and event.end_ns < event.start_ns:
        raise SourceError(f"a {kind.type} ends before it starts")
    return replace(event, **long) if long else event


def check_transcript(found, kind, content):
    """A new Transcript with only good events, and only the content that was asked for."""
    if not isinstance(found, Transcript):
        raise SourceError(f"a session is a {type(found).__name__}, not a Transcript")
    if not _is_text(found.session_id) or type(found.fork) is not bool or not _is_count(found.bad_lines):
        raise SourceError("a Transcript has a wrong session_id, fork, or bad_lines")
    if not _is_one_of(found.input, INPUTS if kind.many_agents else ("files",)):
        raise SourceError("a Transcript has a wrong input")
    helper = found.subagent
    if helper is not None and not (
        type(helper) is Subagent and _is_text(helper.id)
        and _is_optional_text(helper.name) and _is_optional_text(helper.parent_tool_id)
    ):
        raise SourceError("a Transcript has a wrong subagent")
    if type(found.hints) is not dict or any(
        type(key) is not tuple or not _is_one_of(name, ORCHESTRATORS) for key, name in found.hints.items()
    ):
        raise SourceError("a Transcript has wrong hints")
    lists, agent = {}, None if kind.many_agents else kind.agent
    for name, event_kind in (("turns", Turn), ("model_calls", ModelCall), ("tool_calls", ToolCall)):
        lists[name] = [filter_content(check_event(event, event_kind, agent), content) for event in getattr(found, name)]
        if not kind.many_sessions and any(event.session_id != found.session_id for event in lists[name]):
            raise SourceError(f"a {event_kind.type} has the session_id of another session")
    return Transcript(found.session_id, helper, found.fork, found.bad_lines, dict(found.hints), input=found.input, **lists)


def check_session(session, kind):
    if type(session) is not Session:
        raise SourceError(f"a live session is a {type(session).__name__}, not a Session")
    good = {
        "agent": _is_one_of(session.agent, (kind.agent,)),
        "session_id": _is_text(session.session_id),
        # A Session checks these itself, but only when it is made.
        "state": _is_one_of(session.state, STATES),
        "reason": session.reason is None or _is_one_of(session.reason, REASONS),
        "state_source": _is_one_of(session.state_source, STATE_SOURCES),
        "since_ms": session.since_ms is None or _is_count(session.since_ms, 1 << 53),
        "pid": session.pid is None or _is_count(session.pid, (1 << 31) - 1) and session.pid > 0,
        "orchestrator": session.orchestrator is None,
        **{name: _is_optional_text(getattr(session, name)) for name in ("cwd", "parent_session", "client")},
    }
    for name, is_good in good.items():
        if not is_good:
            raise SourceError(f"a live session has a wrong {name}")
    # A shared process would give all its sessions the orchestrator of one.
    return session if kind.own_process else replace(session, pid=None)


def _path(value, root=None):
    if not isinstance(value, Path) or not value.is_absolute() or "\0" in str(value):
        raise SourceError("a path is not an absolute Path")
    if root is not None and not (value.is_relative_to(root) and ".." not in value.relative_to(root).parts):
        raise SourceError("a path is outside its own folder")
    return value


def _is_utf8(path):
    try:
        return bool(str(path).encode())
    except UnicodeEncodeError:
        return False


def default_directory(kind, environ):
    try:
        return _path(kind.default_directory(environ))
    except STOPS:
        raise
    except BaseException as error:
        raise SourceError(f"default_directory failed: {reason(error, kind.__module__)}") from None


def outer_folder(kind, path):
    """Only advice, so a failure means there is none."""
    try:
        found = kind.outer_folder(path)
        return None if found is None else _path(found)
    except STOPS:
        raise
    except BaseException:
        return None


class _Follower:
    """The follower of a guarded source. After a failure it reads the session from the start."""

    def __init__(self, guard, path, content):
        self.guard, self.path, self.content = guard, path, content
        self.inner = None

    def update(self):
        def update():
            if self.inner is None:
                self.inner = self.guard.source.follow(self.path, content=self.content)
            return check_transcript(self.inner.update(), self.guard.kind, self.content)

        try:
            return self.guard.run("follow", update, self.path)
        except OSError:
            self.inner = None
            raise

    def forget(self, events):
        if self.inner is not None and self.guard.quietly("forget", lambda: self.inner.forget(events) or True, False) is False:
            self.inner = None

    @property
    def keep(self):
        return self.inner is not None and self.guard.quietly("keep", lambda: _flag(self.inner.keep), False)


def _flag(value):
    if type(value) is not bool:
        raise SourceError("the answer is not True or False")
    return value


class Guarded:
    """A source from another package. Its methods only raise SourceError or FileNotFoundError."""

    external = True

    def __init__(self, kind, directory):
        self.kind = kind
        self.id, self.agent, self.name, self.own_process = kind.id, kind.agent, kind.name, kind.own_process
        self.directory = Path(directory)
        # {method: why it failed}, of those that cannot tell their caller.
        self.failures = {}
        self.source = self.run("opening its folder", lambda: kind(self.directory))
        self.root = self.run("root", lambda: _path(self.source.root, self.directory))

    @property
    def problems(self):
        return [f"{self.name}: {method} failed: {why}" for method, why in self.failures.copy().items()]

    def run(self, method, call, path=None):
        try:
            return call()
        except STOPS:
            raise
        except BaseException as error:
            if isinstance(error, FileNotFoundError) and path is not None and not _exists(path):
                # The session was deleted, which is normal.
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT)) from None
            raise SourceError(f"{method} failed: {reason(error, self.kind.__module__)}") from None

    def quietly(self, method, call, otherwise):
        try:
            return call()
        except STOPS:
            raise
        except BaseException as error:
            self.failures[method] = reason(error, self.kind.__module__)
            return otherwise

    def watches(self, parts):
        return self.quietly("watches", lambda: _flag(self.source.watches(parts)), False)

    def source_of(self, path):
        if not path.is_relative_to(self.root):
            return None

        def source_of():
            found = self.source.source_of(path)
            return None if found is None else _path(found, self.root)

        return self.quietly("source_of", source_of, None)

    def find(self):
        found = self.run("find", lambda: [_path(path, self.root) for path in self.source.find()])
        good = [path for path in found if _is_utf8(path)]
        if len(good) < len(found):
            # The database cannot hold such a name.
            self.failures["find"] = "a file name is not UTF-8"
        return good

    def stat(self, path):
        def stat():
            found = self.source.stat(path)
            if type(found) is not tuple or len(found) != 2 or not all(type(n) is int and abs(n) <= MAX_TIME for n in found):
                raise SourceError("the answer is not two whole numbers")
            return found

        return self.run("stat", stat, path)

    def follow(self, path, content=DEFAULT_CONTENT):
        return _Follower(self, path, content)

    def read(self, path, content="full"):
        return self.run(
            "read", lambda: check_transcript(self.source.read(path, content=content), self.kind, content), path)

    def originals(self, transcripts):
        def originals():
            pairs, taken = [], set()
            for original, kept in self.source.originals(list(transcripts)):
                if not isinstance(kept, Transcript):
                    raise SourceError(f"a session is a {type(kept).__name__}, not a Transcript")
                pairs.append((original, {(event.type, event.id) for event in kept.events()}))
            if sorted(id(original) for original, _ in pairs) != sorted(map(id, transcripts)):
                raise SourceError("the answer does not have every session once")
            pairs.sort(key=lambda pair: originals_first(pair[0]))
            found = []
            for original, ids in pairs:
                # It can only leave events out. So nothing new has to be checked. What it left in two
                # sessions is not an error: the same session can be in two profiles.
                ids -= taken
                taken |= ids
                lists = {name: [event for event in getattr(original, name) if (event.type, event.id) in ids]
                         for name in ("turns", "model_calls", "tool_calls")}
                found.append((original, replace(original, **lists)))
            return found

        return self.run("originals", originals)

    def live(self, proc=PROC):
        return self.run("live", lambda: [check_session(session, self.kind) for session in self.source.live(proc)])

    def live_folders(self):
        return self.quietly("live_folders", lambda: [_path(folder) for folder in self.source.live_folders()], [])


def _exists(path):
    try:
        path.stat()
        return True
    except (OSError, ValueError):
        return False
