"""What differs between operating systems. See docs/decisions/0022-one-platform-layer.md.

Only the module of this system is loaded, because `stintd hook` runs before and after every tool of an agent.
A system without one fails when something is asked of it, not when stintd starts.
"""

import os
import sys

from stintd.platforms.base import Exits, Held, Locks, Processes, Unsupported, Watcher

__all__ = ("PROC", "Exits", "Held", "Locks", "Processes", "Unsupported", "Watcher", "exits", "processes", "uptime_ns",
           "wake_pipe", "watcher")

if sys.platform == "linux":
    from stintd.platforms.linux import PROC, LinuxExits as exits, LinuxWatcher as watcher, uptime_ns
else:
    PROC = Processes()

    def uptime_ns():
        raise Unsupported()

    def watcher():
        raise Unsupported()

    def exits():
        raise Unsupported()


def processes(proc=PROC):
    """The Processes that `proc` stands for. A path is a folder like Linux's /proc, on every system."""
    if isinstance(proc, (str, os.PathLike)):
        from stintd.platforms import linux

        return linux.LinuxProcesses(proc)
    return proc


def wake_pipe():
    """(the end to read, the end to write) of a pipe that wakes up a program that waits. Neither end ever blocks."""
    # Not pipe2(), which macOS does not have. Python closes both when another program is started.
    ends = os.pipe()
    for end in ends:
        os.set_blocking(end, False)
    return ends
