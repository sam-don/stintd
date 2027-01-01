"""What Linux says about running processes. Every function takes the /proc to read."""

import os
from pathlib import Path

PROC = Path("/proc")


def _stat(pid, proc):
    """The fields of /proc/<pid>/stat from the third one, or None if it is gone."""
    try:
        text = (proc / str(pid) / "stat").read_text(errors="replace")
    except OSError:
        return None
    if ")" not in text:
        return None
    # The command name is in parentheses and may contain spaces, so split after it.
    found = text.rpartition(")")[2].split()
    return found if len(found) > 19 else None


def process_start(pid, proc=PROC):
    """The kernel's start time for a process, as text, or None if it is gone or has ended."""
    found = _stat(pid, proc)
    return found[19] if found and found[0] not in ("Z", "X") else None


def started_ms(pid, proc=PROC):
    """When a process started, in milliseconds since 1970, or 0."""
    ticks = process_start(pid, proc)
    try:
        lines = (proc / "stat").read_text().splitlines()
    except OSError:
        return 0
    booted = next((line.split()[1] for line in lines if line.startswith("btime ")), 0)
    return int(booted) * 1000 + int(ticks) * 1000 // os.sysconf("SC_CLK_TCK") if ticks else 0


def parents(proc=PROC):
    """{pid: the pid of its parent} for every process."""
    found = {}
    for folder in proc.iterdir():
        if folder.name.isdigit():
            stat = _stat(folder.name, proc)
            if stat:
                found[int(folder.name)] = int(stat[1])
    return found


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
    try:
        return (proc / str(pid) / "comm").read_text(errors="replace").strip()
    except OSError:
        return ""


def arguments(pid, proc=PROC):
    """The command line of a program, or [] if it is gone."""
    try:
        # A program that changed it can leave out the last separator, or add more.
        line = (proc / str(pid) / "cmdline").read_bytes().rstrip(b"\0")
    except OSError:
        return []
    return [os.fsdecode(part) for part in line.split(b"\0")] if line else []


def environment(pid, proc=PROC):
    """The environment a process was started with, or None if it cannot be read."""
    try:
        data = (proc / str(pid) / "environ").read_bytes()
    except OSError:
        return None
    if not data:
        # A process that is ending has none left, which says nothing about how it began.
        return None
    pairs = (item.partition(b"=") for item in data.split(b"\0") if b"=" in item)
    return {os.fsdecode(name): os.fsdecode(value) for name, _, value in pairs}


def open_files(pid, proc=PROC):
    """The paths a process has open."""
    found = []
    try:
        entries = sorted((proc / str(pid) / "fd").iterdir())
    except OSError:
        return found
    for entry in entries:
        try:
            found.append(os.readlink(entry))
        except OSError:
            # Closed just now.
            pass
    return found
