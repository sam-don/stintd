"""The stintd command."""

import argparse
import getpass
import json
import math
import os
import sqlite3
import sys
import time
from dataclasses import asdict, astuple, replace
from pathlib import Path, PurePath

from stintd import __version__
from stintd.events import CONTENT_MODES, DEFAULT_CONTENT, Tokens, to_json, without_content
from stintd import doctor, live, service, systemd
from stintd.sender import check_url
from stintd.session import STATES
from stintd.sources import TYPES, _realpath, exists, folder_problem, inner_folder_hint, open_sources, resolved_directories, source_for
from stintd.store import better
from stintd.settings import SIGNALS, SOURCE_IDS, Settings, basic, check_content, check_header_name, check_host_name
from stintd.sync import state_dir, sync


_HEADER_PARSE_ERROR = (
    "invalid header command. A value is read from a prompt or stdin, or given with --public"
)


def _hide_header_errors(parser):
    """Keep user-supplied header arguments out of parsing errors."""

    def error(message):
        parser.exit(2, f"{parser.prog}: error: {_HEADER_PARSE_ERROR}\n")

    parser.error = error


class _Parser(argparse.ArgumentParser):
    def parse_args(self, args=None, namespace=None):
        self._argv = list(sys.argv[1:] if args is None else args)
        return super().parse_args(args, namespace)

    def error(self, message):
        argv = getattr(self, "_argv", [])
        if len(argv) >= 2 and argv[0] == "config" and argv[1] == "header":
            self.exit(2, f"{self.prog}: error: {_HEADER_PARSE_ERROR}\n")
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
    rows = [("AGENT", "STATE", "FOR", "PROJECT")]
    for session in sorted(sessions, key=lambda s: (STATES.index(s.state), s.since_ms or 0)):
        state = f"{session.state} ({session.reason})" if session.reason else session.state
        project = printable(PurePath(session.cwd).name)[:40] if session.cwd else "-"
        rows.append((session.agent, state, elapsed(session.since_ms, now_ms), project or "-"))
    widths = [max(len(row[i]) for row in rows) for i in range(3)]
    return "\n".join(
        "  ".join([*(cell.ljust(w) for cell, w in zip(row, widths)), row[3]]) for row in rows
    )


def load_config():
    return Settings().load()


