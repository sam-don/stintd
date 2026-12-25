"""The stintd command."""

import argparse
import json
import os
import sqlite3
import sys
import time
from dataclasses import asdict, astuple
from pathlib import PurePath

from stintd import __version__, claude_transcript
from stintd.claude_state import config_dir, read_sessions
from stintd.events import Tokens, to_json, without_content
from stintd.sender import check_url
from stintd.session import STATES
from stintd.sync import sync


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


def show_status(args):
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


def read_transcripts(paths):
    """Return the transcripts, and whether every file could be read."""
    transcripts, all_read = [], True
    for path in paths:
        try:
            transcripts.append(claude_transcript.read(path))
        except OSError as error:
            print(f"stintd: cannot read {printable(str(path))}: {error.strerror}", file=sys.stderr)
            all_read = False
    return [kept for _, kept in claude_transcript.remove_copies(transcripts)], all_read


def show_events(args):
    transcripts, all_read = read_transcripts(args.files)
    for transcript in transcripts:
        for event in transcript.events():
            print(to_json(event if args.content else without_content(event)))
    return 0 if all_read else 1


def usage_by_model(transcripts):
    models = {}
    for call in (c for t in transcripts for c in t.model_calls if c.tokens.total):
        row = models.setdefault(call.model or "unknown", {"calls": 0, "tokens": Tokens(), "cost_nano_usd": 0})
        row["calls"] += 1
        row["tokens"] = Tokens(*(a + b for a, b in zip(astuple(row["tokens"]), astuple(call.tokens))))
        # One unknown price makes the whole sum unknown.
        if call.cost_nano_usd is None or row["cost_nano_usd"] is None:
            row["cost_nano_usd"] = None
        else:
            row["cost_nano_usd"] += call.cost_nano_usd
    return dict(sorted(models.items()))


def show_usage(args):
    transcripts, all_read = read_transcripts(claude_transcript.find(config_dir()))
    models = usage_by_model(transcripts)
    if args.json:
        print(json.dumps({"models": {m: r | {"tokens": asdict(r["tokens"])} for m, r in models.items()}}, indent=2))
    elif not models:
        print("No Claude Code usage found.")
    else:
        rows = [("MODEL", "CALLS", "INPUT", "CACHE READ", "CACHE WRITE", "OUTPUT", "API PRICE")]
        for model, row in models.items():
            t, cost = row["tokens"], row["cost_nano_usd"]
            counts = (row["calls"], t.input, t.cache_read, t.cache_write_5m + t.cache_write_1h, t.output)
            price = "unknown" if cost is None else f"${cost / 1e9:,.2f}"
            rows.append((printable(model)[:40], *(f"{n:,}" for n in counts), price))
        widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
        for name, *numbers in rows:
            print("  ".join([name.ljust(widths[0]), *(n.rjust(w) for n, w in zip(numbers, widths[1:]))]))
    return 0 if all_read else 1


def web_address(text):
    try:
        return check_url(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def run_sync(args):
    if not (args.traces_url or args.metrics_url):
        print("stintd: give --traces-url, --metrics-url, or both", file=sys.stderr)
        return 2
    try:
        new, waiting, problems = sync(config_dir(), args.traces_url, args.metrics_url)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"stintd: {error}", file=sys.stderr)
        return 1
    for problem in problems:
        print(f"stintd: {printable(problem)}", file=sys.stderr)
    print(f"{new:,} new events, {waiting:,} spans waiting to be sent")
    return 1 if problems else 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="stintd", description="Watch your coding agents.")
    parser.add_argument("--version", action="version", version=f"stintd {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="show running agent sessions")
    status.add_argument("--json", action="store_true", help="print JSON")
    status.set_defaults(run=show_status)
    usage = commands.add_parser("usage", help="show tokens and API prices for all Claude Code sessions")
    usage.add_argument("--json", action="store_true", help="print JSON")
    usage.set_defaults(run=show_usage)
    events = commands.add_parser("events", help="print the events in Claude Code transcripts, one per line")
    events.add_argument("files", nargs="+", help="transcript files (.jsonl)")
    events.add_argument("--content", action="store_true", help="include prompts, replies, and tool data")
    events.set_defaults(run=show_events)
    once = commands.add_parser("sync", help="send new activity, without prompts or tool data, then exit")
    once.add_argument("--traces-url", type=web_address, help="for example http://localhost:4318/v1/traces")
    once.add_argument("--metrics-url", type=web_address, help="for example http://localhost:9090/api/v1/otlp/v1/metrics")
    once.set_defaults(run=run_sync)
    args = parser.parse_args(argv)
    try:
        code = args.run(args)
        sys.stdout.flush()
        return code
    except BrokenPipeError:
        # The reader stopped early, as `stintd events ... | head` does.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
