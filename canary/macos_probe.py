"""Ask a Mac whether what the macOS design takes for granted is true, and what it costs.

    python3 canary/macos_probe.py

It is for https://github.com/Sam-Don/stintd/issues/20, and does not use stintd. Each line says PASS, FAIL, or NOT SHOWN,
which means that this computer cannot show it. It ends with 1 if a line says FAIL. It makes its own files and processes,
and prints no names, paths, or variables of others. The numbers come from Apple's headers: sys/proc_info.h, sys/sysctl.h,
sys/fcntl.h, and kern/cs_blobs.h.
"""

import contextlib
import ctypes
import errno
import fcntl
import functools
import os
import platform
import resource
import select
import shutil
import stat
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

PASS, FAIL, NOT_SHOWN = "PASS", "FAIL", "NOT SHOWN"
PROC_PIDLISTFDS, PROC_PIDTBSDINFO, PROC_PIDFDVNODEPATHINFO, VNODE = 1, 3, 2, 1
CTL_KERN, KERN_PROCARGS2 = 1, 49
# struct proc_bsdinfo. The parent is field 4, and the start is the last two, in seconds and microseconds.
BSD_INFO = struct.Struct("12I16s32s5Ii2Q")
FD_INFO = struct.Struct("iI")
# struct vnode_fdinfowithpath, with only the device, mode, inode, and path by name.
FILE_INFO = struct.Struct("24x I H 2x Q 136x 1024s")
# struct flock: start, length, pid, type, whence.
FLOCK = struct.Struct("qqihh")
# Python does not know it on every system.
F_OFD_SETLK = 90
CS_OPS_STATUS, CS_RESTRICT, CS_RUNTIME = 0, 0x800, 0x10000
CSR_ALLOW_UNRESTRICTED_DTRACE = 1 << 5
# The folders and files that the design measured on Linux.
FOLDERS, ENTRIES = 384, 5166
MARK = {"STINTD_PROBE": "made-up"}


class Report:
    def __init__(self):
        # [probe, [result of each line]]
        self.probes = []
        # [(what, median ms, highest ms, how often)]
        self.costs = []

    def run(self, title, probe, *arguments):
        print(f"\n{title}", flush=True)
        self.probes.append((title, []))
        try:
            probe(self, *arguments)
        except Exception:
            self.say(FAIL, "the probe stopped", traceback.format_exc())

    def say(self, result, what, detail=""):
        self.probes[-1][1].append(result)
        print(f"  {result:<9}  {what}{f': {detail}' if detail else ''}", flush=True)

    def check(self, what, passed, detail=""):
        self.say(PASS if passed else FAIL, what, detail)

    def note(self, text):
        print(f"  {'':<9}  {text}", flush=True)

    def cost(self, what, function, times):
        took = []
        for _ in range(times):
            began = time.perf_counter()
            answer = function()
            took.append((time.perf_counter() - began) * 1000)
        self.costs.append((what, statistics.median(took), max(took), times))
        return answer

    def summary(self):
        """Prints the tables, and gives the exit code."""
        print(f"\n{'Result':<9}  {'Lines':>5}  Probe")
        for title, results in self.probes:
            worst = next((result for result in (FAIL, NOT_SHOWN) if result in results), PASS if results else FAIL)
            print(f"{worst:<9}  {results.count(PASS):>2}/{len(results):<2}  {title}")
        print(f"\n{'Median ms':>10}  {'Highest':>10}  {'Times':>5}  Cost")
        for what, median, highest, times in self.costs:
            print(f"{median:>10.4f}  {highest:>10.4f}  {times:>5}  {what}")
        return int(any(FAIL in results or not results for _, results in self.probes))


@functools.cache
def libc():
    found = ctypes.CDLL(None, use_errno=True)
    found.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    found.proc_pidfdinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    found.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
    found.sysctlbyname.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
    found.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                             ctypes.c_void_p, ctypes.c_size_t]
    found.csops.argtypes = [ctypes.c_int, ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t]
    return found


def failed(what):
    number = ctypes.get_errno()
    return OSError(number, f"{what}: {os.strerror(number)}")


