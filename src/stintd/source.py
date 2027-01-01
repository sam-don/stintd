"""What a source is: the part of stintd that knows one agent.

Every agent is read through this class, the built-in ones and those in other packages.
docs/adding-an-agent.md shows how to write one, and docs/events.md what it must produce.
"""

import os
import sys
from pathlib import Path

from stintd.events import DEFAULT_CONTENT
from stintd.processes import PROC


class SourceError(OSError):
    """Something went wrong in a source. The text is shown to the user, so never quote a session in it.

    Of any other error only the type and the line are shown.
    """

    def __init__(self, reason):
        super().__init__(None, reason)

    def __str__(self):
        return self.strerror


def home_dir(environ=os.environ, platform=None):
    windows = environ.get("USERPROFILE") if (platform or sys.platform) == "win32" else None
    return Path(environ.get("HOME") or windows or Path.home())


def config_home(environ=os.environ, platform=None):
    """The folder in which desktop apps keep their data, where Electron looks for it."""
    platform = platform or sys.platform
    if platform == "darwin":
        return home_dir(environ, platform) / "Library" / "Application Support"
    if platform == "win32":
        return Path(environ.get("APPDATA") or Path(environ.get("USERPROFILE") or home_dir(environ, platform)) / "AppData" / "Roaming")
    return Path(environ.get("XDG_CONFIG_HOME") or home_dir(environ, platform) / ".config")


class Source:
    """Finds and reads the sessions of one agent.

    `default_directory`, `source_of`, `find` and `follow` must be defined. The rest works as it is.
    Nothing here may write to the agent's files.
    """

    # Its name in settings, and the name of its entry point.
    id = None
    # Its name in events. Several sources can belong to one agent.
    agent = None
    # Its name in the log and in `stintd doctor`.
    name = None
    # Variables of this agent that move its default folder. The installed service gets them too.
    # XDG variables and HOME need no mention.
    environment = ()
    # Folders inside its folder that someone may name by mistake.
    inner = ()
    # Whether the pid of a live session runs that session and no other. Only then can the pid
    # say which program started the session.
    own_process = False
    # Whether one path of find() holds many sessions, like a database. Otherwise every event must have
    # the session id of its Transcript.
    many_sessions = False
    # Whether each event names its own agent, and each Transcript the `input` it came by. Only for what the
    # OTLP receiver saved, because `agent` says whose events another package may give.
    many_agents = False

    @classmethod
    def default_directory(cls, environ=os.environ):
        """The usual folder of this agent, which may not exist."""
        raise NotImplementedError

    @classmethod
    def outer_folder(cls, path):
        """The folder to use instead, if this one looks like a folder inside it. Otherwise None."""
        return path.parent if path.name in cls.inner else None

    def __init__(self, directory=None):
        # The folder in the settings, and the one below it (or the same) that holds the sessions.
        self.directory = Path(directory or self.default_directory())
        self.root = self.directory

    # Finding sessions. A path stands for one session file, database, or folder.

    def watches(self, parts):
        """Whether to watch the folder at this path below the root, given as a tuple of names."""
        return True

    def source_of(self, path):
        """The path, as find() gives it, that has to be read again when this file changes, or None."""
        raise NotImplementedError

    def find(self):
        """The path of every session. No folder means no sessions, not an error."""
        raise NotImplementedError

    def stat(self, path):
        """(size, time in nanoseconds), of which at least one changes whenever the session does."""
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns

    # Reading them.

    def follow(self, path, content=DEFAULT_CONTENT):
        """An object that reads a session as it grows, and keeps no more content than `content` allows.

        - `update()` reads what is new and returns the Transcript so far
        - `forget(events)` says that these events are saved, so they need not be returned again
        - `keep` is whether to hold on to this object when the session has been quiet for an hour
        """
        raise NotImplementedError

    def read(self, path, content="full"):
        """The Transcript of a whole session, once."""
        return self.follow(path, content=content).update()

    def originals(self, transcripts):
        """[(transcript as read, the same without what it copied from the others)].

        What two of them still share belongs to the first by transcript.originals_first().
        """
        return [(t, t) for t in transcripts]

    # What its running sessions are doing.

    def live(self, proc=PROC):
        """A Session for each one that is open now."""
        return []

    def live_folders(self):
        """The folders whose files change when the answer of live() may change."""
        return []
