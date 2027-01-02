"""Gemini CLI's own settings, where `stintd init` can turn its telemetry to stintd on and off.

This is the only file of an agent that stintd changes, and only after the user said so. See
docs/decisions/0020-gemini-cli-from-its-files.md. The names are from docs/cli/telemetry.md in
https://github.com/google-gemini/gemini-cli, and `resolveTelemetrySettings` in its version 0.74.1.
"""

import json
import os
import re
import stat
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from stintd.settings import SIGNALS, loads
from stintd.sources import folder_problem, resolved_directories

FILE, BACKUP = "settings.json", "settings.json.before-stintd"
BLOCK = "telemetry"
# These would send the telemetry somewhere else, or hold it back.
REMOVED = ("outfile", "useCollector", "useCliAuth")
HEADERS = "otlpHeaders"
LOOPBACK = re.compile(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})/?")
BEARER = re.compile(r"Bearer (\S+)", re.IGNORECASE)
# Variables win over the settings.
VARIABLE = re.compile(r"GEMINI_TELEMETRY_\w+|OTEL_EXPORTER_OTLP_(ENDPOINT|HEADERS)")
COST = ("While stintd is not running, or its receiver is off, Gemini CLI waits a few seconds longer to exit and may print "
        "export errors.")


def endpoint(port):
    return f"http://127.0.0.1:{port}"


def variables(environ=os.environ):
    return sorted(name for name in environ if VARIABLE.fullmatch(name))


def undo_command(settings):
    """What takes the change back without asking anything. It must name the mode that stintd is in, or it is refused."""
    mode = "otlp" if any(settings.url(signal) for signal in SIGNALS) else "local"
    return f"stintd init --non-interactive --mode {mode} --gemini-telemetry off"


def warning(settings):
    """What to say when stintd stops receiving, as lines. There are none if Gemini CLI does not send to it."""
    try:
        port, folders = settings.receiver()[1], resolved_directories("gemini-cli", settings.load())
        paths = [found.path for folder in dict.fromkeys(path for _, path in folders) if folder_problem(folder) is None
                 and (found := GeminiSettings(folder, port)).sends_to(port)]
        command = undo_command(settings)
    except (OSError, ValueError):
        # Nothing is known then, and this must not stop what the user asked for.
        return []
    if not paths:
        return []
    return [f"Gemini CLI still sends its telemetry to stintd, as set in {' and '.join(map(str, paths))}.", COST,
            f"To undo that, run: {command}"]


