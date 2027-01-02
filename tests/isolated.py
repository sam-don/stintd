"""Importing this moves every folder that stintd looks in to an empty, temporary one.

Without it, a test that forgets to name a folder reads the real sessions and the real
database of whoever runs it. Every test module that uses stintd imports it.
"""

import atexit
import os
import sys
import tempfile
from pathlib import Path

_FOLDER = tempfile.TemporaryDirectory(prefix="stintd-tests-")
atexit.register(_FOLDER.cleanup)
ROOT = Path(_FOLDER.name).resolve()
FOLDERS = {
    "HOME": ROOT / "home", "XDG_CONFIG_HOME": ROOT / "config", "XDG_DATA_HOME": ROOT / "data",
    "XDG_STATE_HOME": ROOT / "state", "XDG_RUNTIME_DIR": ROOT / "run",
    "APPDATA": ROOT / "appdata",
}
# These replace a folder in HOME, so without them HOME decides.
UNSET = ("CLAUDE_CONFIG_DIR", "GROK_HOME", "CODEX_HOME", "COPILOT_HOME", "GEMINI_CLI_HOME", "T3CODE_HOME")

for _name, _path in FOLDERS.items():
    _path.mkdir(mode=0o700)
    os.environ[_name] = str(_path)
for _name in UNSET:
    os.environ.pop(_name, None)

if sys.platform == "darwin":
    # stintd has no service manager there yet, so `stintd doctor` and `stintd init` stop at once. With a made-up one, the
    # rest of them is tested. test_macos.py tests what they say without it.
    import managing

    managing.platforms.service_manager = managing.MadeUp
