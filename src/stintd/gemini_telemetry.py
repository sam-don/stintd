"""Gemini CLI's own settings, where `stintd init` can have its telemetry written to a file for stintd.

These settings are the only ones of an agent that stintd changes, and only after the user said so. See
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

from stintd import gemini_outfile
from stintd.settings import SIGNALS, loads
from stintd.source import home_dir
from stintd.sources import resolved_directories

FILE, BACKUP = "settings.json", "settings.json.before-stintd"
BLOCK, SOURCE = "telemetry", "gemini-cli"
# This would hold the telemetry back.
REMOVED = "useCliAuth"
LOOPBACK = re.compile(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})/?")
# Variables win over the settings. With a file, those about an address say nothing.
VARIABLE = re.compile(r"GEMINI_TELEMETRY_(?!OTLP_)\w+")


def outfile(folder, environ=os.environ):
    """The name of the file, as Gemini CLI gets it.

    Without the folder of the file Gemini CLI stops at once, and says nothing. Its container has the same settings and
    another home folder, and so can another computer. So the name says where the home folder is only if it has to.
    """
    usual = home_dir(environ) / ".gemini"
    return f"$HOME/.gemini/{gemini_outfile.NAME}" if os.path.realpath(folder) == os.path.realpath(usual) else str(
        Path(folder) / gemini_outfile.NAME)


def variables(environ=os.environ):
    return sorted(name for name in environ if VARIABLE.fullmatch(name))


def undo_command(settings):
    """What takes the change back without asking anything. It must name the mode that stintd is in, or it is refused."""
    mode = "otlp" if any(settings.url(signal) for signal in SIGNALS) else "local"
    return f"stintd init --non-interactive --mode {mode} --gemini-telemetry off"


def counted(settings):
    """The folders of Gemini CLI whose files count now. Only there does stintd read its telemetry, and keep the file small."""
    config = settings.load()
    if not config.sources[SOURCE].enabled:
        return []
    if settings.receiver()[0] and settings.inputs().get(SOURCE, "files") != "files":
        return []
    return list(dict.fromkeys(path for _, path in resolved_directories(SOURCE, config)))


def stop(folders):
    """Turn the telemetry off where nothing will read it any more. Return what to say about it."""
    said = []
    for folder in folders:
        try:
            found = GeminiSettings(folder)
            if not found.is_on:
                continue
            found.turn_off()
            found.save()
        except (OSError, ValueError) as error:
            # It must not keep the user from what they asked for.
            if gemini_outfile.is_named(folder):
                said.append(f"Gemini CLI still writes its telemetry for stintd, and nothing reads it now: {error}")
            continue
        said.append(f"Turned off the telemetry of Gemini CLI in {found.path}, because stintd no longer reads it. "
                    "`stintd init` can turn it on again.")
        if found.telemetry.exists():
            said.append(f"{found.telemetry} is still there, because Gemini CLI has it open or stintd had not read all of it. "
                        "You can delete it.")
    return said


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

    def __init__(self, folder):
        self.path, self.backup = Path(folder) / FILE, Path(folder) / BACKUP
        self.telemetry, self.outfile = Path(folder) / gemini_outfile.NAME, outfile(folder)
        # The file may be a link into a folder with settings of many programs. It stays one.
        self.target = Path(os.path.realpath(self.path))
        self.before, self.saved = _read(self.target), _read(self.backup)
        self.mode, self.saved_mode = (stat.S_IMODE(path.stat().st_mode) if data is not None else 0o600
                                      for path, data in ((self.target, self.before), (self.backup, self.saved)))
        self.data = parse(self.before, self.path)
        # The file as it will be, and the backup.
        self.after, self.kept = self.before, self.saved
        # Whether `save` began to write.
        self.written = False
        self.is_on = self.will_be_on = self._ours(self.block)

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
    def _ours(block):
        """Whether this telemetry goes to the file for stintd, wherever that is."""
        return (block.get("enabled") is True and block.get("target") != "gcp"
                and Path(str(block.get("outfile"))).name == gemini_outfile.NAME)

    def sends_to(self, port):
        """Whether the telemetry goes to this port of this computer now."""
        found = LOOPBACK.fullmatch(str(self.block.get("otlpEndpoint")))
        return (self.block.get("enabled") is True and "outfile" not in self.block and self.block.get("target") != "gcp"
                and found is not None and int(found[1]) == port)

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

    def turn_on(self):
        block = {key: value for key, value in self.block.items() if key != REMOVED}
        block |= {"enabled": True, "target": "local", "outfile": self.outfile, "logPrompts": self.logs_prompts}
        self.will_be_on = True
        if block == self.block:
            return
        self._set({**self.data, BLOCK: block})
        if self.saved is None or not self.is_on:
            self.kept = self.before or b""

    def turn_off(self):
        """Take back what `turn_on` did, and nothing that was changed since."""
        try:
            old = parse(self.saved, self.backup)
        except ValueError:
            old = {}
        # Someone may have set up the same by hand, before stintd did.
        earlier = {} if self._ours(old.get(BLOCK, {})) else old.get(BLOCK, {})
        block = dict(self.block)
        ours = {"enabled": True, "target": "local", "logPrompts": False, REMOVED: None}
        if Path(str(block.get("outfile"))).name == gemini_outfile.NAME:
            ours["outfile"] = block["outfile"]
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
            self.after = self.saved or None
        else:
            self._set(data)
        self.kept, self.will_be_on = None, False

    def _set(self, data):
        self.after = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    def save(self):
        """Write the change, with the backup before it."""
        if _read(self.target) != self.before or _read(self.backup) != self.saved:
            raise ValueError(f"{self.path} was changed by something else during the setup, so run it again")
        self.written = True
        if self.will_be_on:
            # Before Gemini CLI looks for it.
            gemini_outfile.make(self.telemetry)
        if self.kept is not None and self.kept != self.saved:
            _replace(self.backup, self.kept, self.mode)
        if self.after != self.before:
            _replace(self.target, self.after, self.mode)
        if self.kept is None:
            self.backup.unlink(missing_ok=True)
        if not self.will_be_on:
            # What stintd has not read yet stays.
            gemini_outfile.trim(self.telemetry, None, remove=True)

    def revert(self):
        """Put back what was there before `save`, which may have stopped in the middle."""
        if not self.written:
            # What is there now is not from here.
            return
        _replace(self.target, self.before, self.mode)
        _replace(self.backup, self.saved, self.saved_mode)
        if self.is_on:
            gemini_outfile.make(self.telemetry)
        else:
            gemini_outfile.trim(self.telemetry, None, remove=True)
