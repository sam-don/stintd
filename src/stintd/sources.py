"""Opens the sources that the settings ask for.

source.py says what a source is, and registry.py lists them. A source that is open also has
`configured`, its folder as written in the settings, `enabled`, and `duplicate`, whether an
earlier one already reads the same folder.
"""

import os
import stat
from pathlib import Path

from stintd import guard, registry
from stintd.antigravity import LOG, Antigravity, AntigravityAcp, AntigravityApp
from stintd.claude_transcript import Claude
from stintd.codex import ARCHIVED, SESSIONS, Codex, thread_of
from stintd.copilot import SESSIONS as COPILOT_SESSIONS
from stintd.copilot import CopilotCli
from stintd.gemini_cli import GeminiCli, home_of
from stintd.grok import DATABASE, USAGE, Grok
from stintd.grok_app import NAME as GROK_APP
from stintd.grok_app import GrokApp
from stintd.grok_sdk import NAME as GROK_SDK
from stintd.grok_sdk import STORE, GrokSdk
from stintd.opencode import NAME, OpenCode
from stintd.settings import SourceConfig
from stintd.source import SourceError, home_dir


def default_directory(source_id, environ=os.environ):
    """The usual folder for a source. Environment variables move only this."""
    kind = registry.source_type(source_id)
    if registry.is_external(source_id):
        return guard.default_directory(kind, environ)
    return kind.default_directory(environ)


def open_source(source_id, path):
    """One source, reading this folder. SourceError if its package fails."""
    kind = registry.source_type(source_id)
    return guard.Guarded(kind, path) if registry.is_external(source_id) else kind(path)


def is_external(source):
    """Whether a source comes from another package."""
    return getattr(source, "external", False)


def expand_directory(entry, source_id, environ=os.environ):
    if entry == "default":
        return default_directory(source_id, environ)
    home = home_dir(environ)
    if entry == "~":
        return home
    if entry.startswith("~/"):
        return home / entry[2:]
    return Path(entry)


def resolved_directories(source_id, config=None, environ=os.environ, problems=None):
    """Return [(entry, path)] in configured order. The same folder may appear twice.

    The usual folder of a package that fails is left out, and added to `problems`. That of one that
    is turned off is left out too, because asking for it would run its code.
    """
    source = (config.sources.get(source_id) if config else None) or SourceConfig()
    found = []
    for entry in source.directories:
        if entry == "default" and registry.is_external(source_id) and not source.enabled:
            continue
        try:
            found.append((entry, expand_directory(entry, source_id, environ)))
        except SourceError as error:
            if problems is not None:
                problems.append((source_id, str(error)))
    return found


def variables(config):
    """{variable: source id} of the variables that move the usual folder of a source."""
    found = {}
    for source_id in registry.source_ids():
        if registry.is_external(source_id) and not config.sources[source_id].enabled:
            continue
        try:
            names = registry.source_type(source_id).environment
        except SourceError:
            continue
        for name in names:
            found.setdefault(name, source_id)
    return found


def _realpath(path):
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError):
        return Path(path).absolute()


def is_dir(path):
    """Whether path is a directory. An unreadable parent counts as no."""
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except OSError:
        return False


def exists(path):
    """Whether path exists. An unreadable parent counts as no."""
    try:
        os.stat(path)
        return True
    except OSError:
        return False


def folder_problem(path):
    """None if the folder can be searched, otherwise a short reason."""
    try:
        info = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "not found"
    except OSError as error:
        return f"cannot read its folder: {error.strerror}"
    if not stat.S_ISDIR(info.st_mode):
        return "not found"
    try:
        with os.scandir(path) as entries:
            next(entries, None)
    except OSError as error:
        return f"cannot read its folder: {error.strerror}"
    return None


def default_sources(environ=os.environ):
    """The usual location of every built-in source of an agent, including ones a user may disable."""
    return [open_source(source_id, default_directory(source_id, environ)) for source_id in registry.AGENT_IDS]


def _overlap(data, roots, source_id):
    """The id of another source whose folder holds this one, or is inside it."""
    return next((other for root, other in roots.items()
                 if other != source_id and (data.is_relative_to(root) or root.is_relative_to(data))), None)


