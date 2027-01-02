"""What macOS says, from libproc, sysctl, F_GETLK, and kqueue, and where stintd keeps its files there.

Apple calls libproc private and can change it. So an answer that fails or has another size means that it is not known.
canary/macos_probe.py asks a Mac whether what this takes for granted is true. The numbers come from Apple's headers:
sys/proc_info.h, sys/sysctl.h, sys/fcntl.h, and sys/event.h.
"""

import errno
import fcntl
import functools
import os
import re
import resource
import select
import stat
import struct
import sys
import time
from pathlib import Path

from stintd.platforms import base

PROC_PIDLISTFDS, PROC_PIDTBSDINFO = 1, 3
PROC_PIDFDVNODEINFO, PROC_PIDFDVNODEPATHINFO, VNODE = 1, 2, 1
CTL_KERN, KERN_PROCARGS2 = 1, 49
# struct proc_bsdinfo. The parent is field 4, the name is field 12, and the start is the last two, in seconds and microseconds.
BSD_INFO = struct.Struct("12I16s32s5Ii2Q")
FD_INFO = struct.Struct("iI")
# struct vnode_fdinfo, with only the flags it was opened with, the device, and the inode by name. vnode_fdinfowithpath
# begins with the same, and then has the path.
FILE_INFO = struct.Struct("I20xI4xQ136x")
PATH_INFO = struct.Struct("I20xI4xQ136x1024s")
# struct flock: start, length, pid, type, whence.
FLOCK = struct.Struct("qqihh")
# For a program that only wants to be told what happens to a file. Then the disk can still be ejected.
O_EVTONLY = 0x8000
# What the system puts after the variables of a process. One of these is the first of them.
ADDED = {b"ptr_munge", b"stack_guard", b"malloc_entropy", b"main_stack", b"pfz"}
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
# What Claude Code writes down, in UTC, such as "Sat Jan  2 06:12:40 2027".
DATE = re.compile(rf"[A-Z][a-z]{{2}} ({'|'.join(MONTHS)}) +(\d{{1,2}}) (\d\d):(\d\d):(\d\d) (\d{{4}})", re.ASCII)
# How many locked files to remember the processes of.
REMEMBERED = 1000

# A folder does not say that a file in it grew, so a watcher looks at every file this often.
LOOK_SECONDS = 5
# select() cannot wait for a descriptor above this.
OPEN_FILES = 1024
# How many of them the watchers of this process can have together. launchd allows only 256 open files at first.
MOST = 512
# Files that did not change for so long are only looked at regularly.
RECENT_NS = 24 * 3600 * 10**9
# Only these are opened. When a program closes a file, it loses its own locks on that file. So this must never open one
# that SQLite uses, because stintd reads the databases of agents too.
LOGS = (".jsonl", ".json")

# How long the path of a socket can be. struct sockaddr_un has 104 bytes for it, and the last one ends it.
SOCKET_BYTES = 103


def _folder(environ, name, *usual):
    """Where a variable of the XDG Base Directory Specification says, or else below Application Support."""
    given = environ.get(name)
    if given:
        return Path(given, "stintd")
    return Path(environ.get("HOME") or Path.home(), "Library", "Application Support", "stintd", *usual)


def config_dir(environ=os.environ):
    """Where the settings are."""
    return _folder(environ, "XDG_CONFIG_HOME")


def state_dir(environ=os.environ):
    """Where stintd keeps what it saves. Not next to the settings, which the service watches."""
    return _folder(environ, "XDG_STATE_HOME", "state")


def runtime_dir(environ=os.environ):
    """The folder for the socket of the live view, which only this user can open."""
    return Path(environ.get("XDG_RUNTIME_DIR") or state_dir(environ) / "run")


def make_runtime_dir():
    """Makes the folder that runtime_dir() names, private to this user. One that the user named is not made.

    OSError also when the socket would have a name that is too long for the system.
    """
    # The feed needs this module.
    from stintd.feed import NAME

    folder = runtime_dir()
    path = folder / NAME
    if (length := len(os.fsencode(path))) > SOCKET_BYTES:
        raise OSError(f"the path of the socket is too long, with {length} bytes where macOS takes {SOCKET_BYTES}: {path}. "
                      "Set XDG_RUNTIME_DIR to a shorter private folder")
    if os.environ.get("XDG_RUNTIME_DIR"):
        return
    folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.mkdir(exist_ok=True, mode=0o700)
    try:
        # Everything below is about this descriptor, so nobody can swap the folder for a link meanwhile.
        descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        # Which of the two a link gives depends on the system.
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise OSError(f"{folder} is not a folder of this user") from None
        raise
    try:
        about = os.fstat(descriptor)
        if about.st_uid != os.getuid():
            raise OSError(f"{folder} is not a folder of this user")
        # It may be from before, with other permissions.
        if about.st_mode & 0o077:
            os.fchmod(descriptor, 0o700)
    finally:
        os.close(descriptor)


