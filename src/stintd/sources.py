"""The agents stintd can read.

A source has:

- `id`: its name in settings
- `agent`: its name in events
- `name`: its name in the log
- `directory`: the folder the user configured
- `root`: the folder that holds its sessions, which may not exist
- `watches(parts)`: whether to watch the folder at this path below the root
- `source_of(path)`: which session a changed file belongs to, or None
- `find()`: every session
- `stat(path)`: (size, time) of a session, which change when it does
- `follow(path, content="metadata_only")`: an object with `update()`, which returns
  the transcript so far, `forget(events)`, called when events are saved, and `keep`,
  whether to hold on to it when the session is quiet
- `read(path, content="full")`: a whole session, once
- `originals(transcripts)`: (as read, without copies) pairs
"""

import os
import stat
from pathlib import Path

from stintd.antigravity import LOG, Antigravity, AntigravityAcp, AntigravityApp
from stintd.claude_transcript import Claude, Cowork
from stintd.grok import DATABASE, USAGE, Grok
from stintd.grok_app import NAME as GROK_APP
from stintd.grok_app import GrokApp
from stintd.opencode import NAME, OpenCode
from stintd.otlp_source import OtlpSource, spool_dir
from stintd.settings import SOURCE_IDS, SourceConfig
from stintd.t3code import antigravity_dir

TYPES = {
    "claude": Claude,
    "claude-cowork": Cowork,
    "antigravity": Antigravity,
    "antigravity-app": AntigravityApp,
    "antigravity-acp": AntigravityAcp,
    "grok": Grok,
    "grok-app": GrokApp,
    "opencode": OpenCode,
}
INNER = {
    "claude": ("projects", "sessions"),
    "claude-cowork": (),
    "antigravity": ("brain", "conversations", "presence"),
    "antigravity-app": ("brain", "conversations", "presence"),
    # Below <instance>/antigravity-acp.
    "antigravity-acp": ("brain", "conversations", "presence"),
    "grok": ("agent-host",),
    "grok-app": ("User",),
    "opencode": ("opencode.db",),
}


def default_directory(source_id, environ=os.environ):
    """The built-in folder for a source. Environment variables move only this."""
    home = Path(environ.get("HOME") or Path.home())
    if source_id == "claude":
        return Path(environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    if source_id == "claude-cowork":
        config = Path(environ.get("XDG_CONFIG_HOME") or home / ".config")
        return config / "Claude" / "local-agent-mode-sessions"
    if source_id == "antigravity":
        return home / ".gemini" / "antigravity-cli"
    if source_id == "antigravity-app":
        return home / ".gemini" / "antigravity"
    if source_id == "antigravity-acp":
        return antigravity_dir(environ)
    if source_id == "grok":
        return Path(environ.get("GROK_HOME") or home / ".grok")
    if source_id == "grok-app":
        config = Path(environ.get("XDG_CONFIG_HOME") or home / ".config")
        return config / "Cursor"
    if source_id == "opencode":
        data = Path(environ.get("XDG_DATA_HOME") or home / ".local" / "share")
        return data / "opencode"
    raise ValueError(f"unknown source {source_id}")


def expand_directory(entry, source_id, environ=os.environ):
    if entry == "default":
        return default_directory(source_id, environ)
    home = Path(environ.get("HOME") or Path.home())
    if entry == "~":
        return home
    if entry.startswith("~/"):
        return home / entry[2:]
    return Path(entry)


def resolved_directories(source_id, config=None, environ=os.environ):
    """Return [(entry, path)] in configured order. The same folder may appear twice."""
    source = (config.sources.get(source_id) if config else None) or SourceConfig()
    found = []
    for entry in source.directories:
        path = expand_directory(entry, source_id, environ)
        found.append((entry, path))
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
    """The built-in location of every source, including ones a user may disable."""
    return [TYPES[source_id](default_directory(source_id, environ)) for source_id in SOURCE_IDS]


def open_sources(config=None, environ=os.environ, include_disabled=False, check_conflicts=True):
    """Open enabled sources from a snapshot. The same folder is read once."""
    opened, seen_roots, enabled_roots = [], set(), {}
    for source_id in SOURCE_IDS:
        source = (config.sources.get(source_id) if config else None) or SourceConfig()
        if not source.enabled and not include_disabled:
            continue
        seen = set()
        for entry, path in resolved_directories(source_id, config, environ):
            real = _realpath(path)
            if real in seen:
                continue
            seen.add(real)
            instance = TYPES[source_id](path)
            instance.configured = entry
            instance.enabled = source.enabled
            instance.duplicate = False
            data = _realpath(instance.root)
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
    if config is not None and (config.otlp_receiver or is_dir(spool_dir(environ))):
        opened.append(OtlpSource(spool_dir(environ)))
    return opened


def all_sources(environ=os.environ):
    return open_sources(None, environ)


def known_sources(config=None, environ=os.environ, extra=()):
    """Configured directories, including disabled ones, plus the built-in defaults."""
    found, seen = [], set()

    def add(source):
        key = (getattr(source, "id", source.agent), str(source.root))
        if key not in seen:
            seen.add(key)
            found.append(source)

    for source in extra or ():
        add(source)
    for source in open_sources(config, environ, include_disabled=True, check_conflicts=False):
        add(source)
    if config is not None:
        for source in open_sources(None, environ, include_disabled=True, check_conflicts=False):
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
    if path.name in (USAGE, DATABASE):
        path = path.parent
    if (path / DATABASE).exists() or (path / USAGE).exists():
        return Grok(), path
    return Claude(), path


def inner_folder_hint(source_id, path):
    """If the path looks like a folder inside the source, return the parent to use."""
    path = Path(path)
    if source_id == "antigravity-acp":
        # <directory>/<instance>/antigravity-acp, or a folder inside that
        data = path.parent if path.name in INNER[source_id] else path
        return data.parent.parent if data.name == AntigravityAcp.folder else None
    for name in INNER.get(source_id, ()):
        if path.name == name:
            return path.parent
    return None
