"""What Linux says, from /proc, inotify, and pidfd, and where programs keep their files there."""

import os
import select
import struct
import time
from pathlib import Path

from stintd.platforms import base

PROC = Path("/proc")
# The byte of the -shm file that SQLite keeps locked in every program that has the
# database open.
OPEN_BYTE = "128"
# From sys/inotify.h.
MODIFY, MOVED_TO, CREATE, DELETE_SELF = 0x2, 0x80, 0x100, 0x400
QUEUE_OVERFLOW, IGNORED, IS_DIR = 0x4000, 0x8000, 0x40000000
ONLY_DIRECTORIES = 0x01000000
EVENT = struct.Struct("iIII")


def _folder(environ, name, *usual):
    """A folder of the XDG Base Directory Specification."""
    return Path(environ.get(name) or Path(environ.get("HOME") or Path.home(), *usual))


def config_dir(environ=os.environ):
    """Where the settings are."""
    return _folder(environ, "XDG_CONFIG_HOME", ".config") / "stintd"


def state_dir(environ=os.environ):
    """Where stintd keeps what it saves."""
    return _folder(environ, "XDG_STATE_HOME", ".local", "state") / "stintd"


def runtime_dir(environ=os.environ):
    """The folder for the socket of the live view, which only this user can open, or None if there is none."""
    folder = environ.get("XDG_RUNTIME_DIR")
    return Path(folder) if folder else None


def make_runtime_dir():
    """Does nothing. The system makes the folder for each login, and one of stintd's own would be in its way."""


def service_manager():
    # It needs the settings, which need this module, and `stintd hook` has no use for it.
    from stintd.systemd import Systemd

    return Systemd()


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
    start_is_recorded = True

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


class LinuxWatcher(base.Watcher):
    """Python has no inotify module, so this calls the C library. It says everything, so nothing looks by itself."""

    def __init__(self, look_seconds=None):
        # Takes several times as long as the rest of this module, and `stintd hook` does not watch anything.
        import ctypes

        self.libc = ctypes.CDLL(None, use_errno=True)
        self.libc.inotify_init1.argtypes = [ctypes.c_int]
        self.libc.inotify_init1.restype = ctypes.c_int
        self.libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        self.libc.inotify_add_watch.restype = ctypes.c_int
        self.libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        self.libc.inotify_rm_watch.restype = ctypes.c_int
        self.fd = self.libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "cannot watch files")
        # The path of each watched folder, and which folders below it to watch.
        self.folders = {}

    def close(self):
        os.close(self.fd)

    def fileno(self):
        return self.fd

    def add(self, folder, wanted=None):
        mask = MODIFY | MOVED_TO | CREATE | DELETE_SELF | ONLY_DIRECTORIES
        number = self.libc.inotify_add_watch(self.fd, os.fsencode(folder), mask)
        if number < 0:
            return False
        self.folders[number] = Path(folder), wanted
        return True

    def add_tree(self, top, wanted):
        results = []
        for folder, below, _ in os.walk(top):
            results.append(self.add(folder, wanted))
            below[:] = [name for name in below if wanted(Path(folder, name))]
        return bool(results) and all(results)

    def remove(self, unwanted, keep=()):
        unwanted = [Path(folder) for folder in unwanted]
        keep = [Path(folder) for folder in keep]
        for number, (folder, _) in list(self.folders.items()):
            if any(folder == top or folder.is_relative_to(top) for top in keep):
                continue
            if any(folder == top or folder.is_relative_to(top) for top in unwanted):
                self.libc.inotify_rm_watch(self.fd, number)
                self.folders.pop(number, None)

    def read(self):
        changed, look_again = set(), False
        while True:
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                return changed, look_again
            position = 0
            while position < len(data):
                number, mask, _, length = EVENT.unpack_from(data, position)
                position += EVENT.size
                name = os.fsdecode(data[position : position + length].rstrip(b"\0"))
                position += length
                if mask & QUEUE_OVERFLOW:
                    look_again = True
                elif number in self.folders:
                    folder, wanted = self.folders[number]
                    path = folder / name
                    if mask & IGNORED:
                        # It is gone.
                        del self.folders[number]
                        if wanted is None:
                            changed.add(folder)
                    elif name and (wanted is None or not mask & IS_DIR):
                        changed.add(path)
                    elif name and wanted(path):
                        # Files may have appeared inside before it was watched.
                        self.add_tree(path, wanted)
                        look_again = True


class LinuxExits(base.Exits):
    """A pidfd for each process, in one epoll."""

    def __init__(self):
        self.epoll = select.epoll()
        # {pid: its pidfd}
        self.descriptors = {}

    def fileno(self):
        return self.epoll.fileno()

    def follow(self, pids):
        for pid in self.descriptors.keys() - pids:
            self._drop(pid)
        complete = True
        for pid in pids - self.descriptors.keys():
            try:
                descriptor = os.pidfd_open(pid)
            except OSError:
                complete = False
                continue
            try:
                self.epoll.register(descriptor, select.EPOLLIN)
            except OSError:
                # Linux limits how much one user can wait for, in fs.epoll.max_user_watches.
                os.close(descriptor)
                complete = False
                continue
            self.descriptors[pid] = descriptor
        return complete

    def _drop(self, pid):
        descriptor = self.descriptors.pop(pid)
        self.epoll.unregister(descriptor)
        os.close(descriptor)

    def read(self):
        ready = {descriptor for descriptor, _ in self.epoll.poll(0)}
        ended = {pid for pid, descriptor in self.descriptors.items() if descriptor in ready}
        for pid in ended:
            self._drop(pid)
        return ended

    def close(self):
        self.follow(set())
        self.epoll.close()