def service_manager():
    raise base.Unsupported("stintd cannot run in the background on macOS yet, so `stintd service`, `stintd init`, and "
                           "`stintd doctor` do not work there. Use `stintd run`, and `stintd config` for the settings")


def uptime_ns():
    """Goes on while the computer sleeps, and does not change when someone sets the clock."""
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)


@functools.cache
def _libc():
    # Takes several times as long as the rest of this module, and `stintd hook` can do without most of the time.
    import ctypes

    found = ctypes.CDLL(None, use_errno=True)
    size = ctypes.POINTER(ctypes.c_size_t)
    for name, *arguments in (
        ("proc_pidinfo", ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int),
        ("proc_pidfdinfo", ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int),
        ("proc_listallpids", ctypes.c_void_p, ctypes.c_int),
        ("sysctlbyname", ctypes.c_char_p, ctypes.c_void_p, size, ctypes.c_void_p, ctypes.c_size_t),
        ("sysctl", ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p, size, ctypes.c_void_p, ctypes.c_size_t),
    ):
        function = getattr(found, name)
        function.argtypes, function.restype = arguments, ctypes.c_int
    return found


def _call(function, *arguments):
    """What a function of the system answers. Those of libproc answer 0 for a failure, and also for nothing at all."""
    import ctypes

    ctypes.set_errno(0)
    answer = function(*arguments)
    number = ctypes.get_errno()
    if answer < 0 or (answer == 0 and number):
        raise OSError(number, f"{function.__name__}: {os.strerror(number)}")
    return answer


def _fetch(ask, size):
    """The bytes that ask(buffer, size) writes. More can come after the size was asked, so a full buffer is not trusted."""
    import ctypes

    for _ in range(4):
        buffer = ctypes.create_string_buffer(size)
        got = ask(buffer, size)
        if got < size:
            return buffer.raw[:got]
        size *= 2
    raise OSError(f"the answer does not fit in {size // 2} bytes")


def _number(pid):
    """The pid, if the system can have such a process. ctypes would cut off a longer number, and ask about another one."""
    if not 0 < pid < 1 << 31:
        raise ProcessLookupError(f"{pid} is not the number of a process")
    return pid


def _about(pid):
    """(parent, microseconds since 1970, name) of a process. It fails for one that has ended or belongs to another user."""
    import ctypes

    buffer = ctypes.create_string_buffer(BSD_INFO.size)
    got = _call(_libc().proc_pidinfo, _number(pid), PROC_PIDTBSDINFO, 0, buffer, BSD_INFO.size)
    if got != BSD_INFO.size:
        raise OSError(f"proc_pidinfo gave {got} bytes, not {BSD_INFO.size}")
    found = BSD_INFO.unpack(buffer)
    return found[4], found[-2] * 1_000_000 + found[-1], os.fsdecode(found[12].partition(b"\0")[0])


def _every_pid():
    """Also of those that have ended, and of other users."""
    import ctypes

    one = ctypes.sizeof(ctypes.c_int)
    # It answers with a number of processes, and not of bytes.
    room = _call(_libc().proc_listallpids, None, 0) + 32
    found = _fetch(lambda buffer, size: _call(_libc().proc_listallpids, buffer, size) * one, room * one)
    if not found:
        raise OSError("proc_listallpids found no process")
    return [pid for pid, in struct.iter_unpack("i", found)]


def _files(pid, kind=PROC_PIDFDVNODEINFO, form=FILE_INFO):
    """What the system says about each file and folder that a process has open. The path takes it longer."""
    import ctypes

    def ask(buffer, size):
        return _call(_libc().proc_pidinfo, _number(pid), PROC_PIDLISTFDS, 0, buffer, size)

    one = ctypes.create_string_buffer(form.size)
    for descriptor, opened in FD_INFO.iter_unpack(_fetch(ask, ask(None, 0) + 32 * FD_INFO.size)):
        # It can be closed by now.
        if opened == VNODE and _libc().proc_pidfdinfo(pid, descriptor, kind, one, form.size) == form.size:
            yield form.unpack(one)


