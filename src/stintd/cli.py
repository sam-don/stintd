"""The stintd command."""

import argparse
import csv
import getpass
import json
import math
import os
import sqlite3
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, astuple, replace
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path, PurePath

from stintd import __version__
from stintd.events import CONTENT_MODES, DEFAULT_CONTENT, Tokens, to_json, without_content
from stintd import doctor, gemini_telemetry, history, hook, live, platforms, service
from stintd.inputs import DEFAULTS, INPUTS, check_files, current_input, file_agents, had_files, load as load_periods, readers
from stintd.platforms import config_dir, state_dir
from stintd.pricing import check_user, explain, load_user, prices as bundled_prices, unknown_buckets, use as use_prices
from stintd.sender import check_url
from stintd.session import ALIASES, STATES
from stintd.registry import is_external, source_ids
from stintd.source import SourceError
from stintd.sources import (
    _realpath, described, exists, folder_problem, inner_folder_hint, open_source, open_sources, resolved_directories, source_for,
)
from stintd.store import better
from stintd.settings import (
    SIGNALS, Settings, _save, basic, check_content, check_header_name, check_host_name, check_project_path,
    check_source, new_receiver_token, settings_stamp,
)
from stintd.sync import STATE, sync
from stintd.transcript import read_only


_HEADER_PARSE_ERROR = (
    "invalid header command. A value is read from a prompt or stdin, or given with --public"
)
_TOKEN_PARSE_ERROR = (
    "use `token set` or `token clear`. A token of your own is read from a prompt or stdin, with --own"
)
# By what follows `stintd config`. Someone may have tried to give a secret there.
_PARSE_ERRORS = {"header": _HEADER_PARSE_ERROR, "otlp-receiver": _TOKEN_PARSE_ERROR}
RECEIVER_HELP = "https://github.com/sam-don/stintd/blob/main/docs/receiver.md"


def _hide_errors(parser, shown):
    """Keep what the user typed out of parsing errors."""

    def error(message):
        parser.exit(2, f"{parser.prog}: error: {shown}\n")

    parser.error = error


class _Parser(argparse.ArgumentParser):
    def parse_args(self, args=None, namespace=None):
        self._argv = list(sys.argv[1:] if args is None else args)
        return super().parse_args(args, namespace)

    def error(self, message):
        argv = getattr(self, "_argv", [])
        if len(argv) >= 2 and argv[0] == "config" and argv[1] in _PARSE_ERRORS:
            self.exit(2, f"{self.prog}: error: {_PARSE_ERRORS[argv[1]]}\n")
        if argv[:1] == ["init"] and message.startswith("unrecognized arguments"):
            # Not repeated, because someone may have tried to give a token.
            self.exit(2, f"{self.prog}: error: unknown option for init. A secret is read from a prompt or stdin\n")
        super().error(message)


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
    rows = [("AGENT", "STATE", "FOR", "ORCHESTRATOR", "PROJECT")]
    for session in sorted(sessions, key=lambda s: (STATES.index(s.state), s.since_ms or 0)):
        state = f"{session.state} ({session.reason})" if session.reason else session.state
        project = printable(PurePath(session.cwd).name)[:40] if session.cwd else "-"
        rows.append((session.agent, state, elapsed(session.since_ms, now_ms), session.orchestrator or "-", project or "-"))
    if not any(session.orchestrator for session in sessions):
        rows = [(*row[:3], row[4]) for row in rows]
    widths = [max(map(len, column)) for column in zip(*rows)][:-1]
    return "\n".join(
        "  ".join([*(cell.ljust(w) for cell, w in zip(row, widths)), row[-1]]) for row in rows
    )


def load_config():
    config = Settings().load()
    use_prices(config.prices or None)
    return config


def load_prices():
    """Load the user's prices.json into the active table. A broken file raises."""
    table, warnings = load_user(config_dir())
    use_prices(table or None)
    return table, warnings


def configured_sources(config=None, problems=None):
    """The sources in the settings. Those from other packages that fail are added to `problems`."""
    config = config or load_config()
    return open_sources(config, problems=problems)


def tell(problems):
    """Say which sources from other packages are not used, and why."""
    for problem in described(problems):
        print(f"stintd: {printable(problem)}", file=sys.stderr)


def show_watch(args):
    from stintd import watch

    return watch.run(compact=args.compact, once_only=args.once, refresh=args.refresh)


def refresh_seconds(text):
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number of seconds") from None
    if not math.isfinite(value) or value < 0.1 or value > 3600:
        raise argparse.ArgumentTypeError("must be a finite number from 0.1 to 3600 seconds")
    return value