def process_info(pid):
    """(parent, seconds, microseconds) of a process."""
    buffer = ctypes.create_string_buffer(BSD_INFO.size)
    if libc().proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, buffer, BSD_INFO.size) != BSD_INFO.size:
        raise failed("proc_pidinfo")
    found = BSD_INFO.unpack(buffer)
    return found[4], found[-2], found[-1]


def every_pid():
    room = libc().proc_listallpids(None, 0) + 100
    buffer = (ctypes.c_int * room)()
    count = libc().proc_listallpids(buffer, ctypes.sizeof(buffer))
    if count <= 0:
        raise failed("proc_listallpids")
    return buffer[:count]


def every_process():
    """{pid: process_info(pid)}, without those that the system refuses."""
    found = {}
    for pid in every_pid():
        with contextlib.suppress(OSError):
            found[pid] = process_info(pid)
    return found


def open_files(pid):
    """{descriptor: (device, inode, mode, path)} of the files and folders that a process has open."""
    size = libc().proc_pidinfo(pid, PROC_PIDLISTFDS, 0, None, 0)
    if size <= 0:
        raise failed("proc_pidinfo")
    buffer = ctypes.create_string_buffer(size + 32 * FD_INFO.size)
    size = libc().proc_pidinfo(pid, PROC_PIDLISTFDS, 0, buffer, len(buffer))
    if size <= 0:
        raise failed("proc_pidinfo")
    found, one = {}, ctypes.create_string_buffer(FILE_INFO.size)
    for descriptor, kind in FD_INFO.iter_unpack(buffer.raw[:size]):
        # It can be closed by now.
        if kind == VNODE and libc().proc_pidfdinfo(pid, descriptor, PROC_PIDFDVNODEPATHINFO, one, len(one)) == len(one):
            device, mode, inode, path = FILE_INFO.unpack(one)
            found[descriptor] = device, inode, mode, os.fsdecode(path.partition(b"\0")[0])
    return found


def users_of(path):
    """The processes that have this file open, as far as the system says."""
    wanted = os.stat(path)
    # The device has a sign in one of them and not in the other.
    wanted = wanted.st_dev & 0xFFFFFFFF, wanted.st_ino
    found = set()
    for pid in every_pid():
        with contextlib.suppress(OSError):
            if any(opened[:2] == wanted for opened in open_files(pid).values()):
                found.add(pid)
    return found


def split_arguments(data):
    """(arguments, the bytes after them) from KERN_PROCARGS2: a count, the program, padding, arguments, and variables."""
    count = int.from_bytes(data[:4], sys.byteorder)
    parts = data[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0", count)
    return parts[:count], parts[count] if len(parts) > count else b""


def process_arguments(pid):
    name = (ctypes.c_int * 3)(CTL_KERN, KERN_PROCARGS2, pid)
    buffer = ctypes.create_string_buffer(os.sysconf("SC_ARG_MAX"))
    size = ctypes.c_size_t(len(buffer))
    if libc().sysctl(name, 3, buffer, ctypes.byref(size), None, 0):
        raise failed("KERN_PROCARGS2")
    return split_arguments(ctypes.string_at(buffer, size.value))


def boot_session():
    buffer = ctypes.create_string_buffer(64)
    size = ctypes.c_size_t(len(buffer))
    if libc().sysctlbyname(b"kern.bootsessionuuid", buffer, ctypes.byref(size), None, 0):
        raise failed("kern.bootsessionuuid")
    return buffer.value.decode()


def signing(pid):
    """The flags of its code signature."""
    flags = ctypes.c_uint32()
    if libc().csops(pid, CS_OPS_STATUS, ctypes.byref(flags), ctypes.sizeof(flags)):
        raise failed("csops")
    return flags.value


@contextlib.contextmanager
def child(*command, **options):
    """A program that runs until its input closes."""
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, **options) as started:
        try:
            yield started
        finally:
            started.stdin.close()
            try:
                started.wait(10)
            except subprocess.TimeoutExpired:
                started.kill()


def output(*command):
    # Without a check, because lsof ends with 1 when it has only a warning.
    return subprocess.run(command, capture_output=True, text=True, timeout=60, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}).stdout


# 1. Files


def wait_select(descriptor, seconds):
    return bool(select.select([descriptor], [], [], seconds)[0])


