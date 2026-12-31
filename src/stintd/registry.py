"""The one list of sources: the built-in ones, and those that other packages add.

Both are entry points, so both are loaded and used in the same way. The name of an entry
point is the id of its source, so the ids are known without running any code of a package.
See docs/decisions/0015-source-plugins.md.
"""

import re
from functools import cache
from importlib.metadata import EntryPoint, entry_points

from stintd.source import Source, SourceError

GROUP = "stintd.sources"
BUILT_IN = tuple(EntryPoint(source_id, value, GROUP) for source_id, value in (
    ("claude", "stintd.claude_transcript:Claude"),
    ("claude-cowork", "stintd.claude_transcript:Cowork"),
    ("antigravity", "stintd.antigravity:Antigravity"),
    ("antigravity-app", "stintd.antigravity:AntigravityApp"),
    ("antigravity-acp", "stintd.antigravity:AntigravityAcp"),
    ("grok", "stintd.grok:Grok"),
    ("grok-app", "stintd.grok_app:GrokApp"),
    ("opencode", "stintd.opencode:OpenCode"),
))
BUILT_IN_IDS = tuple(point.name for point in BUILT_IN)
ID = re.compile(r"[a-z][a-z0-9-]{0,39}")
VARIABLE = re.compile(r"[A-Z_][A-Z0-9_]{0,99}")
REQUIRED = ("default_directory", "source_of", "find", "follow")
# What a package can raise. Importing one can even try to end the program.
FAILURES = (Exception, SystemExit)


def _shown(text, limit=300):
    return "".join(c if c.isprintable() else " " for c in text)[:limit]


def _package(point):
    try:
        return _shown(f"{point.dist.name} {point.dist.version}")
    except FAILURES:
        return _shown(point.value)


@cache
def _installed():
    """({id: entry point}, [(name, problem)]) of other packages. No code of theirs runs here."""
    found, problems = {}, []
    try:
        points = sorted(entry_points(group=GROUP), key=lambda point: (point.name, point.value))
    except Exception as error:
        return {}, [("plugins", _shown(f"cannot list the installed plugins: {type(error).__name__}: {error}"))]
    for point in points:
        if not ID.fullmatch(point.name):
            problem = "its name must be lowercase letters, digits and hyphens"
        elif point.name in BUILT_IN_IDS:
            problem = "its name belongs to a built-in source"
        elif point.name in found:
            problem = f"{_package(found[point.name])} already has a source with this name"
        else:
            found[point.name] = point
            continue
        problems.append((_shown(point.name, 40), f"{_package(point)} is ignored: {problem}"))
    return found, problems


def problems():
    """[(name, problem)] of the entry points that are not used."""
    return list(_installed()[1])


def source_ids():
    """Every source that settings can name, in the order they are read."""
    return (*BUILT_IN_IDS, *_installed()[0])


def is_external(source_id):
    return source_id in _installed()[0]


def _same(left, right):
    return getattr(left, "__func__", left) is getattr(right, "__func__", right)


def check_type(kind, source_id):
    """Raise SourceError if a class does not follow the contract."""
    if not isinstance(kind, type) or not issubclass(kind, Source):
        raise SourceError("it is not a class based on stintd.source.Source")
    if kind.id != source_id:
        raise SourceError(f"its id must be {source_id}, the name of its entry point")
    if type(kind.agent) is not str or not ID.fullmatch(kind.agent):
        raise SourceError("its agent must be lowercase letters, digits and hyphens")
    if type(kind.name) is not str or not kind.name.isprintable() or not 0 < len(kind.name) <= 40:
        raise SourceError("its name must be a short text")
    if type(kind.environment) is not tuple or not all(type(v) is str and VARIABLE.fullmatch(v) for v in kind.environment):
        raise SourceError("its environment must be a tuple of variable names")
    if type(kind.inner) is not tuple or not all(type(name) is str for name in kind.inner):
        raise SourceError("its inner must be a tuple of folder names")
    if type(kind.own_process) is not bool:
        raise SourceError("its own_process must be True or False")
    for name in REQUIRED:
        if _same(getattr(kind, name), getattr(Source, name)):
            raise SourceError(f"it does not define {name}")


def _check_names(kind):
    """Another package cannot speak for a built-in agent, or its events could hide the real ones."""
    built_in = [source_type(source_id) for source_id in BUILT_IN_IDS]
    if kind.agent in {source.agent for source in built_in}:
        raise SourceError(f"its agent {kind.agent} belongs to a built-in source")
    if kind.name in {source.name for source in built_in}:
        raise SourceError(f"its name {kind.name} belongs to a built-in source")


@cache
def _load(source_id):
    """(class, None) or (None, problem) of another package. It gets one try, until stintd starts again."""
    point = _installed()[0][source_id]
    try:
        kind = point.load()
        check_type(kind, source_id)
        _check_names(kind)
        return kind, None
    except SourceError as error:
        problem = str(error)
    except FAILURES as error:
        # No session was read yet, so the message cannot quote one.
        try:
            problem = f"{type(error).__name__}: {error}"
        except FAILURES:
            problem = type(error).__name__
    return None, f"cannot load {_package(point)}: {_shown(problem)}"


@cache
def _built_in(source_id):
    return next(point for point in BUILT_IN if point.name == source_id).load()


def source_type(source_id):
    """The class of a source. SourceError if its package cannot be used."""
    if source_id in BUILT_IN_IDS:
        return _built_in(source_id)
    if not is_external(source_id):
        raise ValueError(f"unknown source {source_id}")
    kind, problem = _load(source_id)
    if problem:
        raise SourceError(problem)
    return kind


def forget():
    """Look for packages again. For tests: a running service needs a restart to see new code."""
    _installed.cache_clear()
    _load.cache_clear()
