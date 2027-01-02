"""What the system says about running processes.

Every function takes `proc`, which stands for the system to ask. Pass on the one you were given. What it
is differs between systems, so nothing else may look inside. See docs/decisions/0022-one-platform-layer.md.
"""

from stintd.platforms import PROC, processes

# The clock can be set a little between the start of a process and what it writes down.
MARGIN_MS = 2000


def process_start(pid, proc=PROC):
    """The system's start time for a process, as text, or None if it is gone or has ended."""
    return processes(proc).start(pid)


def started_ms(pid, proc=PROC):
    """When a process started, in milliseconds since 1970, or 0."""
    return processes(proc).started_ms(pid)


def ran_at(pid, moment_ms, proc=PROC):
    """Whether the process that has this number now had it at that moment, in milliseconds since 1970.

    So it is the one that an agent wrote down then, and not a later one. None if it is gone, or one of the times is not known.
    """
    started = started_ms(pid, proc)
    return started <= moment_ms + MARGIN_MS if started and moment_ms else None


def parents(proc=PROC):
    """{pid: the pid of its parent} for every process."""
    return processes(proc).parents()


def below(top, parent_of):
    """A process and everything it started, nearest first."""
    children = {}
    for pid, parent in parent_of.items():
        children.setdefault(parent, []).append(pid)
    found, seen = [top], {top}
    for pid in found:
        for child in sorted(children.get(pid, ())):
            if child not in seen:
                seen.add(child)
                found.append(child)
    return found


def above(pid, parent_of):
    """A process and those it was started by, nearest first."""
    found = []
    while pid and pid not in found:
        found.append(pid)
        pid = parent_of.get(pid)
    return found


def command(pid, proc=PROC):
    """The short name of a program, or "" if it is gone."""
    return processes(proc).command(pid)


def named(pid, names, proc=PROC):
    """Whether a program goes by a name that begins with one of these, given as a tuple."""
    return processes(proc).named(pid, names)


def arguments(pid, proc=PROC):
    """The command line of a program, or [] if it is gone."""
    return processes(proc).arguments(pid)


def environment(pid, proc=PROC):
    """The environment a process was started with, or None if it cannot be read."""
    return processes(proc).environment(pid)


def open_files(pid, proc=PROC):
    """The paths a process has open."""
    return processes(proc).open_files(pid)
