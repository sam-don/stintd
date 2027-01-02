"""What differs between operating systems. See docs/decisions/0022-one-platform-layer.md.

Only the module of this system is loaded, because `stintd hook` runs before and after every tool of an agent.
A system without one fails when something is asked of it, not when stintd starts.
"""

import os
import sys

from stintd.platforms.base import Held, Locks, Processes, Unsupported

__all__ = ("PROC", "Held", "Locks", "Processes", "Unsupported", "processes", "uptime_ns")

if sys.platform == "linux":
    from stintd.platforms.linux import PROC, uptime_ns
else:
    PROC = Processes()

    def uptime_ns():
        raise Unsupported()


def processes(proc=PROC):
    """The Processes that `proc` stands for. A path is a folder like Linux's /proc, on every system."""
    if isinstance(proc, (str, os.PathLike)):
        from stintd.platforms import linux

        return linux.LinuxProcesses(proc)
    return proc
