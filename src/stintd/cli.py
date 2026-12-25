"""The stintd command."""

import argparse
import getpass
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
from stintd import service, systemd
from stintd.sender import check_url
from stintd.session import STATES
from stintd.settings import SIGNALS, Settings, basic
from stintd.sync import state_dir, sync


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
    settings = Settings()
    traces = settings.backend("traces", args.traces_url)
    metrics = settings.backend("metrics", args.metrics_url)
    if not (traces or metrics):
        print("stintd: no address to send to, see `stintd config`", file=sys.stderr)
        return 2
    new, waiting, problems = sync(config_dir(), traces, metrics)
    for problem in problems:
        print(f"stintd: {printable(problem)}", file=sys.stderr)
    print(f"{new:,} new events, {waiting:,} spans waiting to be sent")
    return 1 if problems else 0


def run_service(args):
    service.run(config_dir(), Settings(), state_dir())
    return 0


def show_config(args):
    settings = Settings()
    for signal in SIGNALS:
        backend = settings.backend(signal)
        password = "  (with a password)" if backend and backend.authorization else ""
        print(f"{signal}-url  {backend.url if backend else 'not set'}{password}")
    return 0


def set_config(args):
    settings, signal = Settings(), args.name.removesuffix("-url")
    before = settings.backend(signal)
    settings.set_url(signal, args.url)
    after = settings.backend(signal)
    if before and before.authorization and not (after and after.authorization):
        print(f"The saved password is for another server. Run `stintd config login {signal}`.", file=sys.stderr)
    return 0


def login(args):
    settings = Settings()
    backend = settings.backend(args.signal)
    if backend is None:
        raise ValueError(f"run `stintd config set {args.signal}-url ADDRESS` first")
    secret = getpass.getpass("Password: " if args.user else "Token: ") if sys.stdin.isatty() else sys.stdin.readline()
    secret = secret.strip()
    if not secret:
        raise ValueError("nothing was entered")
    settings.set_authorization(args.signal, basic(args.user, secret) if args.user else f"Bearer {secret}")
    if backend.url.startswith("http://"):
        print("This address is not encrypted, so others on the network could read the password.", file=sys.stderr)
    return 0


def logout(args):
    Settings().set_authorization(args.signal, None)
    return 0


def install_service(args):
    print(systemd.install())
    return 0


def remove_service(args):
    print(systemd.remove())
    return 0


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

    config = commands.add_parser("config", help="show or change where activity is sent")
    config.set_defaults(run=show_config)
    changes = config.add_subparsers(dest="change")
    names = [f"{signal}-url" for signal in SIGNALS]
    change = changes.add_parser("set", help="save an address")
    change.add_argument("name", choices=names)
    change.add_argument("url", type=web_address)
    change.set_defaults(run=set_config)
    change = changes.add_parser("unset", help="stop sending to an address")
    change.add_argument("name", choices=names)
    change.set_defaults(run=set_config, url=None)
    change = changes.add_parser("login", help="save a token, or a password with --user. It asks, or reads stdin")
    change.add_argument("signal", choices=SIGNALS)
    change.add_argument("--user", help="use a user name and password")
    change.set_defaults(run=login)
    change = changes.add_parser("logout", help="forget a password")
    change.add_argument("signal", choices=SIGNALS)
    change.set_defaults(run=logout)

    commands.add_parser("run", help="run in the foreground until stopped").set_defaults(run=run_service)
    unit = commands.add_parser("service", help="run in the background with systemd")
    actions = unit.add_subparsers(dest="action", required=True)
    actions.add_parser("install", help="start now and at every login").set_defaults(run=install_service)
    actions.add_parser("remove", help="stop and remove").set_defaults(run=remove_service)
    args = parser.parse_args(argv)
    try:
        code = args.run(args)
        sys.stdout.flush()
        return code
    except BrokenPipeError:
        # The reader stopped early, as `stintd events ... | head` does.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"stintd: {printable(str(error))}", file=sys.stderr)
        return 1