def wait_poll(descriptor, seconds):
    poll = select.poll()
    poll.register(descriptor, select.POLLIN)
    found = poll.poll(seconds * 1000)
    if any(flags != select.POLLIN for _, flags in found):
        raise OSError(f"poll() answered {found}")
    return bool(found)


def append(path):
    with open(path, "ab") as file:
        file.write(b"{}\n")


def watch_files(report, name, wait):
    def watched(descriptor):
        return select.kevent(descriptor, select.KQ_FILTER_VNODE, select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                             select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND)

    def told(seconds=5):
        """What the kqueue has, as soon as it is said to be ready."""
        if not wait(queue.fileno(), seconds):
            return []
        return [(event.filter, event.ident) for event in queue.control(None, 16, 0)]

    with tempfile.TemporaryDirectory() as folder, closing(select.kqueue()) as queue:
        log = Path(folder, "log.jsonl")
        log.touch()
        folder_fd, log_fd = os.open(folder, os.O_EVTONLY), os.open(log, os.O_EVTONLY)
        try:
            queue.control([watched(folder_fd)], 0)
            report.check("waits while nothing happens", not wait(queue.fileno(), 0.2))
            append(log)
            report.check("a watched folder does not say that a file in it grew", told(0.5) == [])
            Path(folder, "new").touch()
            began = time.perf_counter()
            found = told()
            took = (time.perf_counter() - began) * 1000
            report.check("wakes for a new file in a folder opened with O_EVTONLY", found == [(select.KQ_FILTER_VNODE, folder_fd)], found)
            report.costs.append((f"{name}: from a new file until it wakes", took, took, 1))
            report.check("waits again after the events were read", not wait(queue.fileno(), 0.2))
            queue.control([watched(log_fd)], 0)
            append(log)
            found = told()
            report.check("wakes for a watched file that grew", found == [(select.KQ_FILTER_VNODE, log_fd)], found)
            queue.control([select.kevent(1, select.KQ_FILTER_TIMER, select.KQ_EV_ADD, 0, 200)], 0)
            Path(folder, "newer").touch()
            found, end = [], time.monotonic() + 5
            while time.monotonic() < end and (found.count((select.KQ_FILTER_TIMER, 1)) < 2 or len(set(found)) < 2):
                found += told(1)
            report.check("wakes for a timer, again and again, and for the folder, in one kqueue",
                         found.count((select.KQ_FILTER_TIMER, 1)) >= 2 and (select.KQ_FILTER_VNODE, folder_fd) in found, found)
        finally:
            os.close(folder_fd)
            os.close(log_fd)


# 2. Locks


def take(kind, descriptor):
    if kind == "flock":
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    elif kind == "POSIX":
        fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        fcntl.fcntl(descriptor, F_OFD_SETLK, FLOCK.pack(0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET))


def hold(kind, path):
    """What the other process does."""
    with open(path, "r+b") as file:
        try:
            take(kind, file.fileno())
        except OSError as error:
            print(errno.errorcode.get(error.errno, error.errno), flush=True)
        else:
            print("held", flush=True)
        sys.stdin.read()


@contextlib.contextmanager
def holder(kind, path):
    """Another process that tries to take a lock, and what came of it."""
    with child(sys.executable, __file__, "hold", kind, path) as other:
        yield other.pid, other.stdout.readline().strip()


def locked_by(descriptor):
    """The process of the lock that F_GETLK finds, or None if there is no lock."""
    answer = fcntl.fcntl(descriptor, fcntl.F_GETLK, FLOCK.pack(0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET))
    _, _, pid, kind, _ = FLOCK.unpack(answer)
    return None if kind == fcntl.F_UNLCK else pid


