"""What stintd asks of an operating system. Each system has a module that answers.

What is not known is said to be unknown, and never guessed.
"""

import sys
from dataclasses import dataclass


class Unsupported(OSError):
    """stintd cannot ask this of the system it runs on. It is an OSError, so one agent does not hide the others."""

    def __init__(self):
        super().__init__(None, f"stintd does not support this on {sys.platform} yet")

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
        """Held if a program has locked the whole file with flock(), or None if nobody has."""
        raise Unsupported()

    def users(self, database):
        """The processes that have an SQLite database open.

        Where the database, or a file that SQLite keeps next to it while it is open, is missing, nobody has it open.
        A system can say so with an empty set or with FileNotFoundError. Any other OSError means that it is not known.
        """
        raise Unsupported()


class Processes:
    """What the system says about running processes. This is what `proc` stands for, wherever it is passed on."""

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