def _read(path):
    """The bytes of a file, or None without one."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def parse(data, path):
    if data is None or not data.strip():
        return {}
    try:
        found = loads(data.decode("utf-8"), path)
    except ValueError:
        # Gemini CLI allows comments, and they would be lost.
        raise ValueError(f"{path} has comments or is not valid JSON, so stintd does not change it") from None
    if not isinstance(found, dict) or not isinstance(found.get(BLOCK, {}), dict):
        raise ValueError(f"{path} does not have the form that Gemini CLI documents, so stintd does not change it")
    return found


def _replace(path, data, mode):
    """Write a whole file at once, or remove it if `data` is None."""
    if data is None:
        path.unlink(missing_ok=True)
        return
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "wb") as file:
            os.fchmod(file.fileno(), mode)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    except BaseException:
        os.unlink(name)
        raise


class GeminiSettings:
    """The settings in one folder of Gemini CLI. Changes stay in memory until `save`."""

    def __init__(self, folder, port):
        self.path, self.backup = Path(folder) / FILE, Path(folder) / BACKUP
        # The file may be a link into a folder with settings of many programs. It stays one.
        self.target = Path(os.path.realpath(self.path))
        self.before, self.saved = _read(self.target), _read(self.backup)
        self.mode, self.saved_mode = (stat.S_IMODE(path.stat().st_mode) if data is not None else 0o600
                                      for path, data in ((self.target, self.before), (self.backup, self.saved)))
        self.data = parse(self.before, self.path)
        # The file as it will be, and the backup.
        self.after, self.after_mode, self.kept = self.before, self.mode, self.saved
        # Whether `save` began to write.
        self.written = False
        # With a backup the port may be one that stintd had before.
        self.is_on = self._sends(self.block, None if self.saved is not None else port)

    @property
    def block(self):
        return self.data.get(BLOCK, {})

    @property
    def changed(self):
        return (self.after, self.kept) != (self.before, self.saved)

    @property
    def logs_prompts(self):
        """Who set this up before may have decided about prompts too."""
        return self.is_on and self.block.get("logPrompts") or False

    @staticmethod
    def _sends(block, port):
        """Whether this telemetry goes to a port of this computer. None is any port."""
        found = LOOPBACK.fullmatch(str(block.get("otlpEndpoint")))
        return (block.get("enabled") is True and "outfile" not in block and block.get("target") != "gcp"
                and found is not None and port in (None, int(found[1])))

    def sends_to(self, port):
        """Whether the telemetry goes to this port, with the change if there is one."""
        return self._sends(parse(self.after, self.path).get(BLOCK, {}), port)

    def elsewhere(self):
        """Where else the telemetry goes now, or None."""
        block = self.block
        if block.get("enabled") is not True or self.is_on:
            return None
        if block.get("target") == "gcp":
            return "Google Cloud"
        if "outfile" in block:
            return f"the file {block['outfile']}"
        try:
            parts = urlsplit(str(block.get("otlpEndpoint") or "http://localhost:4317"))
        except ValueError:
            return "another address"
        # Without what could be a key.
        return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"

    def token(self):
        """The token that Gemini CLI sends to stintd now, or None."""
        headers = self.block.get(HEADERS)
        for name, value in headers.items() if self.is_on and isinstance(headers, dict) else ():
            found = BEARER.fullmatch(str(value))
            if name.lower() == "authorization" and found:
                return found[1]
        return None

    def turn_on(self, port, token=None):
        block = {key: value for key, value in self.block.items() if key not in (*REMOVED, HEADERS)}
        block |= {"enabled": True, "target": "local", "otlpEndpoint": endpoint(port), "otlpProtocol": "http",
                  "logPrompts": self.logs_prompts}
        if token:
            block[HEADERS] = {"Authorization": f"Bearer {token}"}
        if block == self.block:
            return
        self._set({**self.data, BLOCK: block})
        if token:
            # Other users could read the token otherwise.
            self.after_mode = self.mode & 0o700
        if self.saved is None or not self.is_on:
            self.kept = self.before or b""

    def turn_off(self, port):
        """Take back what `turn_on` did, and nothing that was changed since."""
        try:
            old = parse(self.saved, self.backup)
        except ValueError:
            old = {}
        # Someone may have set up the same by hand, before stintd did.
        earlier = {} if self._sends(old.get(BLOCK, {}), port) else old.get(BLOCK, {})
        block = dict(self.block)
        ours = {"enabled": True, "target": "local", "otlpEndpoint": block.get("otlpEndpoint"), "otlpProtocol": "http",
                "logPrompts": False, HEADERS: block.get(HEADERS), **dict.fromkeys(REMOVED)}
        for key, value in ours.items():
            if block.get(key) == value:
                block.pop(key, None)
                if key in earlier:
                    block[key] = earlier[key]
        data = {key: value for key, value in self.data.items() if key != BLOCK or block or BLOCK in old}
        if BLOCK in data:
            data[BLOCK] = block
        if self.saved is not None and data == old:
            # Byte for byte, and no file if there was none.
            self.after, self.after_mode = self.saved or None, self.saved_mode
        else:
            self._set(data)
        self.kept = None

    def _set(self, data):
        self.after = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    def save(self):
        """Write the change, with the backup before it."""
        if _read(self.target) != self.before or _read(self.backup) != self.saved:
            raise ValueError(f"{self.path} was changed by something else during the setup, so run it again")
        self.written = True
        if self.kept is not None and self.kept != self.saved:
            _replace(self.backup, self.kept, self.mode)
        if self.after != self.before:
            _replace(self.target, self.after, self.after_mode)
        if self.kept is None:
            self.backup.unlink(missing_ok=True)

    def revert(self):
        """Put back what was there before `save`, which may have stopped in the middle."""
        if not self.written:
            # What is there now is not from here.
            return
        _replace(self.target, self.before, self.mode)
        _replace(self.backup, self.saved, self.saved_mode)
