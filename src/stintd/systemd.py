"""Install stintd as a systemd user service."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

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
PASSED_ON = ("CLAUDE_CONFIG_DIR", "GROK_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")


def quote(text):
    """Quote one word for a unit file."""
    if any(not c.isprintable() for c in text):
        raise ValueError(f"cannot use this in a service: {text!r}")
    for plain, escaped in (("\\", "\\\\"), ('"', '\\"'), ("%", "%%")):
        text = text.replace(plain, escaped)
    return f'"{text}"'


def unit_text(program, environ=os.environ):
    environment = "".join(
        f"Environment={quote(f'{name}={environ[name]}')}\n" for name in PASSED_ON if environ.get(name)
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


def install():
    program = Path(sys.argv[0]).absolute()
    if program.name != "stintd":
        found = shutil.which("stintd")
        if found is None:
            raise RuntimeError("install stintd first, for example with `uv tool install`")
        program = Path(found).absolute()
    path = unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(unit_text(program), encoding="utf-8")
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
