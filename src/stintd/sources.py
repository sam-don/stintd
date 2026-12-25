"""The agents stintd can read.

A source has:

- `agent`: its name in events
- `name`: its name in the log
- `root`: the folder that holds its sessions, which may not exist
- `watches(parts)`: whether to watch the folder at this path below the root
- `source_of(path)`: which session a changed file belongs to, or None
- `find()`: every session
- `stat(path)`: (size, time) of a session, which change when it does
- `follow(path, content="metadata_only")`: an object with `update()`, which returns
  the transcript so far, `forget(events)`, called when events are saved, and `keep`,
  whether to hold on to it when the session is quiet
- `read(path, content="full")`: a whole session, once
- `originals(transcripts)`: (as read, without copies) pairs
"""

from pathlib import Path

from stintd.antigravity import LOG, Antigravity, AntigravityApp
from stintd.claude_transcript import Claude, Cowork
from stintd.grok import DATABASE, USAGE, Grok
from stintd.grok_app import NAME as GROK_APP
from stintd.grok_app import GrokApp
from stintd.opencode import NAME, OpenCode


def all_sources():
    return [Claude(), Cowork(), Antigravity(), AntigravityApp(), Grok(), GrokApp(), OpenCode()]


def source_for(path):
    """The source that can read a file the user named, and what to read."""
    path = Path(path).absolute()
    if path.parts[-3:] == LOG:
        home = path.parents[4]
        return (AntigravityApp if home.name == "antigravity" else Antigravity)(home), path
    if path.name == GROK_APP:
        return GrokApp(path.parents[2]), path
    if path.name == NAME:
        return OpenCode(path.parent), path
    if path.name in (USAGE, DATABASE):
        path = path.parent
    if (path / DATABASE).exists() or (path / USAGE).exists():
        return Grok(), path
    return Claude(), path
