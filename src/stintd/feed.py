"""Tell other programs, such as a bar, what every agent is doing right now.

They connect to a unix socket that only this user can open. Each message is one line of
JSON holding everything there is to show, so a client needs no history and can skip
messages. See docs/design.md.

Nothing is read while no one is connected. After that, a look at the agents happens when
their files change or one of their processes ends, and now and then in case something
was missed.
"""

import json
import os
import select
import socket
import threading
import time
from pathlib import Path

from stintd import live
from stintd.watcher import Watcher

PROTOCOL = 1
NAME = "stintd.sock"
# Agents write many times a second while they reply.
LOOK_AFTER_SECONDS = 0.1
LOOK_APART_SECONDS = 0.5
LOOK_ANYWAY_SECONDS = 10
MAX_CLIENTS = 32


def socket_path(environ=os.environ):
    folder = environ.get("XDG_RUNTIME_DIR")
    return Path(folder) / NAME if folder else None


def listen(path):
    """Open the socket. A leftover from a stintd that was killed is replaced."""
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        try:
            server.bind(str(path))
        except OSError:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as other:
                other.settimeout(1)
                try:
                    other.connect(str(path))
                except ConnectionRefusedError:
                    pass
                else:
                    raise OSError(f"{path} belongs to another stintd") from None
            path.unlink()
            server.bind(str(path))
        # The folder is private already, so nobody else could connect before this.
        path.chmod(0o600)
        server.listen()
        server.setblocking(False)
    except BaseException:
        server.close()
        raise
    return server


class _Client:
    """A slow client gets the newest message next, not every one it missed."""

    def __init__(self, connection):
        self.connection = connection
        self.sending, self.next = b"", None

    def fileno(self):
        return self.connection.fileno()

    def send(self, line=None):
        """Send what fits. Return False if the client is gone."""
        if line is not None:
            self.next = line
        try:
            while self.sending or self.next is not None:
                if not self.sending:
                    self.sending, self.next = self.next, None
                self.sending = self.sending[self.connection.send(self.sending):]
        except BlockingIOError:
            pass
        except OSError:
            return False
        return True

    def listening(self):
        """Clients have nothing to say, so this only notices when one leaves."""
        try:
            return bool(self.connection.recv(4096))
        except BlockingIOError:
            return True
        except OSError:
            return False


class Feed(threading.Thread):
    """Has its own thread, so reading a large transcript does not delay it."""

    def __init__(self, path, usage, log, read=live.read_all, folders=live.folders):
        super().__init__(name="feed", daemon=True)
        self.path, self.usage, self.log = path, usage, log
        self.read, self.folders = read, folders
        # Why sources from other packages are not used.
        self.broken = ()
        self.server = listen(path)
        self.inode = os.stat(path).st_ino
        self.wake, self.waker = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        self.stopping = False
        self.clients, self.processes = [], {}
        self.watcher = None
        self.shown, self.line, self.number = None, None, 0
        self.looked = self.look_at = 0
        self.replace_watches = False

    def use(self, sources):
        """Read these sources from now on. Clients stay connected."""
        sources = tuple(sources)
        self.read = lambda: live.read_all(sources=sources)
        self.folders = lambda: live.folders(sources)
        self.replace_watches = True
        self.nudge()

    def nudge(self):
        """New usage was saved. Can be called from any thread."""
        try:
            os.write(self.waker, b"!")
        except OSError:
            # Full, so it will wake up anyway.
            pass

    def stop(self):
        self.stopping = True
        self.nudge()
        self.join(5)

    def run(self):
        try:
            while not self.stopping:
                self.step()
        except Exception as error:
            # The bar can go without. Collecting must go on.
            self.log(f"live view: stopped: {type(error).__name__}: {error}")
        finally:
            self.close()

    def close(self):
        for client in self.clients:
            client.connection.close()
        self.clients = []
        self.rest()
        self.server.close()
        try:
            if os.stat(self.path).st_ino == self.inode:
                self.path.unlink()
        except OSError:
            pass

    def rest(self):
        """Stop watching, because no one is connected."""
        if self.watcher:
            self.watcher.close()
        for descriptor in self.processes.values():
            os.close(descriptor)
        self.watcher, self.processes, self.shown = None, {}, None

    def step(self):
        waiting = select.poll()
        waiting.register(self.server, select.POLLIN)
        waiting.register(self.wake, select.POLLIN)
        if self.watcher:
            waiting.register(self.watcher, select.POLLIN)
        for descriptor in self.processes.values():
            waiting.register(descriptor, select.POLLIN)
        for client in self.clients:
            waiting.register(client, select.POLLIN | (select.POLLOUT if client.sending else 0))
        pause = max(0, self.look_at - time.monotonic()) * 1000 if self.clients else None
        ready = {descriptor for descriptor, _ in waiting.poll(pause)}

        if self.wake in ready:
            os.read(self.wake, 4096)
            self.soon()
        if self.watcher and self.watcher.fileno() in ready:
            self.watcher.read()
            self.soon()
        for pid, descriptor in list(self.processes.items()):
            if descriptor in ready:
                os.close(self.processes.pop(pid))
                self.soon()
        self.keep([c for c in self.clients if c.fileno() not in ready or (c.listening() and c.send())])
        if self.server.fileno() in ready:
            self.welcome()
        if self.clients and self.look_at <= time.monotonic():
            self.look()

    def soon(self):
        now = time.monotonic()
        self.look_at = min(self.look_at, max(now + LOOK_AFTER_SECONDS, self.looked + LOOK_APART_SECONDS))

    def keep(self, clients):
        for client in self.clients:
            if client not in clients:
                client.connection.close()
        if self.clients and not clients:
            self.rest()
        self.clients = clients

    def welcome(self):
        try:
            connection, _ = self.server.accept()
        except OSError:
            return
        connection.setblocking(False)
        if len(self.clients) >= MAX_CLIENTS:
            connection.close()
            return
        client = _Client(connection)
        if self.shown is None:
            self.look_at = 0
        elif not client.send(self.line):
            connection.close()
            return
        self.clients.append(client)

    def look(self):
        if self.replace_watches and self.watcher:
            self.watcher.close()
            self.watcher = None
            self.replace_watches = False
        if self.watcher is None:
            self.watcher = Watcher()
        # Before reading, so that no change is missed. Adding one again does nothing.
        for folder in self.folders():
            self.watcher.add(folder)
        sessions, problems = self.read()
        problems = [*self.broken, *problems]
        self.looked = time.monotonic()
        self.look_at = self.looked + LOOK_ANYWAY_SECONDS
        self.follow({s.pid for s in sessions if s.pid})
        shown = {"sessions": [s.to_dict() for s in sessions], "today": self.usage(), "problems": problems}
        if shown != self.shown:
            self.shown, self.number = shown, self.number + 1
            message = {"protocol": PROTOCOL, "number": self.number, **shown}
            self.line = json.dumps(message, separators=(",", ":")).encode("ascii") + b"\n"
            self.keep([c for c in self.clients if c.send(self.line)])

    def follow(self, pids):
        """Have Linux say when one of these processes ends."""
        for pid in self.processes.keys() - pids:
            os.close(self.processes.pop(pid))
        for pid in pids - self.processes.keys():
            try:
                self.processes[pid] = os.pidfd_open(pid)
            except OSError:
                # It ended just now.
                self.soon()
