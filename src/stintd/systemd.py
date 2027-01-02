"""Install stintd as a systemd user service."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from stintd.settings import Settings
from stintd.sources import variables

NAME = "stintd.service"
UNIT = """\
[Unit]
Description=Watch coding agents and send their usage to your own backends
Documentation=https://github.com/sam-don/stintd

[Service]
ExecStart={command}
{environment}Restart=on-failure
RestartSec=10
NoNewPrivileges=yes
UMask=0077

[Install]
WantedBy=default.target
"""
# Settings a login shell may have that systemd does not.
PASSED_ON = ("CLAUDE_CONFIG_DIR", "GROK_HOME", "CODEX_HOME", "COPILOT_HOME", "GEMINI_CLI_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
             "XDG_STATE_HOME", "T3CODE_HOME")


def passed_on(environ=os.environ, more=()):
    """The variables of PASSED_ON, and `more` that sources use, that change something."""
    found = {name: environ[name] for name in (*PASSED_ON, *more) if environ.get(name)}
    # T3 Code sets this for all it starts, even when it is the usual folder.
    usual = Path(environ.get("HOME") or Path.home()) / ".t3"
    if "T3CODE_HOME" in found and Path(found["T3CODE_HOME"].strip() or usual) == usual:
        del found["T3CODE_HOME"]
    return found


def quote(text):
    """Quote one word for a unit file."""
    if any(not c.isprintable() for c in text):
        raise ValueError(f"cannot use this in a service: {text!r}")
    for plain, escaped in (("\\", "\\\\"), ('"', '\\"'), ("%", "%%")):
        text = text.replace(plain, escaped)
    return f'"{text}"'


def unquote(text):
    """Undo quote() for one Environment= value."""
    text = text.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1]
    found, index = [], 0
    while index < len(text):
        if text[index] == "\\" and index + 1 < len(text):
            found.append(text[index + 1])
            index += 2
        elif text[index:index + 2] == "%%":
            found.append("%")
            index += 2
        else:
            found.append(text[index])
            index += 1
    return "".join(found)


def unit_text(program, environ=os.environ, more=()):
    environment = "".join(
        f"Environment={quote(f'{name}={value}')}\n" for name, value in passed_on(environ, more).items()
    )
    # In a command, unlike elsewhere, $ also has a meaning.
    return UNIT.format(command=quote(str(program)).replace("$", "$$") + " run", environment=environment)


def unit_path(environ=os.environ):
    return Path(environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / NAME


def _systemctl(*arguments):
    try:
        done = subprocess.run(["systemctl", "--user", *arguments], capture_output=True, text=True)
    except FileNotFoundError:
        raise RuntimeError("systemd is not available, so use `stintd run` instead") from None
    if done.returncode:
        raise RuntimeError(done.stderr.strip() or f"systemctl {arguments[0]} failed")


def _is_ephemeral(path):
    """Whether a path lives in a temporary runner cache such as `uvx` or `pipx run`."""
    resolved = path.resolve()
    if any(resolved.is_relative_to(Path(folder).resolve()) for folder in ("/tmp", "/var/tmp", tempfile.gettempdir())):
        return True
    parts = resolved.parts
    # What uv calls them, wherever its cache is.
    if "archive-v0" in parts or "environments-v2" in parts:
        return True
    return "pipx" in parts and ".cache" in parts


def resolve_program(argv0=None, which=shutil.which):
    program = Path(sys.argv[0] if argv0 is None else argv0).absolute()
    if program.name != "stintd":
        found = which("stintd")
        if found is None:
            raise RuntimeError("install stintd first, for example with `uv tool install`")
        program = Path(found).absolute()
    if _is_ephemeral(program):
        raise RuntimeError(
            "stintd is running from a temporary cache; install it first (for example `uv tool install`), "
            "then run `stintd service install`"
        )
    return program


def _source_variables():
    """The variables that the sources in the saved settings use."""
    try:
        return tuple(variables(Settings().load()))
    except (OSError, ValueError):
        # The service says what is wrong with them.
        return ()


def install():
    program = resolve_program()
    path = unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(unit_text(program, more=_source_variables()), encoding="utf-8")
    _systemctl("daemon-reload")
    _systemctl("enable", NAME)
    # Also picks up a new version when it is already running.
    _systemctl("restart", NAME)
    return "stintd is running. See its log with `journalctl --user -u stintd`."


def remove():
    path = unit_path()
    if not path.exists():
        return "The service is not installed."
    _systemctl("disable", "--now", NAME)
    path.unlink()
    _systemctl("daemon-reload")
    return "stintd is stopped and removed. Its settings and saved state are kept."
