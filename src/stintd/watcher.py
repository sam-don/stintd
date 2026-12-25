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
        self.fd = self.libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "cannot watch files")
        self.folders = {}

    def close(self):
        os.close(self.fd)

    def fileno(self):
        return self.fd

    def add(self, folder):
        """Watch one folder. Return False if that is not possible."""
        mask = MODIFY | MOVED_TO | CREATE | DELETE_SELF | ONLY_DIRECTORIES
        number = self.libc.inotify_add_watch(self.fd, os.fsencode(folder), mask)
        if number < 0:
            return False
        self.folders[number] = Path(folder)
        return True

    def add_tree(self, top):
        """Watch a folder and everything under it. Return False if any part failed."""
        results = [self.add(folder) for folder, _, _ in os.walk(top)]
        return bool(results) and all(results)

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
                    path = self.folders[number] / name
                    if mask & IS_DIR:
                        # Files may have appeared inside before it was watched.
                        self.add_tree(path)
                        look_again = True
                    else:
                        changed.add(path)
