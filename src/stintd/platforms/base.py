"""What stintd asks of an operating system. Each system has a module that answers.

What is not known is said to be unknown, and never guessed.
"""

import sys
from dataclasses import dataclass


class Unsupported(OSError):
    """stintd cannot ask this of the system it runs on. It is an OSError, so one agent does not hide the others."""

    def __init__(self, message=None):
        super().__init__(None, message or f"stintd does not support this on {sys.platform} yet")

    def __str__(self):
        return self.strerror


@dataclass(frozen=True)
class Held:
    """A lock that a program holds."""

    # None when the system says that it is held, and not by whom.
    pid: int | None


class Locks:
    """The file locks at one moment."""

    def holder(self, path):
        """Held if a program has locked the whole file with flock(), or None if nobody has.

        A system that does not tell the kinds of locks apart says it for every kind. OSError if it cannot look.
        """
        raise Unsupported()

    def users(self, database):
        """The processes that have an SQLite database open.

        Where the database, or a file that SQLite keeps next to it while it is open, is missing, nobody has it open.
        A system can say so with an empty set or with FileNotFoundError. Any other OSError means that it is not known.
        """
        raise Unsupported()


class Processes:
    """What the system says about running processes. This is what `proc` stands for, wherever it is passed on."""

    # Whether programs that write down when a process started use the text of start(), as they do on Linux. Elsewhere T3 Code
    # and Grok Build's SDK write down nothing about it, so only the time of a record can tell whose it is.
    start_is_recorded = False

    def start(self, pid):
        """When it started, or None if it is gone or has ended.

        The text only means something next to another answer of this method. What an agent wrote down is for
        same_start().
        """
        raise Unsupported()

    def same_start(self, pid, recorded):
        """Whether the process that runs now is the one whose start an agent wrote down.

        `recorded` is the text that Claude Code writes on this system, which can be another form than that of start().
        False if the process is gone or is another one. None if it runs and the text cannot be read, so nobody can tell.
        """
        raise Unsupported()

    def started_ms(self, pid):
        """When it started, in milliseconds since 1970, or 0."""
        raise Unsupported()

    def parents(self):
        """{pid: the pid of its parent} for every process."""
        raise Unsupported()

    def command(self, pid):
        """The short name of a program, or "" if it is gone."""
        raise Unsupported()

    def named(self, pid, names):
        """Whether a program goes by a name that begins with one of these, given as a tuple."""
        return self.command(pid).startswith(names)

    def arguments(self, pid):
        """The command line of a program, or [] if it is gone."""
        raise Unsupported()

    def environment(self, pid):
        """The environment a process was started with, or None if it cannot be read or the system hides it."""
        raise Unsupported()

    def open_files(self, pid):
        """The paths a process has open."""
        raise Unsupported()

    def boot_id(self):
        """A name for the time since the computer started. OSError if it cannot be read."""
        raise Unsupported()

    def locks(self):
        """The Locks that are held now. One look is enough for many files."""
        raise Unsupported()


class Watcher:
    """Says which files change in some folders. select() and poll() can wait for it.

    It can be ready with nothing to report, because some systems do not say everything and have to look now and then.
    """

    def __init__(self, look_seconds=None):
        """How often to look on such a system. Less often costs less, and then some changes are told later."""

    def fileno(self):
        raise Unsupported()

    def add(self, folder, wanted=None):
        """Watch one folder, and each new folder below it that wanted(path) accepts. Adding it again changes nothing.

        False if that is not possible.
        """
        raise Unsupported()

    def add_tree(self, top, wanted):
        """Watch a folder and those under it that wanted(path) accepts. False if any part failed."""
        raise Unsupported()

    def remove(self, unwanted, keep=()):
        """Stop watching these folders and those below them, unless a kept root still needs them."""
        raise Unsupported()

    def read(self):
        """(changed files, whether to look at everything again), without waiting.

        A folder that was added without `wanted` is not followed further down. Then a new folder in it is among the
        changed files, and so is the folder itself when it is gone.
        """
        raise Unsupported()

    def close(self):
        raise Unsupported()


class Exits:
    """Says when one of some processes ends. select() and poll() can wait for it.

    It has one descriptor for all of them, and can be ready with nothing to report.
    """

    def fileno(self):
        raise Unsupported()

    def follow(self, pids):
        """Follow these processes and no others. They need not be children of this one.

        False if one cannot be followed, which mostly means that it has ended. The next call tries it again.
        """
        raise Unsupported()

    def read(self):
        """The processes that have ended, without waiting. Each is told once, and not followed after that."""
        raise Unsupported()

    def close(self):
        raise Unsupported()


class ServiceManager:
    """Runs stintd in the background, from now on and after every login."""

    # What the user knows it by.
    name = None

    def install(self):
        """Install the service and start it, or start it again with this version. Returns what to tell the user.

        OSError, RuntimeError, or ValueError if it cannot.
        """
        raise Unsupported()

    def remove(self):
        """Stop the service and remove it, if it is installed. Returns what to tell the user."""
        raise Unsupported()

    def available(self):
        """Whether this computer has this service manager."""
        raise Unsupported()

    def installed(self):
        """Whether the service is installed, which does not say that it runs."""
        raise Unsupported()

    def forget_failed_install(self):
        """Remove what install() has left, or it would look installed.

        Only to be called when install() has just failed, and the service was not installed before. So a system need not
        find out whether an install worked. It can keep one that starts at the next login even so.
        """
        raise Unsupported()

    def environment(self):
        """The variables that the installed service gets from stintd, or {} if it is not installed."""
        raise Unsupported()

    def log_hint(self):
        """The command that shows the log of the service."""
        raise Unsupported()
