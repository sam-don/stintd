"""Learn about changed files from Linux instead of looking for them."""

import ctypes
import os
import struct
from pathlib import Path

MODIFY, MOVED_TO, CREATE, DELETE_SELF = 0x2, 0x80, 0x100, 0x400
QUEUE_OVERFLOW, IGNORED, IS_DIR = 0x4000, 0x8000, 0x40000000
ONLY_DIRECTORIES = 0x01000000
EVENT = struct.Struct("iIII")


class Watcher:
    """Watches folders. Python has no inotify module, so this calls the C library."""

    def __init__(self):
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
        """Watch one folder. Return False if that is not possible."""
        mask = MODIFY | MOVED_TO | CREATE | DELETE_SELF | ONLY_DIRECTORIES
        number = self.libc.inotify_add_watch(self.fd, os.fsencode(folder), mask)
        if number < 0:
            return False
        self.folders[number] = Path(folder), wanted
        return True

    def add_tree(self, top, wanted):
        """Watch a folder and those under it that wanted(path) accepts.

        Return False if any part failed.
        """
        results = []
        for folder, below, _ in os.walk(top):
            results.append(self.add(folder, wanted))
            below[:] = [name for name in below if wanted(Path(folder, name))]
        return bool(results) and all(results)

    def remove(self, unwanted, keep=()):
        """Stop watching these folders and those below them, unless a kept root still needs them."""
        unwanted = [Path(folder) for folder in unwanted]
        keep = [Path(folder) for folder in keep]
        for number, (folder, _) in list(self.folders.items()):
            if any(folder == top or folder.is_relative_to(top) for top in keep):
                continue
            if any(folder == top or folder.is_relative_to(top) for top in unwanted):
                self.libc.inotify_rm_watch(self.fd, number)
                self.folders.pop(number, None)

    def read(self):
        """Return (changed files, whether to look at everything again)."""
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
                elif mask & IGNORED:
                    self.folders.pop(number, None)
                elif number in self.folders and name:
                    folder, wanted = self.folders[number]
                    path = folder / name
                    if mask & IS_DIR:
                        # Files may have appeared inside before it was watched.
                        if wanted and wanted(path):
                            self.add_tree(path, wanted)
                            look_again = True
                    else:
                        changed.add(path)
