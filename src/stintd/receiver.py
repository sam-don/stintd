"""An OTLP/HTTP receiver that only programs on this computer can reach.

It listens on 127.0.0.1 and ::1 and nowhere else. A request is read, checked, turned into
rows and saved to a file before it is answered. The service then reads that file like any
other. Nothing here touches the database.
"""

import errno
import hmac
import json
import re
import select
import socket
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

from stintd import otlp_in
from stintd.events import DEFAULT_CONTENT
from stintd.otlp_rows import Batch
from stintd.otlp_source import Full, Spool, spool_dir
from stintd.settings import is_loopback, receiver_hash

ADDRESSES = ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1"))
PATHS = {f"/v1/{signal}": signal for signal in ("traces", "logs", "metrics")}
JSON, PROTOBUF = "application/json", "application/x-protobuf"
# For the body as sent, and again after it is decompressed.
MAX_BODY = 8 * 1024 * 1024
# Senders write one gzip member. The format allows more.
MAX_MEMBERS = 16
MAX_CONNECTIONS = 32
# For the bodies of all connections together. They are decompressed and decoded one at a time.
MAX_HELD = 4 * MAX_BODY
PIECE = 64 * 1024
# How a refusal without the token starts. `stintd doctor` looks for it.
NEEDS_TOKEN = "stintd needs its token"
# How long a sender may be silent.
TIMEOUT_SECONDS = 10
_SIZE = re.compile(rb"[0-9A-Fa-f]{1,8}")


class Refused(Exception):
    def __init__(self, status, message, retry_seconds=60):
        super().__init__(message)
        self.status, self.message, self.retry_seconds = status, message, retry_seconds


