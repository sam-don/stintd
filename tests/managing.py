"""Service managers for tests, so that none of them installs a real service.

MadeUp takes the place of the service manager of this system. tool() leaves that one as it is, and only replaces
the program that it starts.
"""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from stintd import installing, platforms


class MadeUp(platforms.ServiceManager):
    """A service that is installed or not. `error` is what goes wrong in the middle of an install."""

    name = "made-up manager"

    def __init__(self):
        self.there, self.error, self.installs, self.exists, self.given = False, None, 0, True, {}

    def install(self):
        self.installs += 1
        self.there = True
        if self.error:
            raise self.error
        return "stintd is running."

    def remove(self):
        self.there = False
        return "stintd is stopped and removed."

    def available(self):
        return self.exists

    def installed(self):
        return self.there

    def forget_failed_install(self):
        assert self.error, "only after an install that failed"
        self.there = False

    def environment(self):
        return self.given if self.there else {}

    def log_hint(self):
        return "made-up-log stintd"


def made_up(test):
    """Use a MadeUp one until the test ends."""
    manager = MadeUp()
    patch = mock.patch.object(platforms, "service_manager", lambda: manager)
    patch.start()
    test.addCleanup(patch.stop)
    return manager


# Like the real one, it remembers what is enabled with a link.
SYSTEMCTL = """\
#!/bin/sh
PATH=/usr/bin:/bin
here=$(dirname "$0")
echo "$*" >> "$here/calls"
if [ -e "$here/broken" ] && { [ ! -s "$here/broken" ] || grep -qx "$2" "$here/broken"; }; then echo "made-up failure" >&2; exit 1; fi
wants="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/default.target.wants"
case "$2" in
  enable) mkdir -p "$wants" && ln -sf "../$3" "$wants/$3" ;;
  disable) rm -f "$wants/$4" ;;
esac
"""
# The program that each service manager starts, and what it does in a test.
TOOLS = {"linux": ("systemctl", SYSTEMCTL)}


def _exists(ask):
    try:
        ask()
    except platforms.Unsupported:
        return False
    return True


# What stintd itself uses, and whether this system has one. Each follows from the code of stintd and not from the name of
# the system. So when macOS gets one (issue 20, PR 5), the tests below and those of isolated.py use it without a change here.
REAL = platforms.service_manager
HAS_ONE = _exists(REAL)
needs_a_real_one = unittest.skipUnless(HAS_ONE, "stintd has no service manager on macOS yet (issue 20, PR 5)")


def stand_in():
    """Use a MadeUp one in every test of this process, but only on a system without a real one."""
    if not HAS_ONE:
        platforms.service_manager = MadeUp


def fail(folder, *commands):
    """Make these commands of the made-up tool fail from now on, or every one."""
    (folder / "broken").write_text("".join(f"{command}\n" for command in commands))


def tool(test, folder):
    """The folder with a made-up tool and `stintd` in it, which is the only one on the PATH until the test ends.

    The tool writes each command to the file `calls`. To make every command fail, call fail().
    """
    folder = Path(folder) / "bin"
    folder.mkdir()
    for name, text in (TOOLS[sys.platform], ("stintd", "#!/bin/sh\n")):
        (folder / name).write_text(text)
        (folder / name).chmod(0o755)
    # Tests run in a temporary folder, from which nothing is installed.
    for patch in (mock.patch.dict(os.environ, PATH=str(folder)), mock.patch.object(installing, "_is_ephemeral", lambda path: False)):
        patch.start()
        test.addCleanup(patch.stop)
    return folder