def find_lock(report, kind):
    def look():
        descriptor = os.open(path, os.O_RDONLY)
        try:
            return locked_by(descriptor)
        finally:
            os.close(descriptor)

    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "a.lock")
        Path(path).touch()
        report.check("says nothing about a file that is not locked", look() is None)
        reading = os.open(path, os.O_RDONLY)
        try:
            with holder(kind, path) as (pid, said):
                if said != "held" and kind == "OFD":
                    report.say(NOT_SHOWN, "this system did not give an OFD lock", said)
                    return
                report.check("another process took the lock", said == "held", said)
                found, expected = locked_by(reading), pid if kind == "POSIX" else -1
                report.check(f"finds it, and says {'who has it' if kind == 'POSIX' else '-1, not who has it'}", found == expected,
                             "the real pid" if found == pid else found)
                with holder(kind, path) as (_, said):
                    report.check("the lock is still held after the look", said in ("EAGAIN", "EACCES"), said)
                report.cost(f"{kind}: open, F_GETLK, close", look, 200)
                # Closing the other descriptor of this process changed nothing either.
                with holder(kind, path) as (_, said):
                    report.check("and after closing the file that was looked at", said in ("EAGAIN", "EACCES"), said)
                if kind == "flock":
                    users = report.cost("who has a file open, among all processes of this user", lambda: users_of(path), 10)
                    report.check("the one other process that has the file open is the holder", users - {os.getpid()} == {pid},
                                 f"{len(users - {os.getpid()})} found")
            report.check("is gone when that process has ended", locked_by(reading) is None)
            with holder(kind, path) as (_, said):
                report.check("the look itself took no lock", said == "held", said)
        finally:
            os.close(reading)


# 3. The boot


def boot(report):
    first, second = report.cost("kern.bootsessionuuid", boot_session, 200), boot_session()
    report.check("is a UUID", str(uuid.UUID(first)) == first.lower(), f"{len(first)} characters")
    report.check("is the same twice", first == second)
    report.check("is the same in another process", output("sysctl", "-n", "kern.bootsessionuuid").strip() == first)


# 4. The end of processes

# Starts a process that runs until the input closes, says its pid, and ends before it.
BETWEEN = ("import subprocess, sys; print(subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'],"
           " stdout=subprocess.DEVNULL).pid)")


def exits(report):
    def follow(pid):
        queue.control([select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)], 0)

    with closing(select.kqueue()) as queue:
        with child(sys.executable, "-c", BETWEEN) as between:
            pid = int(between.stdout.readline())
            between.wait(10)
            report.check("the process is not a child of this one", process_info(pid)[0] not in (os.getpid(), between.pid),
                         f"its parent is {process_info(pid)[0]}")
            follow(pid)
            report.check("nothing is said while it runs", not wait_select(queue.fileno(), 0.3))
        # Its input is closed now, so it ends by itself.
        began = time.perf_counter()
        ready = wait_select(queue.fileno(), 10)
        took = (time.perf_counter() - began) * 1000
        found = [(event.ident == pid, event.filter == select.KQ_FILTER_PROC, bool(event.fflags & select.KQ_NOTE_EXIT))
                 for event in queue.control(None, 16, 0)]
        report.check("NOTE_EXIT comes when it ends", ready and found == [(True, True, True)], f"{took:.1f} ms after its input closed")
        end = time.monotonic() + 5
        while pid in every_process() and time.monotonic() < end:
            time.sleep(0.01)
        try:
            follow(pid)
        except OSError as error:
            report.check("following a process that is gone fails", error.errno == errno.ESRCH, errno.errorcode.get(error.errno))
        else:
            report.check("following a process that is gone fails", False, "no error")


# 5. The environment


def protection_off():
    """Whether the system protection that hides variables is off, or None if it does not say."""
    try:
        return libc().csr_check(CSR_ALLOW_UNRESTRICTED_DTRACE) == 0
    except AttributeError:
        return None


