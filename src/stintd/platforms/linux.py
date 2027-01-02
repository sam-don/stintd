"""What Linux says, from /proc."""

import os
import time
from pathlib import Path

from stintd.platforms import base

PROC = Path("/proc")
# The byte of the -shm file that SQLite keeps locked in every program that has the
# database open.
OPEN_BYTE = "128"


def uptime_ns():
    """Goes on while the computer sleeps, and does not change when someone sets the clock."""
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


class LinuxLocks(base.Locks):
    def __init__(self, text):
        # {inode: [(kind, pid, first byte)]}
        self.held = {}
        for line in text.splitlines():
            parts = line.split()
            # A line with "->" is a program waiting for the lock, not holding it.
            if len(parts) == 8 and parts[1] != "->":
                self.held.setdefault(int(parts[5].rpartition(":")[2]), []).append((parts[1], int(parts[4]), parts[6]))

    def holder(self, path):
        try:
            held = self.held.get(os.stat(path).st_ino, [])
        except OSError:
            return None
        # 0 or -1 is not a process that can be seen from here.
        return next((base.Held(pid if pid > 0 else None) for kind, pid, _ in held if kind == "FLOCK"), None)

    def users(self, database):
        held = self.held.get(os.stat(f"{database}-shm").st_ino, [])
        # A lock that belongs to an open file and not to a process has -1 here.
        return {pid for _, pid, first in held if first == OPEN_BYTE and pid > 0}


class LinuxProcesses(base.Processes):
    def __init__(self, folder=PROC):
        self.folder = Path(folder)

    def _stat(self, pid):
        """The fields of /proc/<pid>/stat from the third one, or None if it is gone."""
        try:
            text = (self.folder / str(pid) / "stat").read_text(errors="replace")
        except OSError:
            return None
        if ")" not in text:
            return None
        # The command name is in parentheses and may contain spaces, so split after it.
        found = text.rpartition(")")[2].split()
        return found if len(found) > 19 else None

    def start(self, pid):
        # In ticks since the computer started.
        found = self._stat(pid)
        return found[19] if found and found[0] not in ("Z", "X") else None

    def same_start(self, pid, recorded):
        # Agents write down the same ticks here, so there is no other form that cannot be read.
        started = self.start(pid)
        return started is not None and started == recorded

    def started_ms(self, pid):
        ticks = self.start(pid)
        try:
            lines = (self.folder / "stat").read_text().splitlines()
        except OSError:
            return 0
        booted = next((line.split()[1] for line in lines if line.startswith("btime ")), 0)
        return int(booted) * 1000 + int(ticks) * 1000 // os.sysconf("SC_CLK_TCK") if ticks else 0

    def parents(self):
        found = {}
        for folder in self.folder.iterdir():
            if folder.name.isdigit():
                stat = self._stat(folder.name)
                if stat:
                    found[int(folder.name)] = int(stat[1])
        return found

    def command(self, pid):
        try:
            return (self.folder / str(pid) / "comm").read_text(errors="replace").strip()
        except OSError:
            return ""

    def arguments(self, pid):
        try:
            # A program that changed it can leave out the last separator, or add more.
            line = (self.folder / str(pid) / "cmdline").read_bytes().rstrip(b"\0")
        except OSError:
            return []
        return [os.fsdecode(part) for part in line.split(b"\0")] if line else []

    def environment(self, pid):
        try:
            data = (self.folder / str(pid) / "environ").read_bytes()
        except OSError:
            return None
        if not data:
            # A process that is ending has none left, which says nothing about how it began.
            return None
        pairs = (item.partition(b"=") for item in data.split(b"\0") if b"=" in item)
        return {os.fsdecode(name): os.fsdecode(value) for name, _, value in pairs}

    def open_files(self, pid):
        found = []
        try:
            entries = sorted((self.folder / str(pid) / "fd").iterdir())
        except OSError:
            return found
        for entry in entries:
            try:
                found.append(os.readlink(entry))
            except OSError:
                # Closed just now.
                pass
        return found

    def boot_id(self):
        return (self.folder / "sys" / "kernel" / "random" / "boot_id").read_text().strip()

    def locks(self):
        return LinuxLocks((self.folder / "locks").read_text())