class _Room:
    """How much the bodies that are being received may take together.

    Only what arrived is counted, so a sender that stops early keeps nobody else out. When it is full,
    the sender is told to try again, because waiting for each other could last for ever.
    """

    def __init__(self):
        self.lock, self.held = threading.Lock(), 0

    def take(self, size):
        with self.lock:
            if self.held + size > MAX_HELD:
                raise Refused(503, "too many large requests at once", retry_seconds=1)
            self.held += size

    def give_back(self, size):
        with self.lock:
            self.held -= size


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = TIMEOUT_SECONDS
    # An answer is two small writes, and the second must not wait for the first.
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def version_string(self):
        return "stintd"

    def do_POST(self):
        is_json = False
        try:
            self._check_sender()
            signal = PATHS.get(self.path.partition("?")[0].rstrip("/"))
            if signal is None:
                raise Refused(404, f"send to one of {', '.join(PATHS)}")
            kind = self.headers.get("Content-Type", "").partition(";")[0].strip().lower()
            if kind not in (JSON, PROTOBUF):
                raise Refused(415, f"the content type must be {PROTOBUF} or {JSON}")
            is_json = kind == JSON
            self._check_token()
            encoding = self.headers.get("Content-Encoding", "identity").strip().lower()
            if encoding not in ("", "identity", "gzip"):
                raise Refused(415, "the content encoding must be gzip or none")
            self.held = 0
            try:
                answer = self.server.receiver.receive(signal, self._body(), is_json, packed=encoding == "gzip")
            finally:
                self.server.receiver.room.give_back(self.held)
        except Refused as refused:
            # What is left of the body is not read, so the connection cannot be used again.
            self.close_connection = True
            self._answer(refused.status, _status(is_json, refused.message), is_json, refused.retry_seconds)
        except (TimeoutError, ConnectionError):
            self.close_connection = True
        else:
            self._answer(200, answer, is_json)

    def _check_sender(self):
        """Refuse other computers, and web pages that a browser here has open."""
        if not is_loopback(self.client_address[0]):
            raise Refused(403, "only programs on this computer may send")
        if not _is_local_name(self.headers.get("Host", "")):
            raise Refused(403, "the Host header must name this computer")
        if self.headers.get("Origin") is not None:
            raise Refused(403, "web pages may not send")

    def _check_token(self):
        """Refuse a sender without the token, if there is one. The body is not read."""
        wanted = self.server.receiver.token
        if wanted is None:
            return
        # With two of them, it is not clear which one counts.
        headers = self.headers.get_all("Authorization", [])
        scheme, _, given = (headers[0] if len(headers) == 1 else "").partition(" ")
        given = given.strip(" \t")
        right = hmac.compare_digest(receiver_hash(given), wanted)
        if scheme.lower() != "bearer" or not given or not right:
            raise Refused(401, f"{NEEDS_TOKEN}, in one header Authorization: Bearer TOKEN")

    def _body(self):
        """The body as sent. What it takes from the room is in `held`."""
        body = bytearray()
        if self.headers.get("Transfer-Encoding", "").strip().lower() == "chunked":
            self._chunks(body)
            return body
        if self.headers.get("Transfer-Encoding") is not None:
            raise Refused(501, "the transfer encoding must be chunked or none")
        length = self.headers.get("Content-Length", "")
        if not (length.isascii() and length.isdigit()):
            raise Refused(411, "the length is missing")
        if len(length) > 12 or int(length) > MAX_BODY:
            raise Refused(413, f"at most {MAX_BODY} bytes")
        self._read(body, int(length))
        return body

    def _read(self, body, size):
        while size:
            data = self.rfile.read1(min(size, PIECE))
            if not data:
                raise Refused(400, "the request ended early")
            self.server.receiver.room.take(len(data))
            self.held += len(data)
            body += data
            size -= len(data)

    def _chunks(self, body):
        while True:
            size = self.rfile.readline(1024).partition(b";")[0].strip()
            if not _SIZE.fullmatch(size):
                raise Refused(400, "a chunk is damaged")
            size = int(size, 16)
            if len(body) + size > MAX_BODY:
                raise Refused(413, f"at most {MAX_BODY} bytes")
            if not size:
                break
            self._read(body, size)
            if self.rfile.read(2) != b"\r\n":
                raise Refused(400, "a chunk is damaged")
        for _ in range(32):
            # Trailers, which say nothing that is needed.
            if self.rfile.readline(8192) in (b"\r\n", b"\n", b""):
                return
        raise Refused(400, "too many trailers")

    def _answer(self, status, body, is_json, retry_seconds=60):
        try:
            self.send_response(status)
            self.send_header("Content-Type", JSON if is_json else PROTOBUF)
            self.send_header("Content-Length", str(len(body)))
            if status == 503:
                self.send_header("Retry-After", str(retry_seconds))
            if status == 401:
                self.send_header("WWW-Authenticate", "Bearer")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            self.close_connection = True


def _is_local_name(host):
    name = host.strip().lower()
    name = name[1:].partition("]")[0] if name.startswith("[") else name.rpartition(":")[0] or name
    return is_loopback(name)


def _gunzip(data):
    """Decompress no more than is allowed, whatever the data claims."""
    out = bytearray()
    try:
        for _ in range(MAX_MEMBERS):
            unpacker = zlib.decompressobj(wbits=31)
            out += unpacker.decompress(data, MAX_BODY + 1 - len(out))
            if len(out) > MAX_BODY:
                raise Refused(413, f"at most {MAX_BODY} bytes after decompression")
            if not unpacker.eof:
                raise Refused(400, "the gzip data ended early")
            # One body may hold several gzip members after each other.
            data = unpacker.unused_data
            if not data:
                return bytes(out)
    except zlib.error:
        raise Refused(400, "the gzip data is damaged") from None
    raise Refused(400, "the gzip data has too many parts")


def _status(is_json, message):
    """A google.rpc.Status, which is how OTLP describes an error. Its message is field 2."""
    if is_json:
        return json.dumps({"message": message}).encode()
    text = message.encode()[:127]
    return b"\x12" + bytes([len(text)]) + text