def environments(report):
    variables = {**os.environ, **MARK}
    mark = "=".join(*MARK.items()).encode()
    with child(sys.executable, "-c", "import sys; print(flush=True); sys.stdin.read()", env=variables) as normal:
        normal.stdout.readline()
        arguments, after = report.cost("KERN_PROCARGS2 of one process", lambda: process_arguments(normal.pid), 200)
        report.check("the arguments of a normal process can be read", arguments[1:2] == [b"-c"], f"{len(arguments)} arguments")
        report.check("the environment of a normal process can be read", mark in after.split(b"\0"), f"flags {signing(normal.pid):#x}")
    with child(sys.executable, "-c", "import sys; print(flush=True); sys.stdin.read()", env={}) as empty:
        empty.stdout.readline()
        after = process_arguments(empty.pid)[1]
        report.note(f"a normal process without any variables has {len(after)} bytes after its arguments, which the system adds")
    off = protection_off()
    report.note(f"{output('csrutil', 'status').strip() or 'csrutil says nothing'} Variables are protected: "
                f"{ {True: 'no', False: 'yes', None: 'not known'}[off]}")
    hidden, leaking = [], []
    for name, command in {"/bin/cat": ["/bin/cat"], "/bin/bash": ["/bin/bash", "-c", "read x"], "/usr/bin/tee": ["/usr/bin/tee"],
                          "node": [shutil.which("node"), "-e", "process.stdin.resume()"]}.items():
        if not command[0]:
            continue
        with child(*command, env=variables) as system:
            flags = signing(system.pid)
            arguments, after = process_arguments(system.pid)
            seen = mark in after.split(b"\0")
            report.note(f"{name}: no error, {len(arguments)} arguments, {len(after)} bytes after them, its variable is "
                        f"{'visible' if seen else 'not there'}, flags {flags:#x}, restricted: {'yes' if flags & CS_RESTRICT else 'no'}, "
                        f"hardened runtime: {'yes' if flags & CS_RUNTIME else 'no'}")
            if not after and arguments == [os.fsencode(part) for part in command]:
                hidden.append(name)
            elif flags & CS_RESTRICT:
                leaking.append(name)
    what = "a protected process has no environment, and no error"
    if hidden:
        report.say(PASS, what, ", ".join(hidden))
    elif leaking and off is False:
        report.say(FAIL, what, f"visible in {', '.join(leaking)}")
    else:
        report.say(NOT_SHOWN, what, "the protection is off here" if off else "no program here is protected")


# 6. Limits


def limits(report):
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    report.note(f"this process: soft {soft}, hard {'unlimited' if hard == resource.RLIM_INFINITY else hard}")
    report.note(f"launchd: {' '.join(output('launchctl', 'limit', 'maxfiles').split()) or 'does not say'} (soft, hard)")
    opened = []
    try:
        # The limit here can be higher than the one of a service.
        resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))
        resource.setrlimit(resource.RLIMIT_NOFILE, (1024, hard))
        raised = resource.getrlimit(resource.RLIMIT_NOFILE)
        report.check("the soft limit can be raised from 256 to 1024", raised == (1024, hard), f"it is {raised[0]}")
        for _ in range(900):
            opened.append(os.open(os.devnull, os.O_RDONLY))
        report.check("900 more files can be open then", True)
        report.check("select() takes the highest of them", wait_select(opened[-1], 1), f"descriptor {opened[-1]}")
    finally:
        for descriptor in opened:
            os.close(descriptor)
        with contextlib.suppress(OSError, ValueError):
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


# 7. Costs, and the same answers as ps and lsof


def sizes(top):
    """{path: (size, time)} of everything below a folder."""
    found, folders = {}, [top]
    while folders:
        with os.scandir(folders.pop()) as entries:
            for entry in entries:
                status = entry.stat(follow_symlinks=False)
                found[entry.path] = status.st_size, status.st_mtime_ns
                if stat.S_ISDIR(status.st_mode):
                    folders.append(entry.path)
    return found