def configured_sources(config=None):
    config = config or load_config()
    return open_sources(config)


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
    sessions, problems = live.read_all(sources=configured_sources())
    for problem in problems:
        print(f"stintd: {printable(problem)}", file=sys.stderr)
    if args.json:
        print(json.dumps({"sessions": [s.to_dict() for s in sessions]}, indent=2))
    else:
        print(format_status(sessions, time.time_ns() // 1_000_000))
    return 1 if problems else 0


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
    return [kept for _, kept in source.originals(transcripts)], all_read


def show_events(args):
    groups = {}
    try:
        sources = configured_sources()
    except (OSError, ValueError):
        sources = None
    for name in args.files:
        source, path = source_for(name, sources)
        groups.setdefault(getattr(source, "id", source.agent), (source, []))[1].append(path)
    complete = True
    mode = "full" if args.content else DEFAULT_CONTENT
    for source, paths in groups.values():
        transcripts, all_read = read_transcripts(source, paths, content=mode)
        complete = complete and all_read
        for transcript in transcripts:
            for event in transcript.events():
                print(to_json(event if args.content else without_content(event)))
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


def show_usage(args):
    found, complete = {}, True
    seen = set()
    grouped = {}
    for source in configured_sources():
        if getattr(source, "duplicate", False):
            continue
        grouped.setdefault(source.id, []).append(source)
    for group in grouped.values():
        transcripts = []
        for source in group:
            read, all_read = [], True
            try:
                paths = source.find()
            except OSError as error:
                print(f"stintd: cannot read {source.directory}: {error.strerror}", file=sys.stderr)
                complete = False
                continue
            for path in paths:
                try:
                    read.append(source.read(path, content=DEFAULT_CONTENT))
                except (OSError, ValueError) as error:
                    reason = f"cannot read {path}: {error.strerror}" if isinstance(error, OSError) else str(error)
                    print(f"stintd: {printable(reason)}", file=sys.stderr)
                    all_read = False
            complete = complete and all_read
            transcripts.extend(read)
        best = {}
        for transcript in transcripts:
            for call in transcript.model_calls:
                key = (call.agent, "model_call", call.id)
                if key not in best or better(call, best[key]):
                    best[key] = call
        kept = [item for _, item in group[0].originals(transcripts)]
        unique = []
        for transcript in kept:
            calls = []
            for call in transcript.model_calls:
                key = (call.agent, "model_call", call.id)
                if key in seen:
                    continue
                seen.add(key)
                chosen = best.get(key, call)
                if chosen is not call and chosen.session_id != call.session_id:
                    chosen = replace(chosen, session_id=call.session_id)
                calls.append(chosen)
            unique.append(replace(transcript, model_calls=calls))
        found.setdefault(group[0].agent, []).extend(unique)
    unknown = [(c.agent, c.client) for transcripts in found.values() for t in transcripts for c in t.model_calls
               if c.tokens is None]
    for key, about in ((("grok", "app"), "in the Grok Build app are not included, because it does not record tokens"),
                       (("grok", "cli"), "that were cut off in the Grok CLI are not included, because it did not record their tokens")):
        if count := unknown.count(key):
            print(f"stintd: {count:,} turns {about}", file=sys.stderr)
    agents = {agent: models for agent, transcripts in found.items() if (models := usage_by_model(transcripts))}
    if args.json:
        plain = {a: {m: r | {"tokens": asdict(r["tokens"])} for m, r in models.items()} for a, models in agents.items()}
        print(json.dumps({"agents": plain}, indent=2))
    elif not agents:
        print("No usage found.")
    else:
        rows = [("AGENT", "MODEL", "CALLS", "INPUT", "CACHE READ", "CACHE WRITE", "OUTPUT", "API PRICE")]
        for agent, model, row in ((a, m, r) for a, models in agents.items() for m, r in models.items()):
            t, cost = row["tokens"], row["cost_nano_usd"]
            counts = (row["calls"], t.input, t.cache_read, t.cache_write_5m + t.cache_write_1h, t.output)
            price = "unknown" if cost is None else f"${cost / 1e9:,.2f}"
            rows.append((agent, printable(model)[:40], *(f"{n:,}" for n in counts), price))
        widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
        for agent, name, *numbers in rows:
            cells = agent.ljust(widths[0]), name.ljust(widths[1]), *(n.rjust(w) for n, w in zip(numbers, widths[2:]))
            print("  ".join(cells))
    return 0 if complete else 1


def web_address(text):
    try:
        return check_url(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def run_sync(args):
    settings = Settings()
    config = settings.load()
    traces = settings.backend("traces", args.traces_url) if args.traces_url else config.backends["traces"]
    metrics = settings.backend("metrics", args.metrics_url) if args.metrics_url else config.backends["metrics"]
    if not (traces or metrics):
        print("stintd: no address to send to, see `stintd config`", file=sys.stderr)
        return 2
    new, waiting, problems = sync(
        open_sources(config), traces, metrics, content=config.content, host=config.host, attributes=config.attributes
    )
    for problem in problems:
        print(f"stintd: {printable(problem)}", file=sys.stderr)
    print(f"{new:,} new events, {waiting:,} spans waiting to be sent")
    return 1 if problems else 0


def run_service(args):
    service.run(None, Settings(), state_dir())
    return 0


def run_doctor(args):
    checks = doctor.examine(None, Settings(), state_dir(), systemd.unit_path().exists(), time.time_ns())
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
    print(f"host-name    {settings.host_name()}")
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
    payload = []
    try:
        open_sources(config, include_disabled=True)
    except ValueError as error:
        print(f"stintd: {error}", file=sys.stderr)
    for source_id in SOURCE_IDS:
        source = config.sources[source_id]
        state = "on" if source.enabled else "disabled"
        seen_dirs, seen_roots = set(), set()
        for entry, path in resolved_directories(source_id, config):
            real_dir = _realpath(path)
            real_root = _realpath(TYPES[source_id](path).root)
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


def source_command(args):
    settings = Settings()
    if args.verb == "list":
        return list_sources(args)
    if args.source not in SOURCE_IDS and args.verb not in ("reset", "remove-dir"):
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
        for directory in directories:
            if directory != "default":
                hint = inner_folder_hint(args.source, directory)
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


def set_config(args):
    settings = Settings()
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


def install_service(args):
    print(systemd.install())
    return 0


def remove_service(args):
    print(systemd.remove())
    return 0


def main(argv=None):
    parser = _Parser(prog="stintd", description="Watch your coding agents.")
    parser.add_argument("--version", action="version", version=f"stintd {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="show running agent sessions")
    status.add_argument("--json", action="store_true", help="print JSON")
    status.set_defaults(run=show_status)
    watching = commands.add_parser("watch", help="show a live dashboard of running sessions")
    watching.add_argument("--compact", action="store_true", help="use a narrow layout")
    watching.add_argument("--once", action="store_true", help="print one snapshot and exit")
    watching.add_argument("--refresh", type=refresh_seconds, default=1.0, help="seconds between updates, from 0.1 to 3600")
    watching.set_defaults(run=show_watch)
    usage = commands.add_parser("usage", help="show tokens and API prices for every session")
    usage.add_argument("--json", action="store_true", help="print JSON")
    usage.set_defaults(run=show_usage)
    events = commands.add_parser("events", help="print the events in transcripts, one per line")
    events.add_argument("files", nargs="+", help="transcript files, Grok session folders, or an OpenCode database")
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
        "host-name",
    ]
    change = changes.add_parser("set", help="save an address, format, content mode, or host name")
    change.add_argument("name", choices=names)
    change.add_argument("value", help=f"an address, json or protobuf, none or gzip, a CA file, a host name, or one of: {', '.join(CONTENT_MODES)}")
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
        _hide_header_errors(item)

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
