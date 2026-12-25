"""The agents stintd can read.

A source has:

- `agent`: its name in events
- `name`: its name in the log
- `root`: the folder that holds its sessions, which may not exist
- `watches(parts)`: whether to watch the folder at this path below the root
- `source_of(path)`: which session a changed file belongs to, or None
- `find()`: every session
- `stat(path)`: (size, time) of a session, which change when it does
- `follow(path)`: an object with `update()`, which returns the transcript so far,
  `forget(events)`, called when events are saved, and `keep`, whether to hold on to it
  when the session is quiet
- `read(path)`: a whole session, once
- `originals(transcripts)`: (as read, without copies) pairs
"""

from pathlib import Path

from stintd.antigravity import LOG, Antigravity
from stintd.claude_transcript import Claude, Cowork
from stintd.grok import DATABASE, USAGE, Grok
from stintd.opencode import NAME, OpenCode


def all_sources():
    return [Claude(), Cowork(), Antigravity(), Grok(), OpenCode()]


def source_for(path):
    """The source that can read a file the user named, and what to read."""
    path = Path(path).absolute()
    if path.parts[-3:] == LOG:
        return Antigravity(path.parents[4]), path
    if path.name == NAME:
        return OpenCode(path.parent), path
    if path.name in (USAGE, DATABASE):
        path = path.parent
    if (path / DATABASE).exists() or (path / USAGE).exists():
        return Grok(), path
    return Claude(), path