def processes(report):
    report.cost("proc_pidinfo(PROC_PIDTBSDINFO) of one process", lambda: process_info(os.getpid()), 1000)
    total = len(every_pid())
    before = report.cost(f"proc_listallpids, and the parents of all {total} processes", every_process, 50)
    listed = {}
    for line in report.cost("ps, for all processes", lambda: output("ps", "-axo", "pid=,ppid=,lstart="), 5).splitlines():
        pid, parent, *started = line.split()
        started = datetime.strptime(" ".join(started), "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
        listed[int(pid)] = int(parent), int(started.timestamp())
    after = every_process()
    # Only those that ran all the time and kept their parent.
    same = {pid: found[:2] for pid, found in before.items() if after.get(pid) == found and pid in listed}
    wrong = [pid for pid, found in same.items() if listed[pid] != found]
    report.check("parents and starts are those of ps", os.getpid() in same and len(same) > 1 and not wrong,
                 f"{len(same)} compared, {len(wrong)} different")
    try:
        process_info(1)
    except OSError as error:
        report.check("a process of another user is refused", error.errno == errno.EPERM,
                     f"{errno.errorcode.get(error.errno)}. {total - len(before)} of {total} were refused")
    else:
        report.say(NOT_SHOWN, "a process of another user is refused", "process 1 was not refused")


OPENS = "import sys; files = [open(path, 'a') for path in sys.argv[1:]]; print(flush=True); sys.stdin.read()"


def files(report):
    with tempfile.TemporaryDirectory() as folder:
        # lsof and the system name the real folder.
        folder = os.path.realpath(folder)
        paths = [os.path.join(folder, f"made up {number}.jsonl") for number in range(20)]
        with child(sys.executable, "-c", OPENS, *paths) as other:
            other.stdout.readline()
            found = report.cost("open files of one process that has 20", lambda: open_files(other.pid), 200)
            text = report.cost("lsof, for that process", lambda: output("lsof", "-nP", "-a", "-p", str(other.pid), "-d", "0-9999", "-F", "ftn"), 5)
            listed, descriptor, kind = {}, None, None
            for line in text.splitlines():
                if line[:1] == "f":
                    descriptor = int(line[1:])
                elif line[:1] == "t":
                    kind = line[1:]
                elif line[:1] == "n" and kind in ("REG", "DIR"):
                    listed[descriptor] = line[1:]
            mine = {number: path for number, (_, _, mode, path) in found.items() if stat.S_ISREG(mode) or stat.S_ISDIR(mode)}
            report.check("open files are those of lsof", mine == listed and set(paths) <= set(mine.values()),
                         f"{len(mine)} here, {len(listed)} in lsof")
            status = {path: os.stat(path) for path in paths}
            report.check("their device and inode are those of os.stat",
                         all((device, inode) == (status[path].st_dev & 0xFFFFFFFF, status[path].st_ino)
                             for device, inode, _, path in found.values() if path in status))


def scan(report):
    with tempfile.TemporaryDirectory() as folder:
        for number in range(FOLDERS):
            os.mkdir(os.path.join(folder, str(number)))
        for number in range(ENTRIES - FOLDERS):
            append(os.path.join(folder, str(number % FOLDERS), f"{number}.jsonl"))
        found = report.cost(f"size and time of {ENTRIES} files and folders", lambda: sizes(folder), 20)
        report.check("one look finds every file and folder", len(found) == ENTRIES, len(found))


def clock(report):
    first = report.cost("CLOCK_MONOTONIC_RAW", lambda: time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW), 1000)
    time.sleep(0.05)
    passed = (time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW) - first) / 1e6
    report.check("CLOCK_MONOTONIC_RAW is there and goes on", 50 <= passed < 5000, f"{passed:.1f} ms in a pause of 50")


PROBES = [
    ("1. select() on a kqueue", watch_files, "select()", wait_select),
    ("1. poll() on a kqueue", watch_files, "poll()", wait_poll),
    ("2. F_GETLK on a file with an flock", find_lock, "flock"),
    ("2. F_GETLK on a file with a POSIX lock", find_lock, "POSIX"),
    ("2. F_GETLK on a file with an OFD lock", find_lock, "OFD"),
    ("3. kern.bootsessionuuid", boot),
    ("4. NOTE_EXIT of a process that is not a child", exits),
    ("5. The environment of a protected process", environments),
    ("6. The limit of open files", limits),
    ("7. Processes, compared with ps", processes),
    ("7. Open files, compared with lsof", files),
    ("7. One look at a folder tree", scan),
    ("7. The clock", clock),
]


def main():
    if sys.platform != "darwin":
        sys.exit("This asks macOS, and this is another system.")
    print(f"macOS {platform.mac_ver()[0]} on {platform.machine()}, Python {platform.python_version()}")
    report = Report()
    for title, probe, *arguments in PROBES:
        report.run(title, probe, *arguments)
    return report.summary()


if __name__ == "__main__":
    if sys.argv[1:2] == ["hold"]:
        hold(*sys.argv[2:])
    else:
        sys.exit(main())