class _Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    # Only used once a connection is waiting.
    timeout = 0
    # Do not wait for a slow sender when the service stops.
    block_on_close = False
    allow_reuse_address = True
    # Several agents may connect at the same moment. With the usual 5, some of them get an error.
    request_queue_size = MAX_CONNECTIONS

    def __init__(self, family, address, port, receiver):
        self.address_family, self.receiver = family, receiver
        self.free = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__((address, port), _Handler)

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        # HTTPServer.server_bind() would look up this computer's name.
        super(HTTPServer, self).server_bind()
        self.server_name, self.server_port = self.server_address[:2]

    def verify_request(self, request, client_address):
        return is_loopback(client_address[0])

    def process_request(self, request, client_address):
        if not self.free.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.free.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.free.release()

    def handle_error(self, request, client_address):
        pass


def _serve(servers, wake):
    """Give each connection a thread, until the other end of `wake` is closed. Sleeps in between."""
    with wake:
        while True:
            ready, _, _ = select.select([wake, *servers], [], [])
            if wake in ready:
                return
            for server in ready:
                server.handle_request()


class Receiver:
    """Starts, stops, and changes the receiver to match the settings."""

    def __init__(self, log, root=None, clock=time.time_ns):
        self.log, self.clock = log, clock
        self.spool, self.room = Spool(root or spool_dir()), _Room()
        self.servers, self.port, self.thread = [], None, None
        # (inputs, content mode), replaced as a whole because other threads read it.
        self.rules = {}, DEFAULT_CONTENT
        # The hash of the token that senders need, or None.
        self.token = None
        # One request is decompressed and decoded at a time, so that many large ones cannot fill the memory together.
        self.lock = threading.Lock()

    def configure(self, config, inputs=None):
        """Match the settings. Return a problem, or None. Calling it again tries again.

        `inputs` is what the store says is in use, which also knows the agents that packages read.
        """
        self.token = config.otlp_receiver_token
        with self.lock:
            changed = config.content != self.rules[1]
            self.rules = dict(config.active_inputs if inputs is None else inputs), config.content
        if not config.otlp_receiver or self.port != config.otlp_receiver_port:
            self.stop()
        try:
            if changed or not self.servers:
                self.spool.scrub(config.content)
            if self.servers or not config.otlp_receiver:
                return None
            self.spool.prepare()
        except OSError as error:
            return f"cannot use {self.spool.root}: {error.strerror or error}"
        try:
            self._start(config.otlp_receiver_port)
        except OSError as error:
            self.stop()
            return f"cannot receive on port {config.otlp_receiver_port}: {error.strerror or error}"
        self.log(f"otlp receiver: http://127.0.0.1:{self.port}")
        return None

    def _start(self, port):
        for family, address in ADDRESSES:
            try:
                server = _Server(family, address, port, self)
            except OSError as error:
                # Some computers have no IPv6. IPv4 must work, and no other program may answer for "localhost".
                if family == socket.AF_INET or error.errno == errno.EADDRINUSE:
                    raise
                continue
            self.servers.append(server)
            port = server.server_port
        self.port = port
        wake, self.waker = socket.socketpair()
        self.thread = threading.Thread(target=_serve, args=(list(self.servers), wake), name="otlp receiver", daemon=True)
        self.thread.start()

    def stop(self):
        if self.thread:
            self.waker.close()
            self.thread.join()
            self.thread = None
        for server in self.servers:
            server.server_close()
        self.servers, self.port = [], None

    def receive(self, signal, body, is_json, packed=False):
        """Save one request. Return the answer, or raise Refused."""
        with self.lock:
            body = _gunzip(body) if packed else bytes(body)
            batch = Batch(*self.rules, self.clock())
            try:
                batch.add(signal, otlp_in.decode(signal, body, is_json))
            except ValueError as error:
                raise Refused(400, str(error)) from None
            try:
                self.spool.add(batch)
            except Full:
                raise Refused(503, "there is no room for more until older data is removed") from None
            except OSError as error:
                raise Refused(503, f"cannot save: {error.strerror}") from None
        return otlp_in.reply(is_json, batch.rejected, batch.message, signal)