def _used(pid):
    """{(device, inode)} of what a process has open, without what it only watches, as the watcher of stintd does."""
    return {(device, inode) for flags, device, inode in _files(pid) if not flags & O_EVTONLY}


def _identity(about):
    # The device has a sign in one of them and not in the other.
    return about.st_dev & 0xFFFFFFFF, about.st_ino


def _started_with(pid):
    """What KERN_PROCARGS2 says about a process."""
    import ctypes

    name = (ctypes.c_int * 3)(CTL_KERN, KERN_PROCARGS2, _number(pid))
    # It takes no more than this, and leaves out the beginning if there is less room than it needs.
    buffer = ctypes.create_string_buffer(os.sysconf("SC_ARG_MAX"))
    size = ctypes.c_size_t(len(buffer))
    _call(_libc().sysctl, name, 3, buffer, ctypes.byref(size), None, 0)
    if not 4 < size.value < len(buffer):
        raise OSError(f"KERN_PROCARGS2 gave {size.value} bytes")
    return ctypes.string_at(buffer, size.value)


def split_arguments(data):
    """(arguments, the bytes after them) from KERN_PROCARGS2: how many there are, the program, and the arguments.

    When a program writes a title over them that fills all their room, there are fewer strings than it says. Then the
    first variables count as arguments, and nothing shows it.
    """
    count = int.from_bytes(data[:4], sys.byteorder)
    parts = data[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0", count)
    return parts[:count], parts[count] if len(parts) > count else b""


def program(data):
    """The path by which a program was started, from KERN_PROCARGS2. It can be a link, and a title does not change it."""
    return data[4:].partition(b"\0")[0]


def variables(after):
    """The environment in the bytes after the arguments, or None if it is not known.

    An empty string ends it, and then come the strings of the system. Both are missing when the system hides them.
    A program can write a title over its arguments, as Node does for `process.title`. That leaves empty strings before
    the variables, which then look like those of a process without any. So what comes after them decides.
    """
    found = [part for part in re.split(rb"\0{2,}", after.strip(b"\0")) if part]
    if not found:
        return None
    if after.startswith(b"\0"):
        from_system = [part.partition(b"=")[0] in ADDED for part in found]
        if from_system[0]:
            return {}
        if not any(from_system):
            return None
    pairs = (item.partition(b"=") for item in found[0].split(b"\0") if b"=" in item)
    return {os.fsdecode(name): os.fsdecode(value) for name, _, value in pairs}


def _seconds(text):
    """The date that Claude Code wrote down, in seconds since 1970, or None if it is not one."""
    found = DATE.fullmatch(text)
    if not found:
        return None
    # Only for this, and `stintd hook` has no use for it.
    from datetime import datetime, timezone

    month, *numbers = found.groups()
    day, hour, minute, second, year = map(int, numbers)
    try:
        return int(datetime(year, MONTHS.index(month) + 1, day, hour, minute, second, tzinfo=timezone.utc).timestamp())
    except ValueError:
        # Such as a 31st of February.
        return None


class MacLocks(base.Locks):
    def __init__(self, system):
        self.system = system
        # {(device, inode): the processes that have it open}, once it is needed.
        self.used = None

    def holder(self, path):
        try:
            # Without the last flag, this would wait for the other end of a pipe.
            descriptor = os.open(path, os.O_RDONLY | O_EVTONLY | os.O_NONBLOCK)
        except (FileNotFoundError, NotADirectoryError):
            return None
        try:
            # It only asks, and so takes no lock.
            answer = fcntl.fcntl(descriptor, fcntl.F_GETLK, FLOCK.pack(0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET))
            file = _identity(os.fstat(descriptor))
        finally:
            os.close(descriptor)
        _, _, pid, kind, _ = FLOCK.unpack(answer)
        if kind == fcntl.F_UNLCK:
            self.system.holders.pop(file, None)
            return None
        # flock() gives -1. Only the older kind of lock has a process.
        return base.Held(pid if pid > 0 else self._only_user(file))

    def _only_user(self, file):
        """The one process that has a locked file open, or None if there are more, or none that can be seen."""
        known = self.system.holders.get(file)
        # Asking every process takes a hundred times as long.
        if not known or not all(self._still(pid, start, file) for pid, start in known):
            try:
                known = [(pid, self.system.start(pid)) for pid in self._users(file)]
            except OSError:
                known = []
            if len(self.system.holders) >= REMEMBERED:
                self.system.holders.clear()
            self.system.holders[file] = known
        return known[0][0] if len(known) == 1 else None

    def _still(self, pid, start, file):
        try:
            return start is not None and self.system.start(pid) == start and file in _used(pid)
        except OSError:
            return False

    def _users(self, file):
        if self.used is None:
            used = {}
            for pid in _every_pid():
                try:
                    for one in _used(pid):
                        used.setdefault(one, set()).add(pid)
                except OSError:
                    # It has ended, or belongs to another user.
                    pass
            # Only now, or a failure would look like files that nobody has open.
            self.used = used
        return self.used.get(file, set())

    def users(self, database):
        # Never by opening it. Closing it again would drop the locks that SQLite has on it in this process.
        return set(self._users(_identity(os.stat(f"{database}-shm"))))


class MacProcesses(base.Processes):
    def __init__(self):
        # {(device, inode) of a locked file: [(pid, start) of each process that had it open]}
        self.holders = {}

    def _started(self, pid):
        """In microseconds since 1970, or None. One that has ended fails, also before its parent has asked for it."""
        try:
            return _about(pid)[1]
        except OSError:
            return None

    def start(self, pid):
        found = self._started(pid)
        return None if found is None else str(found)

    def same_start(self, pid, recorded):
        started = self._started(pid)
        if started is None:
            return False
        seconds = _seconds(recorded)
        return None if seconds is None else started // 1_000_000 == seconds

    def started_ms(self, pid):
        return (self._started(pid) or 0) // 1000

    def parents(self):
        # Without those of other users, which the system does not tell.
        found = {}
        for pid in _every_pid():
            try:
                found[pid] = _about(pid)[0]
            except OSError:
                pass
        return found

    def command(self, pid):
        # Cut off after 15 bytes, as on Linux.
        try:
            return _about(pid)[2]
        except OSError:
            return ""

    def named(self, pid, names):
        # The system takes the name of the file behind a link. Installers give that one another name, such as the version,
        # and the link the name that people know. So the link counts too, and what the program calls itself.
        if super().named(pid, names):
            return True
        try:
            data = _started_with(pid)
        except OSError:
            return False
        return any(os.fsdecode(os.path.basename(path)).startswith(names)
                   for path in (program(data), *split_arguments(data)[0][:1]))

    def arguments(self, pid):
        try:
            found, _ = split_arguments(_started_with(pid))
        except OSError:
            return []
        # A program that wrote a title over them leaves empty ones behind.
        while found and not found[-1]:
            found.pop()
        return [os.fsdecode(part) for part in found]

    def environment(self, pid):
        try:
            return variables(split_arguments(_started_with(pid))[1])
        except OSError:
            return None

    def open_files(self, pid):
        try:
            paths = [path.partition(b"\0")[0] for *_, path in _files(pid, PROC_PIDFDVNODEPATHINFO, PATH_INFO)]
        except OSError:
            return []
        return [os.fsdecode(path) for path in paths if path]

    def boot_id(self):
        import ctypes

        buffer = ctypes.create_string_buffer(64)
        size = ctypes.c_size_t(len(buffer))
        _call(_libc().sysctlbyname, b"kern.bootsessionuuid", buffer, ctypes.byref(size), None, 0)
        if not buffer.value:
            raise OSError("kern.bootsessionuuid is empty")
        return buffer.value.decode("ascii", "replace")

    def locks(self):
        return MacLocks(self)


PROC = MacProcesses()


def _descriptors():
    """How many descriptors watchers can have, after allowing this process more of them if it has few."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < OPEN_FILES:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (min(OPEN_FILES, hard), hard))
            soft = min(OPEN_FILES, hard)
        except (OSError, ValueError):
            pass
    # The rest of stintd needs some too.
    return min(MOST, soft // 2)


def _status(name, about):
    """What must be another one when something in a folder has changed: (inode, size, time). A folder has no size."""
    if stat.S_ISDIR(about.st_mode):
        return about.st_ino, None, None
    # SQLite writes to this in memory, also for a reader. So reading a database would look like a change to it.
    return (about.st_ino, 0, 0) if name.endswith("-shm") else (about.st_ino, about.st_size, about.st_mtime_ns)


def _entries(folder):
    """{name: its status} of what is in a folder."""
    found = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            try:
                found[entry.name] = _status(entry.name, entry.stat(follow_symlinks=False))
            except FileNotFoundError:
                pass
    return found


class _Folder:
    def __init__(self, wanted, about, entries):
        # Which folders below it to watch, which folder it is, when something came or went, and what is in it.
        self.wanted, self.identity, self.time, self.entries = wanted, _identity(about), about.st_mtime_ns, entries


class MacWatcher(base.Watcher):
    """A kqueue that waits for folders, for the files that changed last, and for a timer.

    kqueue needs an open descriptor for each, and only says that something happened there. What it was comes from a look
    at sizes and times. The timer makes it look at everything, so the descriptors only make it faster, and a file
    without one is told a little later.
    """

    # The descriptors of every watcher in this process.
    every = set()

    def __init__(self, look_seconds=None):
        # Zero would make it look all the time.
        pause = max(1, int((LOOK_SECONDS if look_seconds is None else look_seconds) * 1000))
        self.most = _descriptors()
        # {path: _Folder}, and {path: descriptor} and the other way around.
        self.folders, self.descriptors, self.paths = {}, {}, {}
        self.queue = select.kqueue()
        try:
            self.queue.control([select.kevent(1, select.KQ_FILTER_TIMER, select.KQ_EV_ADD, 0, pause)], 0)
        except BaseException:
            self.queue.close()
            raise

    def close(self):
        for path in list(self.descriptors):
            self._release(path)
        self.queue.close()

    def fileno(self):
        return self.queue.fileno()

    def _room(self):
        """How many more this one can have. The service must leave some for the live view, which has few folders."""
        return max(0, min(self.most * 3 // 4 - len(self.descriptors), self.most - len(self.every)))

    def _hold(self, path, is_folder=False):
        """Be told about this at once, if there is room. Otherwise the next look finds what changes.

        Something else can be there by now. A file is not opened in place of a folder, nor what a link leads to in place
        of a file, because either can be a database. See LOGS.
        """
        if path in self.descriptors or not self._room():
            return
        try:
            descriptor = os.open(path, O_EVTONLY | os.O_NONBLOCK | (os.O_DIRECTORY if is_folder else os.O_NOFOLLOW))
        except OSError:
            return
        notes = (select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME
                 | select.KQ_NOTE_REVOKE)
        try:
            self.queue.control([select.kevent(descriptor, select.KQ_FILTER_VNODE, select.KQ_EV_ADD | select.KQ_EV_CLEAR, notes)], 0)
        except OSError:
            os.close(descriptor)
            return
        self.descriptors[path], self.paths[descriptor] = descriptor, path
        self.every.add(descriptor)

    def _release(self, path):
        descriptor = self.descriptors.pop(path, None)
        if descriptor is not None:
            del self.paths[descriptor]
            # First, because another watcher can get the same number.
            self.every.discard(descriptor)
            os.close(descriptor)

    def _drop(self, path):
        del self.folders[path]
        for held in [held for held in self.descriptors if held == path or held.parent == path and held not in self.folders]:
            self._release(held)

    def add(self, folder, wanted=None):
        folder = Path(folder)
        try:
            about = os.stat(folder)
        except OSError:
            # If it was watched, its descriptor still tells that it is gone.
            return False
        if not stat.S_ISDIR(about.st_mode):
            return False
        known = self.folders.get(folder)
        if known and known.identity == _identity(about):
            known.wanted = wanted
            return True
        if known:
            self._drop(folder)
        # That of a file that was here before.
        self._release(folder)
        # First, so that nothing is missed in between.
        self._hold(folder, is_folder=True)
        try:
            self.folders[folder] = _Folder(wanted, about, _entries(folder))
        except OSError:
            self._release(folder)
            return False
        for path in self._recent(folder):
            self._hold(path)
        return True

    def _recent(self, folder):
        """{path: when it changed} of the files in a folder that an agent may be writing to."""
        since = time.time_ns() - RECENT_NS
        return {folder / name: changed for name, (_, size, changed) in self.folders[folder].entries.items()
                if size is not None and changed >= since and name.endswith(LOGS)}

    def add_tree(self, top, wanted):
        results = []
        for folder, below, _ in os.walk(top):
            results.append(self.add(folder, wanted))
            below[:] = [name for name in below if wanted(Path(folder, name))]
        return bool(results) and all(results)

    def remove(self, unwanted, keep=()):
        unwanted, keep = list(unwanted), list(keep)
        for folder in list(self.folders):
            if any(folder.is_relative_to(top) for top in unwanted) and not any(folder.is_relative_to(top) for top in keep):
                self._drop(folder)

    def read(self):
        about, regular, many = set(), False, 256
        while True:
            events = self.queue.control(None, many, 0)
            for event in events:
                if event.filter == select.KQ_FILTER_TIMER:
                    regular = True
                elif event.ident in self.paths:
                    about.add(self.paths[event.ident])
            if len(events) < many:
                break
        changed, look_again = set(), False
        for path in list(self.folders) if regular else about:
            look_again |= self._look(path, changed) if path in self.folders else self._look_at_file(path, changed)
        if regular:
            self._choose()
        return changed, look_again

    def _look(self, path, changed):
        """Find what has changed in a folder. Whether a new folder is watched now, in which there can be files already."""
        folder = self.folders[path]
        try:
            about = os.stat(path)
            entries = _entries(path) if _identity(about) == folder.identity else None
        except (FileNotFoundError, NotADirectoryError):
            entries = None
        except OSError:
            # Such as when too many files are open. The next look can work.
            return False
        if entries is None:
            # It is gone, or another one is there, which the folder above notices.
            self._drop(path)
            if folder.wanted is None:
                changed.add(path)
            return False
        folder.time = about.st_mtime_ns
        for name in folder.entries.keys() - entries.keys():
            self._forget(path, name)
        # Every one of them, also after the first new folder.
        return any([self._compare(path, name, status, changed) for name, status in entries.items()])

    def _look_at_file(self, path, changed):
        """The same for one file, because a folder can have many."""
        if path.parent not in self.folders:
            return False
        try:
            status = _status(path.name, os.lstat(path))
        except OSError:
            self._forget(path.parent, path.name)
            return False
        return self._compare(path.parent, path.name, status, changed)

    def _forget(self, path, name):
        self.folders[path].entries.pop(name, None)
        # A folder is told to be gone by its own descriptor.
        if path / name not in self.folders:
            self._release(path / name)

    def _compare(self, path, name, status, changed):
        folder = self.folders[path]
        before = folder.entries.get(name)
        if before == status:
            return False
        if before and before[0] != status[0]:
            # Another file is there now, and the descriptor is that of the old one.
            self._forget(path, name)
        folder.entries[name] = status
        about = path / name
        if status[1] is not None:
            changed.add(about)
            if name.endswith(LOGS):
                self._hold(about)
        elif folder.wanted is None:
            changed.add(about)
        elif folder.wanted(about):
            self.add_tree(about, folder.wanted)
            return True
        return False

    def _choose(self):
        """Give the descriptors to what changed last, if there are not enough for everything."""
        times = {path: folder.time for path, folder in self.folders.items()}
        for folder in self.folders:
            times.update(self._recent(folder))
        chosen = sorted(times, key=times.get, reverse=True)[:len(self.descriptors) + self._room()]
        for path in self.descriptors.keys() - set(chosen):
            self._release(path)
        for path in chosen:
            self._hold(path, is_folder=path in self.folders)


class MacExits(base.Exits):
    """A kqueue that waits for the end of each process."""

    def __init__(self):
        self.queue = select.kqueue()
        self.followed = set()

    def fileno(self):
        return self.queue.fileno()

    def _ask(self, pid, flags):
        """Whether the system did it. It does not for a process that has ended."""
        try:
            self.queue.control([select.kevent(_number(pid), select.KQ_FILTER_PROC, flags, select.KQ_NOTE_EXIT)], 0)
        except OSError:
            return False
        return True

    def follow(self, pids):
        for pid in self.followed - pids:
            self._ask(pid, select.KQ_EV_DELETE)
        self.followed &= pids
        self.followed |= {pid for pid in pids - self.followed if self._ask(pid, select.KQ_EV_ADD)}
        return self.followed >= pids

    def read(self):
        ended, many = set(), 64
        while True:
            events = self.queue.control(None, many, 0)
            ended.update(event.ident for event in events)
            if len(events) < many:
                break
        ended &= self.followed
        self.followed -= ended
        return ended

    def close(self):
        self.queue.close()