def open_sources(config=None, environ=os.environ, include_disabled=False, check_conflicts=True, problems=None,
                 packages=True):
    """Open enabled sources from a snapshot. The same folder is read once.

    A source from another package that fails is left out, and (source id, reason) is added to
    `problems`. The code of one that is turned off never runs, nor of any without `packages`.
    """
    problems = [] if problems is None else problems
    problems += registry.problems()
    opened, seen_roots, enabled_roots = [], set(), {}
    received = default_directory(registry.RECEIVED, environ)
    received_root = {_realpath(received): registry.RECEIVED}
    # The built-in ones come first, so a package never takes the folder of one.
    for source_id in registry.source_ids():
        source = (config.sources.get(source_id) if config else None) or SourceConfig()
        external = registry.is_external(source_id)
        if (external and not packages) or (not source.enabled and (external or not include_disabled)):
            continue
        seen = set()
        for entry, path in resolved_directories(source_id, config, environ, problems):
            real = _realpath(path)
            if real in seen:
                continue
            seen.add(real)
            try:
                instance = open_source(source_id, path)
            except SourceError as error:
                problems.append((source_id, f"{path}: {error}"))
                continue
            instance.configured = entry
            instance.enabled = source.enabled
            instance.duplicate = False
            data = _realpath(instance.root)
            if external and (other := _overlap(data, enabled_roots | received_root, source_id)):
                # Each file has one owner, the deepest folder. So this could take files from the other.
                problems.append((source_id, f"{path} is not read, because it overlaps the folder of {other}"))
                continue
            if (source_id, data) in seen_roots:
                instance.duplicate = True
            else:
                seen_roots.add((source_id, data))
            if source.enabled:
                other = enabled_roots.get(data)
                # A disabled source is not read, so it cannot hide a later enabled conflict.
                if other and other != source_id:
                    if check_conflicts:
                        raise ValueError(f"{source_id} and {other} share the folder {path}")
                elif other is None:
                    enabled_roots[data] = source_id
            opened.append(instance)
    # What the receiver saved is still read after it is turned off.
    if config is not None and (config.otlp_receiver or is_dir(received)):
        source = open_source(registry.RECEIVED, received)
        source.configured, source.enabled, source.duplicate = "default", True, False
        opened.append(source)
    return opened


def described(problems):
    """The problems of open_sources(), as text."""
    return [f"{source_id}: {reason}" for source_id, reason in dict.fromkeys(problems)]


def all_sources(environ=os.environ):
    return open_sources(None, environ)


def known_sources(config=None, environ=os.environ, extra=()):
    """Configured directories of built-in sources, including disabled ones, plus their defaults.

    They are for upgrading a database from before there were any others.
    """
    found, seen = [], set()

    def add(source):
        key = (getattr(source, "id", source.agent), str(source.root))
        if key not in seen:
            seen.add(key)
            found.append(source)

    for source in extra or ():
        if not is_external(source):
            add(source)
    for source in open_sources(config, environ, include_disabled=True, check_conflicts=False, packages=False):
        add(source)
    if config is not None:
        for source in open_sources(None, environ, include_disabled=True, check_conflicts=False, packages=False):
            add(source)
    return found


def owner_of(path, sources):
    """The source whose data root is the deepest one that holds this path."""
    path = Path(path)
    found = [source for source in sources if path == source.root or path.is_relative_to(source.root)]
    if not found:
        return None
    return max(found, key=lambda source: len(source.root.parts))


def source_for(path, sources=None):
    """The source that can read a file the user named, and what to read."""
    path = Path(path).absolute()
    if sources:
        probe = path.parent if path.name in (USAGE, DATABASE) else path
        matches = []
        for source in sources:
            found = source.source_of(path) or source.source_of(probe)
            if found:
                matches.append((source, found))
            elif getattr(source, "id", None) == "grok" and probe.parent == source.root and (
                (probe / DATABASE).exists() or (probe / USAGE).exists()
            ):
                matches.append((source, probe))
            elif path in (source.root, getattr(source, "directory", source.root)):
                matches.append((source, path))
        if matches:
            return max(matches, key=lambda item: len(item[0].root.parts))
    if path.parts[-3:] == LOG:
        home = path.parents[4]
        if home.name == AntigravityAcp.folder and home.parts[-4:-2] == ("providers", "antigravity"):
            return AntigravityAcp(home.parents[1]), path
        kind = AntigravityApp if home.name == "antigravity" else Antigravity
        if sources:
            wanted = "antigravity-app" if kind is AntigravityApp else "antigravity"
            for source in sources:
                if source.id == wanted and (path.is_relative_to(source.root) or home == source.directory):
                    return source, path
        return kind(home), path
    if path.name == GROK_APP:
        return GrokApp(path.parents[2]), path
    if path.name == NAME:
        return OpenCode(path.parent), path
    if path.name == GROK_SDK and path.parts[-3:-2] == (STORE,):
        # The folder is only a guess when there are fewer above it.
        return GrokSdk(path.parents[:5][-1]), path
    if thread_of(path):
        # Beside its folder of sessions are the titles.
        above = next((folder for folder in path.parents if folder.name in (SESSIONS, ARCHIVED)), None)
        return Codex(above.parent if above else path.parent), path
    if path.parts[-3:-2] == (COPILOT_SESSIONS,) and (session := (copilot := CopilotCli(path.parents[2])).source_of(path)):
        return copilot, session
    if home := home_of(path):
        return GeminiCli(home), path
    if path.name in (USAGE, DATABASE):
        path = path.parent
    if (path / DATABASE).exists() or (path / USAGE).exists():
        return Grok(), path
    return Claude(), path


def inner_folder_hint(source_id, path):
    """If the path looks like a folder inside the source, return the parent to use."""
    if source_id not in registry.source_ids():
        return None
    try:
        kind = registry.source_type(source_id)
    except SourceError:
        return None
    path = Path(path)
    return guard.outer_folder(kind, path) if registry.is_external(source_id) else kind.outer_folder(path)
