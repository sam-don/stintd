"""What differs between operating systems. See docs/decisions/0022-one-platform-layer.md.

Only the module of this system is loaded, because `stintd hook` runs before and after every tool of an agent.
A system without one fails when something is asked of it, not when stintd starts.

Besides the classes of base.py, each module has these:

config_dir(environ)   where the settings are
state_dir(environ)    where stintd keeps what it saves
runtime_dir(environ)  the folder for the socket of the live view. It is only named, because clients ask too. None only
                      where XDG_RUNTIME_DIR is needed and not set, which the log then says. A folder whose name is too
                      long for a socket is not None: opening the socket fails, and the log says why.
make_runtime_dir()    makes that folder, private to this user, if it belongs to stintd and not to the system. The
                      service asks this before it opens the socket. After an OSError there is no live view.
service_manager()     the ServiceManager
uptime_ns()           the time since the computer started. It goes on during sleep, and ignores changes of the clock.

macOS has no folders and no service manager yet, see https://github.com/Sam-Don/stintd/issues/20.
"""

import os
import sys

from stintd.platforms.base import Exits, Held, Locks, Processes, ServiceManager, Unsupported, Watcher

__all__ = ("PROC", "Exits", "Held", "Locks", "Processes", "ServiceManager", "Unsupported", "Watcher", "config_dir", "exits",
           "make_runtime_dir", "processes", "runtime_dir", "service_manager", "state_dir", "uptime_ns", "wake_pipe", "watcher")


def _unsupported(*_, **__):
    raise Unsupported()


if sys.platform == "linux":
    from stintd.platforms.linux import (
        PROC, LinuxExits as exits, LinuxWatcher as watcher, config_dir, make_runtime_dir, runtime_dir,
        service_manager, state_dir, uptime_ns,
    )
elif sys.platform == "darwin":
    from stintd.platforms.macos import PROC, MacExits as exits, MacWatcher as watcher, uptime_ns

    config_dir = state_dir = runtime_dir = make_runtime_dir = service_manager = _unsupported
else:
    PROC = Processes()
    config_dir = state_dir = runtime_dir = make_runtime_dir = service_manager = uptime_ns = _unsupported
    watcher = exits = _unsupported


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
