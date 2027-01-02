"""Install stintd as a systemd user service."""

import os
import shutil
import subprocess
from pathlib import Path

from stintd.installing import passed_on, resolve_program, source_variables
from stintd.platforms import ServiceManager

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


class Systemd(ServiceManager):
    name = "systemd"

    def install(self):
        program = resolve_program()
        path = unit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(unit_text(program, more=source_variables()), encoding="utf-8")
        _systemctl("daemon-reload")
        _systemctl("enable", NAME)
        # Also picks up a new version when it is already running.
        _systemctl("restart", NAME)
        return f"stintd is running. See its log with `{self.log_hint()}`."

    def remove(self):
        path = unit_path()
        if not path.exists():
            return "The service is not installed."
        _systemctl("disable", "--now", NAME)
        path.unlink()
        _systemctl("daemon-reload")
        return "stintd is stopped and removed. Its settings and saved state are kept."

    def available(self):
        return shutil.which("systemctl") is not None

    def installed(self):
        return unit_path().exists()

    def forget_failed_install(self):
        path = unit_path()
        # Once it is enabled, it starts at the next login.
        if not os.path.lexists(path.parent / "default.target.wants" / path.name):
            path.unlink(missing_ok=True)

    def environment(self):
        path = unit_path()
        if not path.exists():
            return {}
        found = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("Environment="):
                value = unquote(line.removeprefix("Environment="))
                if "=" in value:
                    name, _, text = value.partition("=")
                    found[name] = text
        return found

    def log_hint(self):
        return "journalctl --user -u stintd"