def show_status(args):
    broken = []
    sessions, problems = live.read_all(sources=configured_sources(problems=broken))
    tell(broken)
    for problem in problems:
        print(f"stintd: {printable(problem)}", file=sys.stderr)
    if args.json:
        print(json.dumps({"sessions": [s.to_dict() for s in sessions]}, indent=2))
    else:
        print(format_status(sessions, time.time_ns() // 1_000_000))
    return 1 if problems or broken else 0


def read_transcripts(source, paths, content="full"):
    """Return the transcripts, and whether every one could be read."""
    transcripts, all_read = [], True
    for path in paths:
        try:
            transcripts.append(source.read(path, content=content))
        except (OSError, ValueError) as error:
            reason = f"cannot read {path}: {error.strerror}" if isinstance(error, OSError) else str(error)
            print(f"stintd: {printable(reason)}", file=sys.stderr)
            all_read = False
    try:
        return [kept for _, kept in source.originals(transcripts)], all_read
    except SourceError as error:
        print(f"stintd: cannot read {printable(source.name)} sessions: {printable(str(error))}", file=sys.stderr)
        return [], False


def show_events(args):
    load_prices()
    groups, broken = {}, []
    try:
        sources = configured_sources(problems=broken)
    except (OSError, ValueError):
        sources = None
    tell(broken)
    named, complete = [(name, *source_for(name, sources)) for name in args.files], True
    # A source from another package can also fail when it is asked whose file it is.
    failed = [problem for source in sources or () for problem in getattr(source, "problems", ())]
    for problem in failed:
        print(f"stintd: {printable(problem)}", file=sys.stderr)
    for name, source, path in named:
        if (broken or failed) and not any(source is opened for opened in sources or ()):
            # It can be of the source that failed. Another one would find nothing in it, without an error.
            print(f"stintd: cannot read {printable(name)}: no source that works has this file", file=sys.stderr)
            complete = False
            continue
        groups.setdefault(getattr(source, "id", source.agent), (source, []))[1].append(path)
    mode = "full" if args.content else DEFAULT_CONTENT
    for source, paths in groups.values():
        transcripts, all_read = read_transcripts(source, paths, content=mode)
        complete = complete and all_read
        for transcript in transcripts:
            for event in transcript.events():
                shown = event if args.content else without_content(event)
                if not args.content and getattr(shown, "project", None) is not None:
                    shown = replace(shown, project=None)
                print(to_json(shown))
    return 0 if complete else 1


def usage_by_model(transcripts):
    models = {}
    for call in (c for t in transcripts for c in t.model_calls if c.tokens and c.tokens.total):
        row = models.setdefault(call.model or "unknown", {"calls": 0, "tokens": Tokens(), "cost_nano_usd": 0})
        row["calls"] += call.calls
        row["tokens"] = Tokens(*(None if a is None or b is None else a + b for a, b in zip(astuple(row["tokens"]), astuple(call.tokens))))
        # One unknown price makes the whole sum unknown.
        if call.cost_nano_usd is None or row["cost_nano_usd"] is None:
            row["cost_nano_usd"] = None
        else:
            row["cost_nano_usd"] += call.cost_nano_usd
    return dict(sorted(models.items()))


def _open_report(args):
    if getattr(args, "json", False) and getattr(args, "csv", False):
        raise history.ReportError("use either --json or --csv", 2)
    history.parse_by(getattr(args, "by", None))
    span = history.parse_range(getattr(args, "since", None), getattr(args, "until", None))
    if getattr(args, "limit", 0) is not None and getattr(args, "limit", 0) < 0:
        raise history.ReportError("--limit must be 0 or more", 2)
    config = load_config()
    broken = []
    report = history.open_history(configured_sources(config, broken))
    tell(broken)
    report.complete = report.complete and not broken
    for note in report.notes:
        print(f"stintd: {printable(note)}", file=sys.stderr)
    return report, span


def _price_text(cost, known=None):
    if cost is None:
        if known:
            return f"${known / 1e9:,.2f}+"
        return "unknown"
    return f"${cost / 1e9:,.2f}"


def _csv_cost(cost):
    return "" if cost is None else f"{cost / 1e9:.9f}"


def _token_text(value):
    return "unknown" if value is None else f"{value:,}"


def _when_text(ms):
    if not ms:
        return "-"
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def _took(ms):
    if ms is None:
        return "-"
    seconds = max(0, ms) // 1000
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02}m"


def _print_table(rows, right=()):
    cleaned = [[printable(str(cell)) for cell in row] for row in rows]
    widths = [max(len(row[i]) for row in cleaned) for i in range(len(cleaned[0]))]
    for row in cleaned:
        cells = [
            row[index].rjust(widths[index]) if index in right else row[index].ljust(widths[index])
            for index in range(len(row))
        ]
        print("  ".join(cells).rstrip())


def _project_text(path, labels, missing):
    if path == "/":
        return "/"
    label = labels.get(path)
    if label:
        return label
    return path or missing


def _clip_field(field, text):
    text = printable(str(text))
    if field == "project" and text.startswith("/"):
        return text
    return text[:40]


def show_usage(args):
    report, span = _open_report(args)
    try:
        by = history.parse_by(getattr(args, "by", None))
        if by is None and not args.csv:
            agents, unknown = history.default_usage(report, span, args.agent, args.project)
            for key, about in ((("grok", "app"), "in the Grok Build app are not included, because it does not record tokens"),
                               (("grok", "cli"), "that were cut off in the Grok CLI are not included, because it did not record their tokens"),
                               (("grok", "sdk"), "that were cut off in Grok Build's SDK are not included, because it did not record their tokens")):
                if count := unknown.count(key):
                    print(f"stintd: {count:,} turns {about}", file=sys.stderr)
            if args.json:
                print(json.dumps({"agents": agents}, indent=2))
            elif not agents:
                print("No usage found.")
            else:
                rows = [("AGENT", "MODEL", "CALLS", "INPUT", "CACHE READ", "CACHE WRITE", "OUTPUT", "API PRICE")]
                for agent, models in agents.items():
                    for model, row in models.items():
                        tokens, cost = row["tokens"], row["cost_nano_usd"]
                        counts = (row["calls"], tokens["input"], tokens["cache_read"],
                                  tokens["cache_write_5m"] + tokens["cache_write_1h"], tokens["output"])
                        rows.append((agent, printable(model)[:40], *(f"{n:,}" for n in counts), _price_text(cost)))
                _print_table(rows, right=range(2, 8))
            if any(row["cost_nano_usd"] is None for models in agents.values() for row in models.values()):
                print("stintd: some models have no known price; set one with `stintd prices set`", file=sys.stderr)
            return 0 if report.complete else 1
        fields = by or ["agent", "model"]
        rows = history.usage_rows(report, span, fields, args.agent, args.project)
        labels = history.folder_labels([row.get("project") for row in rows])
        if args.json:
            print(json.dumps({
                "since": span.since, "until": span.until, "timezone": span.timezone, "by": fields,
                "rows": [{**{field: row.get(field) for field in fields},
                          "turns": row["turns"], "calls": row["calls"], "tokens": row["tokens"],
                          "cost_nano_usd": row["cost_nano_usd"], "known_cost_nano_usd": row["known_cost_nano_usd"],
                          "unpriced_calls": row["unpriced_calls"], "calls_without_tokens": row["calls_without_tokens"]}
                         for row in rows],
            }, indent=2))
        elif args.csv:
            writer = csv.writer(sys.stdout)
            writer.writerow([*fields, "turns", "calls", "input", "cache_read", "cache_write_5m", "cache_write_1h",
                             "output", "reasoning", "cost_usd", "known_cost_usd", "unpriced_calls", "calls_without_tokens"])
            for row in rows:
                tokens = row["tokens"]
                writer.writerow([
                    *[printable("" if row.get(field) is None else str(row.get(field))) for field in fields],
                    "" if row["turns"] is None else row["turns"], row["calls"],
                    *["" if tokens[name] is None else tokens[name] for name in
                      ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output", "reasoning")],
                    _csv_cost(row["cost_nano_usd"]), _csv_cost(row["known_cost_nano_usd"]),
                    row["unpriced_calls"], row["calls_without_tokens"],
                ])
        elif not rows:
            print("No usage found.")
        else:
            header = [field.upper() for field in fields] + ["TURNS", "CALLS", "TOKENS", "API PRICE"]
            table = [tuple(header)]
            for row in rows:
                shown = []
                for field in fields:
                    value = row.get(field)
                    if field == "project":
                        value = _project_text(value, labels, "unknown")
                    shown.append("unknown" if value is None else _clip_field(field, value))
                total = None if all(row["tokens"][name] is None for name in row["tokens"]) else sum(
                    row["tokens"][name] or 0 for name in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output")
                )
                table.append((*shown, "-" if row["turns"] is None else f"{row['turns']:,}", f"{row['calls']:,}",
                              _token_text(total), _price_text(row["cost_nano_usd"], row["known_cost_nano_usd"])))
            _print_table(table, right=range(len(fields), len(fields) + 4))
        return 0 if report.complete else 1
    finally:
        report.close()


def show_sessions(args):
    report, span = _open_report(args)
    try:
        rows = history.session_rows(report, span, args.agent, args.project, args.limit)
        prefixes = history.unique_prefixes(history.all_session_ids(report))
        labels = history.folder_labels([row["project"] for row in rows])
        if args.json:
            print(json.dumps({"sessions": rows}, indent=2))
        elif args.csv:
            writer = csv.writer(sys.stdout)
            writer.writerow(["agent", "session_id", "client", "project", "start_ms", "end_ms", "active_ms", "turns",
                             "calls", "input", "cache_read", "cache_write_5m", "cache_write_1h", "output", "reasoning",
                             "cost_usd", "known_cost_usd", "unpriced_calls", "calls_without_tokens", "orchestrator"])
            for row in rows:
                tokens = row["tokens"]
                writer.writerow([
                    printable(row["agent"]), printable(row["session_id"]),
                    printable("" if row["client"] is None else row["client"]),
                    printable("" if row["project"] is None else row["project"]),
                    "" if row["start_ms"] is None else row["start_ms"],
                    "" if row["end_ms"] is None else row["end_ms"],
                    row["active_ms"], row["turns"], row["calls"],
                    *["" if tokens[name] is None else tokens[name] for name in
                      ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output", "reasoning")],
                    _csv_cost(row["cost_nano_usd"]), _csv_cost(row["known_cost_nano_usd"]),
                    row["unpriced_calls"], row["calls_without_tokens"], printable(row["orchestrator"] or ""),
                ])
        elif not rows:
            print("No sessions found.")
        else:
            table = [("SESSION", "AGENT", "PROJECT", "LAST ACTIVE", "TURNS", "TOKENS", "API PRICE", "DURATION")]
            for row in rows:
                total = None if all(row["tokens"][name] is None for name in row["tokens"]) else sum(
                    row["tokens"][name] or 0 for name in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output")
                )
                table.append((
                    prefixes[row["session_id"]], row["agent"],
                    _project_text(row["project"], labels, "-"),
                    _when_text(row["end_ms"]), f"{row['turns']:,}", _token_text(total),
                    _price_text(row["cost_nano_usd"], row["known_cost_nano_usd"]),
                    _took(row["active_ms"]),
                ))
            _print_table(table, right=(4, 5, 6, 7))
        return 0 if report.complete else 1
    finally:
        report.close()


def show_one(args):
    report, _span = _open_report(args)
    try:
        found = history.find_session(report, args.session, args.agent)
        if not found:
            print(f"stintd: no session matches {printable(args.session)}", file=sys.stderr)
            return 1
        if len(found) > 1:
            print(f"stintd: {printable(args.session)} matches more than one session:", file=sys.stderr)
            for agent, session_id in found:
                print(f"  {printable(agent)}  {printable(session_id)}", file=sys.stderr)
            return 1
        agent, session_id = found[0]
        session, turns = history.show_session(report, agent, session_id)
        if args.json:
            print(json.dumps({"session": session, "turns": turns}, indent=2))
        elif args.csv:
            writer = csv.writer(sys.stdout)
            writer.writerow(["number", "id", "origin", "outcome", "project", "start_ms", "end_ms", "calls",
                             "input", "cache_read", "cache_write_5m", "cache_write_1h", "output", "reasoning",
                             "cost_usd", "known_cost_usd", "unpriced_calls", "calls_without_tokens"])
            for turn in turns:
                tokens = turn["tokens"]
                writer.writerow([
                    "" if turn["number"] is None else turn["number"],
                    printable("" if turn["id"] is None else turn["id"]),
                    printable("" if turn["origin"] is None else turn["origin"]),
                    printable(turn["outcome"]),
                    printable("" if turn["project"] is None else turn["project"]),
                    "" if turn["start_ms"] is None else turn["start_ms"],
                    "" if turn["end_ms"] is None else turn["end_ms"],
                    turn["calls"],
                    *["" if tokens[name] is None else tokens[name] for name in
                      ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output", "reasoning")],
                    _csv_cost(turn["cost_nano_usd"]), _csv_cost(turn["known_cost_nano_usd"]),
                    turn["unpriced_calls"], turn["calls_without_tokens"],
                ])
        else:
            project = session["project"] if session["project"] else "unknown"
            print(f"Session {printable(session_id)}  {printable(agent)}  {printable(str(project))}")
            print()
            table = [("#", "STARTED", "TOOK", "OUTCOME", "MODELS", "CALLS", "TOOLS", "TOKENS", "API PRICE")]
            for turn in turns:
                models = ", ".join(item["model"] for item in turn["models"]) or "-"
                tools = sum(item["calls"] for item in turn["tools"])
                errors = sum(item["errors"] for item in turn["tools"])
                tool_text = f"{tools} ({errors} err)" if errors else str(tools)
                total = None if all(turn["tokens"][name] is None for name in turn["tokens"]) else sum(
                    turn["tokens"][name] or 0 for name in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output")
                )
                took = None
                if turn["start_ms"] is not None and turn["end_ms"] is not None and turn["end_ms"] >= turn["start_ms"]:
                    took = turn["end_ms"] - turn["start_ms"]
                table.append((
                    "-" if turn["number"] is None else str(turn["number"]),
                    _when_text(turn["start_ms"]), _took(took), printable(turn["outcome"]),
                    printable(models)[:40], str(turn["calls"]), tool_text, _token_text(total),
                    _price_text(turn["cost_nano_usd"], turn["known_cost_nano_usd"]),
                ))
            _print_table(table, right=(5, 6, 7, 8))
        return 0 if report.complete else 1
    finally:
        report.close()


def web_address(text):
    try:
        return check_url(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def run_sync(args):
    settings = Settings()
    stamp = settings_stamp(settings.directory)
    config = settings.load()
    use_prices(config.prices or None)
    traces = settings.backend("traces", args.traces_url) if args.traces_url else config.backends["traces"]
    metrics = settings.backend("metrics", args.metrics_url) if args.metrics_url else config.backends["metrics"]
    if not (traces or metrics):
        print("stintd: no address to send to, see `stintd config`", file=sys.stderr)
        return 2
    changed = lambda: settings_stamp(settings.directory) != stamp
    broken = []
    sources = open_sources(config, problems=broken)
    tell(broken)
    new, waiting, problems = sync(
        sources, traces, metrics, content=config.content, host=config.host,
        attributes=config.attributes, project_path=config.project_path,
        stop=changed, inputs=config.active_inputs,
    )
    for problem in problems:
        print(f"stintd: {printable(problem)}", file=sys.stderr)
    print(f"{new:,} new events, {waiting:,} spans waiting to be sent")
    if changed():
        print("stintd: settings changed, so some data was not sent. Run `stintd sync` again.", file=sys.stderr)
        return 1
    return 1 if problems or broken else 0


def run_service(args):
    service.run(None, Settings(), state_dir())
    return 0


def run_doctor(args):
    checks = doctor.examine(None, Settings(), state_dir(), platforms.service_manager().installed(), time.time_ns())
    print(doctor.to_json(checks) if args.json else "\n".join(map(printable, doctor.to_text(checks).split("\n"))))
    return 0 if doctor.healthy(checks) else 1


def show_config(args):
    settings = Settings()
    for signal in SIGNALS:
        backend = settings.backend(signal)
        password = "  (with a password)" if backend and backend.authorization else ""
        print(f"{signal}-url  {backend.url if backend else 'not set'}{password}")
        encoding = settings.encoding(signal)
        if encoding != "json":
            print(f"{signal}-encoding  {encoding}")
        compression = settings.compression(signal)
        if compression != "none":
            print(f"{signal}-compression  {compression}")
        ca_file = settings.ca_file(signal)
        if ca_file:
            print(f"{signal}-ca-file  {ca_file}")
        for name, value, secret, stale in settings.listed_headers(signal):
            if stale:
                print(f"{signal}-header  {name} (saved for another server)")
            elif secret:
                print(f"{signal}-header  {name} (secret)")
            else:
                print(f"{signal}-header  {name}: {value}")
    print(f"content      {settings.content()}")
    print(f"project-path {settings.project_path()}")
    print(f"host-name    {settings.host_name()}")
    receiving, port = settings.receiver()
    chosen = settings.inputs()
    if receiving:
        token = "  (with a token)" if settings.receiver_token() else ""
        print(f"otlp-receiver  http://127.0.0.1:{port}{token}")
    for agent, name in sorted(chosen.items()):
        print(f"input        {agent}: {name}{'' if receiving else ' (when otlp-receiver is on)'}")
    return 0


def directory_argument(text):
    if text == "default":
        return "default"
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = path.absolute()
    return str(path)


def list_sources(args):
    config = load_config()
    rows = [("SOURCE", "STATE", "DIRECTORY")]
    payload, problems = [], []
    try:
        open_sources(config, include_disabled=True)
    except ValueError as error:
        print(f"stintd: {error}", file=sys.stderr)
    open_sources(config, check_conflicts=False, problems=problems)
    for source_id in source_ids():
        source = config.sources[source_id]
        state = "on" if source.enabled else "disabled"
        if is_external(source_id) and not source.enabled:
            # Where it is would take running its code.
            rows.append((source_id, state, ""))
            payload.append({"source": source_id, "enabled": False, "directory": None})
            continue
        seen_dirs, seen_roots = set(), set()
        for entry, path in resolved_directories(source_id, config):
            real_dir = _realpath(path)
            try:
                real_root = _realpath(open_source(source_id, path).root)
            except SourceError:
                # Listed below.
                continue
            marks = []
            if entry == "default":
                marks.append("default")
            problem = folder_problem(path)
            if problem == "not found":
                marks.append("not found")
            elif problem:
                marks.append("unreadable")
            duplicate = real_dir in seen_dirs or real_root in seen_roots
            if duplicate:
                marks.append("same folder")
            seen_dirs.add(real_dir)
            seen_roots.add(real_root)
            extra = f"  ({', '.join(marks)})" if marks else ""
            rows.append((source_id, state, f"{path}{extra}"))
            payload.append({"source": source_id, "enabled": source.enabled, "directory": str(path),
                            "default": entry == "default", "found": exists(path), "duplicate": duplicate})
    for source_id, problem in problems:
        rows.append((source_id, "problem", printable(problem)))
        payload.append({"source": source_id, "enabled": None, "directory": None, "problem": problem})
    for source_id in config.unknown_sources:
        rows.append((source_id, "unknown", ""))
        payload.append({"source": source_id, "enabled": None, "directory": None})
    if args.json:
        print(json.dumps({"sources": payload}, indent=2))
    else:
        widths = [max(len(row[i]) for row in rows) for i in range(2)]
        for row in rows:
            print(f"{row[0]:<{widths[0]}}  {row[1]:<{widths[1]}}  {row[2]}")
    return 0


@contextmanager
def gemini_follows(stops=False):
    """Turn Gemini CLI's telemetry off where a command makes stintd stop reading it, or its file would only grow."""
    def counted():
        try:
            return gemini_telemetry.counted(Settings())
        except (OSError, ValueError):
            # Unknown, and no reason to refuse the command.
            return None

    before = counted()
    yield
    now = [] if stops else counted()
    if before and now is not None:
        for line in gemini_telemetry.stop([folder for folder in before if folder not in now]):
            print(f"stintd: {printable(line)}", file=sys.stderr)


@gemini_follows()
def source_command(args):
    settings = Settings()
    if args.verb == "list":
        return list_sources(args)
    if args.source not in source_ids() and args.verb not in ("reset", "remove-dir"):
        raise ValueError(f"unknown source {args.source}")
    if args.verb == "enable":
        settings.set_source_enabled(args.source, True)
    elif args.verb == "disable":
        settings.set_source_enabled(args.source, False)
        print("Saved totals are kept, and traces already waiting will still be sent. Enabling it again also reads what happened meanwhile.")
    elif args.verb == "reset":
        settings.reset_source(args.source)
    elif args.verb in ("add-dir", "remove-dir", "set-dirs"):
        directories = [directory_argument(item) for item in args.directories]
        # The hint takes the code of the source, which does not run while it is off.
        off = is_external(args.source) and not check_source(args.source, settings.source_entry(args.source) or {}).enabled
        for directory in directories:
            if directory != "default":
                hint = None if off else inner_folder_hint(args.source, directory)
                if hint:
                    print(f"stintd: {directory} looks like an inner folder; use {hint} instead?", file=sys.stderr)
                if not exists(directory):
                    print(f"stintd: {directory} was not found, and was saved anyway", file=sys.stderr)
        if args.verb == "add-dir":
            settings.add_source_directory(args.source, directories[0])
        elif args.verb == "remove-dir":
            settings.remove_source_directory(args.source, directories[0])
        else:
            settings.set_source_directories(args.source, directories)
    return 0


def list_resources(args):
    attributes = Settings().attributes()
    if args.json:
        print(json.dumps({"resource_attributes": attributes}, indent=2))
    elif not attributes:
        print("No resource attributes.")
    else:
        for key, value in sorted(attributes.items()):
            print(f"{key}  {value}")
    return 0


def resource_command(args):
    settings = Settings()
    if args.verb == "list":
        return list_resources(args)
    if args.verb == "set":
        settings.set_attribute(args.key, args.value)
    else:
        settings.set_attribute(args.key, None)
    return 0


def saved_periods():
    """Since when each agent is counted from which input, as the service saved it."""
    path = state_dir() / STATE
    if not path.exists():
        return {}
    try:
        with read_only(path) as db:
            return load_periods(db)
    except (sqlite3.Error, ValueError) as error:
        print(f"stintd: cannot read the saved state: {error}", file=sys.stderr)
        return {}


@gemini_follows()
def input_command(args):
    settings = Settings()
    # Also of other packages, unless they are turned off.
    readable = readers(open_sources(settings.load(), check_conflicts=False))
    if args.verb == "set":
        if args.input == "files":
            check_files(ALIASES.get(args.agent, args.agent), readable)
        settings.set_input(args.agent, args.input)
        if not settings.receiver()[0]:
            print("This applies once the receiver is on: `stintd config set otlp-receiver on`.", file=sys.stderr)
        return 0
    if args.verb == "unset":
        settings.set_input(args.agent, None)
        return 0
    # The service goes on counting an agent from its files when the package is turned off or removed.
    readable |= had_files(saved_periods())
    chosen, receiving = settings.inputs(), settings.receiver()[0]
    agents = {agent: (current_input(agent, chosen if receiving else {}, readable), chosen.get(agent))
              for agent in sorted({*file_agents(), *readable, *DEFAULTS, *chosen})}
    if args.json:
        print(json.dumps({"receiver": receiving, "inputs": {agent: used for agent, (used, _) in agents.items()}}, indent=2))
        return 0
    width = max(map(len, agents))
    for agent, (used, wanted) in agents.items():
        note = ""
        if wanted is not None:
            note = ("  (chosen)" if used == wanted else "  (files cannot be read)" if wanted == "files"
                    else f"  ({wanted} when otlp-receiver is on)")
        print(f"{agent:<{width}}  {used}{note}")
    print(f"{'others':<{width}}  traces")
    return 0


@gemini_follows()
def set_receiver(settings, name, value):
    if name == "otlp-receiver":
        if value not in (None, "on", "off"):
            raise ValueError("otlp-receiver must be on or off")
        settings.set_receiver(value == "on")
    else:
        if value is not None and not (value.isascii() and value.isdigit() and len(value) <= 5):
            raise ValueError("otlp-receiver-port must be a number from 1024 to 65535")
        settings.set_receiver_port(None if value is None else int(value))
    receiving, port = settings.receiver()
    if receiving:
        print(f"Programs on this computer can send OTLP over HTTP to http://127.0.0.1:{port}.")
        if settings.receiver_token():
            print("They must send the saved token.")
    return 0


def receiver_token(args):
    settings = Settings()
    if args.verb == "clear":
        settings.set_receiver_token(None)
        print("Programs no longer need a token to send.", file=sys.stderr)
        return 0
    token = _read_secret("Token: ") if args.own else new_receiver_token()
    settings.set_receiver_token(token)
    if not args.own:
        # Alone on stdout, so that a script can take it.
        print(token, flush=True)
        print("This is the only time the token is shown.", file=sys.stderr)
    print("Programs must now send it with every request. An older token no longer works.\n"
          f"{RECEIVER_HELP}#a-token says how.", file=sys.stderr)
    if not settings.receiver()[0]:
        print("This applies once the receiver is on: `stintd config set otlp-receiver on`.", file=sys.stderr)
    return 0


def set_config(args):
    settings = Settings()
    if args.name.startswith("otlp-receiver"):
        return set_receiver(settings, args.name, args.value)
    if args.name == "host-name":
        if args.value is not None:
            settings.set_host_name(check_host_name(args.value))
            print("Use a different name on each computer, or their totals will be mixed.")
        else:
            settings.set_host_name(None)
        return 0
    if args.name == "content":
        mode = check_content(args.value) if args.value is not None else None
        settings.set_content(mode)
        if mode and mode != DEFAULT_CONTENT:
            destination = settings.url("traces")
            where = destination or "the traces address once you set it"
            print(f"Content ({mode}) will be sent to {where}. Secrets are masked, but masking is never perfect.",
                  file=sys.stderr)
            print("Prompts, replies, and tool data can still contain paths.", file=sys.stderr)
        return 0
    if args.name == "project-path":
        mode = check_project_path(args.value) if args.value is not None else None
        settings.set_project_path(mode)
        effective = settings.project_path()
        if effective != "none":
            destination = settings.url("traces")
            where = destination or "the traces address once you set it"
            label = "Project folder name" if effective == "folder" else "Project path"
            print(f"{label} ({effective}) will be sent to {where}.", file=sys.stderr)
            if settings.content() != DEFAULT_CONTENT:
                print("Prompts, replies, and tool data can still contain paths.", file=sys.stderr)
        elif settings.content() != DEFAULT_CONTENT:
            print("Prompts, replies, and tool data can still contain paths.", file=sys.stderr)
        return 0
    if args.name.endswith("-encoding"):
        settings.set_encoding(args.name.removesuffix("-encoding"), args.value)
        return 0
    if args.name.endswith("-compression"):
        settings.set_compression(args.name.removesuffix("-compression"), args.value)
        return 0
    if args.name.endswith("-ca-file"):
        settings.set_ca_file(args.name.removesuffix("-ca-file"), args.value)
        return 0
    signal = args.name.removesuffix("-url")
    before = settings.backend(signal)
    url = check_url(args.value) if args.value is not None else None
    settings.set_url(signal, url)
    after = settings.backend(signal)
    lost_secret = before and (before.authorization or before.headers) and not (after and (after.authorization or after.headers))
    if lost_secret:
        print(f"The saved password or headers are for another server. Run `stintd config login {signal}`.", file=sys.stderr)
    if signal == "traces" and url is not None:
        mode = settings.content()
        if mode != DEFAULT_CONTENT:
            print(f"Content ({mode}) will be sent to {url}. Secrets are masked, but masking is never perfect.",
                  file=sys.stderr)
            print("Prompts, replies, and tool data can still contain paths.", file=sys.stderr)
    return 0


def _read_secret(prompt):
    secret = getpass.getpass(prompt) if sys.stdin.isatty() else sys.stdin.readline()
    secret = secret.strip()
    if not secret:
        raise ValueError("nothing was entered")
    return secret


def login(args):
    settings = Settings()
    backend = settings.backend(args.signal)
    if backend is None:
        raise ValueError(f"run `stintd config set {args.signal}-url ADDRESS` first")
    secret = _read_secret("Password: " if args.user else "Token: ")
    warning = settings.set_authorization(args.signal, basic(args.user, secret) if args.user else f"Bearer {secret}")
    if warning:
        print(warning, file=sys.stderr)
    if backend.url.startswith("http://"):
        print("This address is not encrypted, so others on the network could read the password.", file=sys.stderr)
    return 0


def set_header(args):
    if args.extra:
        raise ValueError("a header value is read from a prompt or stdin, or given with --public")
    settings = Settings()
    backend = settings.backend(args.signal)
    if backend is None:
        raise ValueError(f"run `stintd config set {args.signal}-url ADDRESS` first")
    name = check_header_name(args.name)
    if args.public is not None:
        warning = settings.set_header(args.signal, name, args.public, public=True)
    else:
        raw = getpass.getpass("Value: ") if sys.stdin.isatty() else sys.stdin.readline()
        value = raw[:-1] if raw.endswith("\n") else raw
        if value.endswith("\r"):
            value = value[:-1]
        if not value:
            raise ValueError("nothing was entered")
        warning = settings.set_header(args.signal, name, value, public=False)
        if backend.url.startswith("http://"):
            print("This address is not encrypted, so others on the network could read the header.", file=sys.stderr)
    if warning:
        print(warning, file=sys.stderr)
    return 0


def unset_header(args):
    Settings().unset_header(args.signal, args.name)
    return 0


def logout(args):
    Settings().set_authorization(args.signal, None)
    return 0


def _price_number(text):
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError("must be a finite number")
    return value


def _user_prices():
    table, warnings = load_prices()
    data = {
        "version": 1,
        "models": dict(table.get("models") or {}),
        "aliases": dict(table.get("aliases") or {}),
    }
    for key in ("web_search_usd_per_1000", "us_only_multiplier"):
        if key in table:
            data[key] = table[key]
    return data, warnings


def _write_prices(data):
    path = config_dir() / "prices.json"
    cleaned = {"version": 1}
    if data.get("models"):
        cleaned["models"] = data["models"]
    if data.get("aliases"):
        cleaned["aliases"] = data["aliases"]
    for key in ("web_search_usd_per_1000", "us_only_multiplier"):
        if key in data:
            cleaned[key] = data[key]
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Refuse an invalid table before replacing the file the service and CLI load.
    check_user(cleaned, path)
    _save(path, cleaned)
    load_prices()


def _copy_entry(name):
    user, _ = load_user(config_dir())
    if name in (user.get("models") or {}):
        return json.loads(json.dumps(user["models"][name]))
    if name in (user.get("aliases") or {}):
        return _copy_entry(user["aliases"][name])
    bundled = bundled_prices()["models"]
    if name in bundled:
        return json.loads(json.dumps(bundled[name]))
    raise ValueError(f"{name} has no known price to copy")


def _scale_rates(entry, times):
    scaled = dict(entry)
    factor = Decimal(str(times))
    for bucket in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output"):
        if bucket in scaled:
            scaled[bucket] = _scaled_usd(scaled[bucket], factor)
    if "long_prompt" in scaled:
        prompt = dict(scaled["long_prompt"])
        for bucket in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output"):
            if bucket in prompt:
                prompt[bucket] = _scaled_usd(prompt[bucket], factor)
        scaled["long_prompt"] = prompt
    if "changes" in scaled:
        changes = []
        for change in scaled["changes"]:
            item = dict(change)
            for bucket in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output"):
                if bucket in item:
                    item[bucket] = _scaled_usd(item[bucket], factor)
            changes.append(item)
        scaled["changes"] = changes
    return scaled


def _scaled_usd(value, factor):
    number = (Decimal(str(value)) * factor).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    if number == number.to_integral():
        return int(number)
    return float(number)


def _saved_notice():
    print("Saved totals and traces already sent will not change.")


def show_prices(args):
    table, warnings = load_prices()
    path = config_dir() / "prices.json"
    models = dict(table.get("models") or {})
    aliases = dict(table.get("aliases") or {})
    if args.verb == "show":
        found = explain(args.model, args.provider, at_ns=time.time_ns())
        if args.json:
            print(json.dumps(found, indent=2))
        elif found["source"] == "unknown":
            print(f"{printable(args.model)}  unknown")
            print(f"rule  {found['rule']}")
        else:
            print(f"{printable(args.model)}  {found['source']}")
            print(f"rule  {found['rule']}")
            print(f"matched  {printable(found['matched'] or '')}")
            for key, value in found["rates"].items():
                print(f"{key}  {value}")
        return 1 if found["source"] == "unknown" else 0
    if args.verb == "set":
        forms = [bool(args.free), bool(args.like), args.input is not None or args.output is not None]
        if sum(forms) != 1:
            raise ValueError("use exactly one of --free, --like, or --input and --output")
        if args.free and (args.times is not None or args.cache_read is not None or args.cache_write_5m is not None
                          or args.cache_write_1h is not None or args.fast_multiplier is not None
                          or args.input is not None or args.output is not None or args.like):
            raise ValueError("use exactly one of --free, --like, or --input and --output")
        if args.like:
            if (args.input is not None or args.output is not None or args.cache_read is not None
                    or args.cache_write_5m is not None or args.cache_write_1h is not None
                    or args.fast_multiplier is not None):
                raise ValueError("use exactly one of --free, --like, or --input and --output")
            entry = _copy_entry(args.like)
            if args.times is not None:
                if args.times <= 0:
                    raise ValueError("--times must be above 0")
                entry = _scale_rates(entry, args.times)
        elif args.free:
            entry = {"input": 0, "cache_read": 0, "cache_write_5m": 0, "cache_write_1h": 0, "output": 0,
                     "fast_multiplier": 1}
        else:
            if args.input is None or args.output is None:
                raise ValueError("--input and --output are both required")
            if args.times is not None:
                raise ValueError("--times is only used with --like")
            entry = {"input": args.input, "output": args.output}
            for flag, key in ((args.cache_read, "cache_read"), (args.cache_write_5m, "cache_write_5m"),
                              (args.cache_write_1h, "cache_write_1h"), (args.fast_multiplier, "fast_multiplier")):
                if flag is not None:
                    entry[key] = flag
        data, _ = _user_prices()
        data["models"][args.model] = entry
        data["aliases"].pop(args.model, None)
        _write_prices(data)
        missing = unknown_buckets(entry)
        if missing:
            print(f"These rates stay unknown: {', '.join(missing)}.", file=sys.stderr)
        _saved_notice()
        return 0
    if args.verb == "alias":
        data, _ = _user_prices()
        known = set(data["models"]) | set(bundled_prices()["models"])
        if args.target in data["aliases"]:
            raise ValueError(f"{args.target} is an alias, not a model")
        if args.target not in known:
            raise ValueError(f"{args.target} is not a user or bundled model")
        data["models"].pop(args.name, None)
        data["aliases"][args.name] = args.target
        _write_prices(data)
        _saved_notice()
        return 0
    if args.verb == "unset":
        data, _ = _user_prices()
        if args.name not in data["models"] and args.name not in data["aliases"]:
            raise ValueError(f"{args.name} is not a user price or alias")
        data["models"].pop(args.name, None)
        data["aliases"].pop(args.name, None)
        _write_prices(data)
        _saved_notice()
        return 0
    listed = {"path": str(path), "models": models, "aliases": aliases}
    if args.all:
        listed["bundled"] = bundled_prices()["models"]
    if args.json:
        print(json.dumps(listed, indent=2, sort_keys=True))
    else:
        print(path)
        if not models and not aliases and not args.all:
            print("No user prices.")
        for name, entry in sorted(models.items()):
            print(f"{printable(name)}  input {entry['input']}  output {entry['output']}")
        for name, target in sorted(aliases.items()):
            print(f"{printable(name)}  alias {printable(target)}")
        if args.all:
            for name, entry in sorted(bundled_prices()["models"].items()):
                if name not in models:
                    print(f"{printable(name)}  bundled  input {entry['input']}  output {entry['output']}")
        for warning in warnings:
            print(f"stintd: {warning}", file=sys.stderr)
    return 0


def install_service(args):
    print(platforms.service_manager().install())
    return 0


def remove_service(args):
    manager = platforms.service_manager()
    with gemini_follows(stops=manager.installed()):
        print(manager.remove())
    return 0


def main(argv=None):
    from stintd import init

    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["hook"]:
        # Its mistakes end with another status. It is added below for `stintd --help`.
        return hook.main(argv[1:])
    parser = _Parser(prog="stintd", description="Watch your coding agents.")
    parser.add_argument("--version", action="version", version=f"stintd {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("init", help="set up stintd step by step")
    init.add_arguments(setup)
    setup.set_defaults(run=init.run)
    status = commands.add_parser("status", help="show running agent sessions")
    status.add_argument("--json", action="store_true", help="print JSON")
    status.set_defaults(run=show_status)
    pushed = commands.add_parser("hook", help="say what a session is doing, from an agent's hook or a script")
    hook.add_arguments(pushed)
    watching = commands.add_parser("watch", help="show a live dashboard of running sessions")
    watching.add_argument("--compact", action="store_true", help="use a narrow layout")
    watching.add_argument("--once", action="store_true", help="print one snapshot and exit")
    watching.add_argument("--refresh", type=refresh_seconds, default=1.0, help="seconds between updates, from 0.1 to 3600")
    watching.set_defaults(run=show_watch)
    usage = commands.add_parser("usage", help="show tokens and API prices for every session")
    usage.add_argument("--since", help="today, 7d, or YYYY-MM-DD")
    usage.add_argument("--until", help="today or YYYY-MM-DD, including that whole day")
    usage.add_argument("--by", help="agent, model, project, day, or a comma-separated combination")
    usage.add_argument("--agent", help="only this agent")
    usage.add_argument("--project", help="folder name, or an exact path if it contains /")
    usage.add_argument("--json", action="store_true", help="print JSON")
    usage.add_argument("--csv", action="store_true", help="print CSV")
    usage.set_defaults(run=show_usage)
    sessions = commands.add_parser("sessions", help="list saved sessions")
    sessions.add_argument("--since", help="today, 7d, or YYYY-MM-DD")
    sessions.add_argument("--until", help="today or YYYY-MM-DD, including that whole day")
    sessions.add_argument("--agent", help="only this agent")
    sessions.add_argument("--project", help="folder name, or an exact path if it contains /")
    sessions.add_argument("--limit", type=int, default=20, help="how many sessions to show, or 0 for all")
    sessions.add_argument("--json", action="store_true", help="print JSON")
    sessions.add_argument("--csv", action="store_true", help="print CSV")
    sessions.set_defaults(run=show_sessions)
    one = commands.add_parser("show", help="show one session")
    one.add_argument("session", help="a session id, or a unique prefix")
    one.add_argument("--agent", help="only this agent")
    one.add_argument("--json", action="store_true", help="print JSON")
    one.add_argument("--csv", action="store_true", help="print CSV")
    one.set_defaults(run=show_one, since=None, until=None)
    price = commands.add_parser("prices", help="show or change model prices")
    price.add_argument("--all", action="store_true", help="also list bundled prices")
    price.add_argument("--json", action="store_true", help="print JSON")
    price.set_defaults(run=show_prices, verb=None, model=None, provider=None, free=False, like=None,
                       times=None, input=None, output=None, cache_read=None, cache_write_5m=None,
                       cache_write_1h=None, fast_multiplier=None, name=None, target=None, json=False)
    price_verbs = price.add_subparsers(dest="verb")
    shown = price_verbs.add_parser("show", help="show the price that a model name uses")
    shown.add_argument("model")
    shown.add_argument("--provider", help="provider name, when the agent reports one")
    shown.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print JSON")
    shown.set_defaults(run=show_prices)
    setter = price_verbs.add_parser("set", help="save a price for a model")
    setter.add_argument("model")
    setter.add_argument("--free", action="store_true", help="price every token bucket as zero")
    setter.add_argument("--like", metavar="MODEL", help="copy another model's current prices")
    setter.add_argument("--times", type=_price_number, help="scale copied rates")
    setter.add_argument("--input", type=_price_number, help="USD per million input tokens")
    setter.add_argument("--output", type=_price_number, help="USD per million output tokens")
    setter.add_argument("--cache-read", type=_price_number, help="USD per million cache-read tokens")
    setter.add_argument("--cache-write-5m", type=_price_number, help="USD per million 5-minute cache writes")
    setter.add_argument("--cache-write-1h", type=_price_number, help="USD per million 1-hour cache writes")
    setter.add_argument("--fast-multiplier", type=_price_number, help="multiplier for fast calls")
    setter.set_defaults(run=show_prices)
    alias = price_verbs.add_parser("alias", help="price one name as another model")
    alias.add_argument("name")
    alias.add_argument("target", metavar="MODEL")
    alias.set_defaults(run=show_prices)
    unset = price_verbs.add_parser("unset", help="remove a user price or alias")
    unset.add_argument("name")
    unset.set_defaults(run=show_prices)
    events = commands.add_parser("events", help="print the events in transcripts, one per line")
    events.add_argument("files", nargs="+", help="transcript files, Grok session folders, or a database of OpenCode or Grok Build's SDK")
    events.add_argument("--content", action="store_true", help="include session titles, prompts, replies, and tool data")
    events.set_defaults(run=show_events)
    once = commands.add_parser("sync", help="send new activity, then exit")
    once.add_argument("--traces-url", type=web_address, help="for example http://localhost:4318/v1/traces")
    once.add_argument("--metrics-url", type=web_address, help="for example http://localhost:9090/api/v1/otlp/v1/metrics")
    once.set_defaults(run=run_sync)

    check = commands.add_parser("doctor", help="check that agents can be read and that sending works")
    check.add_argument("--json", action="store_true", help="print JSON")
    check.set_defaults(run=run_doctor)

    config = commands.add_parser("config", help="show or change where and what activity is sent")
    config.set_defaults(run=show_config)
    changes = config.add_subparsers(dest="change")
    names = [
        *(f"{signal}-url" for signal in SIGNALS),
        *(f"{signal}-encoding" for signal in SIGNALS),
        *(f"{signal}-compression" for signal in SIGNALS),
        *(f"{signal}-ca-file" for signal in SIGNALS),
        "content",
        "project-path",
        "host-name",
        "otlp-receiver",
        "otlp-receiver-port",
    ]
    change = changes.add_parser("set", help="save an address, format, content mode, project path, or host name")
    change.add_argument("name", choices=names)
    change.add_argument("value", help=f"an address, json or protobuf, none or gzip, a CA file, a host name, one of: {', '.join(CONTENT_MODES)}, or none, folder, or full. on or off for otlp-receiver")
    change.set_defaults(run=set_config)
    change = changes.add_parser("unset", help="stop sending to an address, or reset a setting")
    change.add_argument("name", choices=names)
    change.set_defaults(run=set_config, value=None)
    source = changes.add_parser("source", help="choose which agents to read, and from where")
    source.set_defaults(run=source_command, verb=None)
    verbs = source.add_subparsers(dest="verb", required=True)
    listed = verbs.add_parser("list", help="show each source and its directories")
    listed.add_argument("--json", action="store_true", help="print JSON")
    listed.set_defaults(run=source_command)
    for verb, extra in (("enable", False), ("disable", False), ("reset", False)):
        item = verbs.add_parser(verb, help=f"{verb} a source")
        item.add_argument("source")
        item.set_defaults(run=source_command)
    add = verbs.add_parser("add-dir", help="also read another directory")
    add.add_argument("source")
    add.add_argument("directories", nargs=1, metavar="DIRECTORY")
    add.set_defaults(run=source_command)
    remove = verbs.add_parser("remove-dir", help="stop reading one directory")
    remove.add_argument("source")
    remove.add_argument("directories", nargs=1, metavar="DIRECTORY")
    remove.set_defaults(run=source_command)
    replace = verbs.add_parser("set-dirs", help="replace the directory list")
    replace.add_argument("source")
    replace.add_argument("directories", nargs="+", metavar="DIRECTORY")
    replace.set_defaults(run=source_command)
    resource = changes.add_parser("resource", help="add labels sent with every trace and metric")
    resource_verbs = resource.add_subparsers(dest="verb", required=True)
    listed = resource_verbs.add_parser("list", help="show resource attributes")
    listed.add_argument("--json", action="store_true", help="print JSON")
    listed.set_defaults(run=resource_command)
    item = resource_verbs.add_parser("set", help="save one resource attribute")
    item.add_argument("key")
    item.add_argument("value")
    item.set_defaults(run=resource_command)
    item = resource_verbs.add_parser("unset", help="remove one resource attribute")
    item.add_argument("key")
    item.set_defaults(run=resource_command)
    chosen = changes.add_parser("input", help="choose what counts for each agent: its files, or what it sends")
    input_verbs = chosen.add_subparsers(dest="verb", required=True)
    listed = input_verbs.add_parser("list", help="show what counts for each agent")
    listed.add_argument("--json", action="store_true", help="print JSON")
    listed.set_defaults(run=input_command)
    item = input_verbs.add_parser("set", help="count an agent from one input from now on")
    item.add_argument("agent")
    item.add_argument("input", choices=INPUTS)
    item.set_defaults(run=input_command)
    item = input_verbs.add_parser("unset", help="go back to an agent's default input")
    item.add_argument("agent")
    item.set_defaults(run=input_command)
    change = changes.add_parser("login", help="save a token, or a password with --user. It asks, or reads stdin")
    change.add_argument("signal", choices=SIGNALS)
    change.add_argument("--user", help="use a user name and password")
    change.set_defaults(run=login)
    change = changes.add_parser("logout", help="forget a password")
    change.add_argument("signal", choices=SIGNALS)
    change.set_defaults(run=logout)
    header = changes.add_parser("header", help="save or forget a custom HTTP header")
    header_actions = header.add_subparsers(dest="header_action", required=True)
    header_set = header_actions.add_parser("set", help="save a header. It asks, or reads stdin, unless --public is given")
    header_set.add_argument("signal", choices=SIGNALS)
    header_set.add_argument("name")
    header_set.add_argument("--public", metavar="VALUE", help="keep a nonsecret value in config.json")
    header_set.add_argument("extra", nargs="*", help=argparse.SUPPRESS)
    header_set.set_defaults(run=set_header)
    header_unset = header_actions.add_parser("unset", help="forget a header")
    header_unset.add_argument("signal", choices=SIGNALS)
    header_unset.add_argument("name")
    header_unset.set_defaults(run=unset_header)
    for item in (header, header_set, header_unset):
        _hide_errors(item, _HEADER_PARSE_ERROR)
    receiving = changes.add_parser("otlp-receiver", help="choose whether programs need a token to send to stintd")
    receiving_verbs = receiving.add_subparsers(dest="what", required=True)
    token = receiving_verbs.add_parser("token", help="the token that programs must send")
    token_verbs = token.add_subparsers(dest="verb", required=True)
    token_set = token_verbs.add_parser("set", help="make a new token, and show it once")
    token_set.add_argument("--own", action="store_true", help="use a token of your own. It asks, or reads stdin")
    token_set.set_defaults(run=receiver_token)
    token_clear = token_verbs.add_parser("clear", help="let every program on this computer send")
    token_clear.set_defaults(run=receiver_token)
    for item in (receiving, token, token_set, token_clear):
        _hide_errors(item, _TOKEN_PARSE_ERROR)

    commands.add_parser("run", help="run in the foreground until stopped").set_defaults(run=run_service)
    unit = commands.add_parser("service", help="run in the background")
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
    except history.ReportError as error:
        print(f"stintd: {printable(str(error))}", file=sys.stderr)
        return error.code
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"stintd: {printable(str(error))}", file=sys.stderr)
        return 1
