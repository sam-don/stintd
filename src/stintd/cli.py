"""The stintd command."""

import argparse
import json
import sys
import time
from pathlib import PurePath

from stintd import __version__
from stintd.claude_state import read_sessions
from stintd.session import STATES


def printable(text):
    """Drop control and bidirectional characters, which could rewrite a terminal."""
    return "".join(c for c in text if c.isprintable())


def elapsed(since_ms, now_ms):
    if since_ms is None:
        return "-"
    seconds = max(0, now_ms - since_ms) // 1000
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02}m"


def format_status(sessions, now_ms):
    if not sessions:
        return "No running agent sessions."
    rows = [("AGENT", "STATE", "FOR", "PROJECT")]
    for session in sorted(sessions, key=lambda s: (STATES.index(s.state), s.since_ms or 0)):
        state = f"{session.state} ({session.reason})" if session.reason else session.state
        project = printable(PurePath(session.cwd).name)[:40] if session.cwd else "-"
        rows.append((session.agent, state, elapsed(session.since_ms, now_ms), project or "-"))
    widths = [max(len(row[i]) for row in rows) for i in range(3)]
    return "\n".join(
        "  ".join([*(cell.ljust(w) for cell, w in zip(row, widths)), row[3]]) for row in rows
    )


def main(argv=None):
    parser = argparse.ArgumentParser(prog="stintd", description="Watch your coding agents.")
    parser.add_argument("--version", action="version", version=f"stintd {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="show running agent sessions")
    status.add_argument("--json", action="store_true", help="print JSON")
    args = parser.parse_args(argv)

    try:
        sessions = read_sessions()
    except OSError as error:
        print(f"stintd: cannot read Claude sessions: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"sessions": [s.to_dict() for s in sessions]}, indent=2))
    else:
        print(format_status(sessions, time.time_ns() // 1_000_000))
    return 0
