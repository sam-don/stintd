"""What an installed service runs, and with which variables. Every service manager needs this."""

import os
import shutil
import sys
import tempfile
from pathlib import Path

from stintd.settings import Settings
from stintd.sources import variables

# Settings a login shell may have that a service manager does not.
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


def source_variables():
    """The variables that the sources in the saved settings use."""
    try:
        return tuple(variables(Settings().load()))
    except (OSError, ValueError):
        # The service says what is wrong with them.
        return ()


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
