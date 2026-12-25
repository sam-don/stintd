"""The agents stintd can read.

A source has:

- `agent`: its name in events
- `root`: the folder that holds its sessions, which may not exist
- `watches(parts)`: whether to watch the folder at this path below the root
- `source_of(path)`: which session a changed file belongs to, or None
- `find()`: every session
- `stat(path)`: (size, time) of a session, which change when it does
- `follow(path)`: an object with `update()`, which returns the transcript so far,
  and `forget(events)`, called when events are saved
- `read(path)`: a whole session, once
- `originals(transcripts)`: (as read, without copies) pairs
"""

from pathlib import Path

from stintd.antigravity import LOG, Antigravity
from stintd.claude_transcript import Claude
from stintd.grok import DATABASE, USAGE, Grok


def all_sources():
    return [Claude(), Antigravity(), Grok()]


def source_for(path):
    """The source that can read a file the user named, and what to read."""
    path = Path(path).absolute()
    if path.parts[-3:] == LOG:
        return Antigravity(path.parents[4]), path
    if path.name in (USAGE, DATABASE):
        path = path.parent
    if (path / DATABASE).exists() or (path / USAGE).exists():
        return Grok(), path
    return Claude(), path
