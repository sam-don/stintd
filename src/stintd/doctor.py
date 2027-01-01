"""Check each step between an agent's files and the backends, and say what to fix."""

import fcntl
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from urllib.parse import urlsplit

from stintd.events import DEFAULT_CONTENT
from stintd.otlp_source import FOLDER, OtlpSource
from stintd.receiver import NEEDS_TOKEN
from stintd.sender import Refused, Unavailable, post, traces_key
from stintd.registry import source_ids
from stintd.settings import SIGNALS, Backend
from stintd.sources import folder_problem, is_external, open_sources, variables
from stintd.store import SCHEMA_VERSION
from stintd.transcript import read_only
from stintd.systemd import PASSED_ON, passed_on, unit_path, unquote

# How many of an agent's newest sessions to try.
SAMPLE = 5
# Valid requests with nothing in them, so checking stores nothing.
EMPTY = {"traces": b'{"resourceSpans":[]}', "metrics": b'{"resourceMetrics":[]}'}
PATHS = {
    "traces": "The path is usually /v1/traces.",
    "metrics": "For Prometheus the path is /api/v1/otlp/v1/metrics, and it needs --web.enable-otlp-receiver.",
}


PLUGIN_HINT = "It comes from another package. Update or remove that, or turn it off with `stintd config source disable`."


@dataclass(frozen=True)
class Check:
    area: str
    name: str
    # ok, off (not in use), warn, or fail.
    status: str
    message: str
    hint: str | None = None
    directory: str | None = None


def ago(then_ns, now_ns):
    seconds = max(0, now_ns - then_ns) // 1_000_000_000
    for size, unit in ((86_400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return f"{seconds}s ago"


def check_agent(source, now_ns, enabled=True, explicit=False):
    check = _check_sessions(source, now_ns, enabled, explicit)
    if is_external(source) and enabled and check.status != "fail" and folder_problem(source.root) is None:
        if problem := plugin_problem(source):
            return replace(check, status="fail", message=problem, hint=PLUGIN_HINT)
    return check


def plugin_problem(source):
    """What fails in the parts of a source that reading its sessions does not use, or None."""
    try:
        source.live()
        for path in source.find()[-1:]:
            follower = source.follow(path)
            transcript = follower.update()
            source.originals([transcript])
            source.source_of(path)
            follower.keep, follower.forget(transcript.events())
    except FileNotFoundError:
        pass
    except OSError as error:
        return str(error)
    source.live_folders()
    source.watches(("folder",))
    return source.problems[0] if source.problems else None


def _check_sessions(source, now_ns, enabled, explicit):
    def result(status, message, hint=None):
        directory = str(getattr(source, "directory", source.root))
        return Check("agents", source.name, status, message, hint, directory)

    if not enabled:
        return result("off", "disabled in settings")
    if getattr(source, "duplicate", False):
        return result("off", "same folder as another directory")
    problem = folder_problem(source.root)
    if problem == "not found":
        return result("warn" if explicit else "off", "not found")
    if problem:
        return result("fail", problem)
    found = []
    try:
        copies = getattr(source, "copies", dict)()
        for path in source.find():
            if not copies.get(path, (0, True))[1]:
                # It says nothing about the format.
                continue
            try:
                found.append((source.stat(path)[1], path))
            except FileNotFoundError:
                continue
    except OSError as error:
        return result("fail", f"cannot read its folder: {error.strerror}")
    skipped = ""
    if turns := sum(copied for copied, _ in copies.values()):
        skipped = f", not counting {turns} turn{'s' if turns > 1 else ''} copied from other agents" \
                  f" in {len(copies)} session{'s' if len(copies) > 1 else ''}"
    if not found:
        return result("off", f"no sessions yet{skipped}")
    found.sort(reverse=True)
    events, problems = 0, []
    for _, path in found[:SAMPLE]:
        try:
            events += len(source.read(path, content=DEFAULT_CONTENT).events())
        except FileNotFoundError:
            continue
        except OSError as error:
            problems.append(f"cannot read {path}: {error.strerror}")
        except ValueError as error:
            problems.append(str(error))
    if problems:
        return result("fail", problems[0])
    changed = f"last change {ago(found[0][0], now_ns)}{skipped}"
    if not events:
        package = "the package that reads it" if is_external(source) else "stintd"
        return result("warn", f"nothing recognised in the newest sessions, {changed}",
                      f"Its format may have changed. Look for a newer version of {package}.")
    if (missing := getattr(source, "not_read", lambda: None)()):
        return result("warn", f"{missing}, {changed}", "stintd reads these sessions only while they are not compressed.")
    return result("ok", changed)


def is_running(directory):
    """Whether a stintd holds the lock, without making the file."""
    try:
        with open(directory / "lock") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def check_service(directory, installed):
    if is_running(directory):
        return Check("service", "service", "ok", "running")
    if installed:
        return Check("service", "service", "fail", "installed but not running",
                     "See why with `journalctl --user -u stintd`.")
    return Check("service", "service", "warn", "not running", "Start it with `stintd service install`.")


def check_receiver(config, directory, now_ns):
    """Whether programs on this computer can send to stintd."""
    def result(status, message, hint=None):
        return Check("service", "otlp receiver", status, message, hint)

    address = f"http://127.0.0.1:{config.otlp_receiver_port}"
    token = "with a token" if config.otlp_receiver_token else "without a token"
    if not is_running(directory):
        return result("off", f"{address} works {token} while the service runs")
    try:
        # Empty, so nothing is saved. The token is not sent, because another program may use this port.
        post(Backend(f"{address}/v1/traces"), EMPTY["traces"])
        if config.otlp_receiver_token:
            return result("fail", f"{address} takes data without the token",
                          "The service may not have seen the change yet. If this stays, another program uses this port.")
    except (Refused, Unavailable, ValueError) as error:
        # Another program may want a login too, so the status alone is not enough.
        refused = getattr(error, "status", None) == 401 and NEEDS_TOKEN in str(error)
        if not (config.otlp_receiver_token and refused):
            return result("fail", f"{address}: {error}",
                          "Another program may use this port. Choose one with `stintd config set otlp-receiver-port PORT`.")
    source, newest = OtlpSource(directory / FOLDER), 0
    try:
        for path in source.find():
            with suppress(FileNotFoundError):
                # The service removes what it has saved.
                newest = max(newest, source.stat(path)[1])
    except OSError as error:
        return result("fail", f"cannot read {source.directory}: {error.strerror}")
    return result("ok", f"{address} works {token}, " + (f"last data {ago(newest, now_ns)}" if newest else "nothing received yet"))


def read_state(directory):
    """Return the saved state as numbers, or None when there is none yet."""
    path = directory / "state.db"
    if not path.exists():
        return None
    with read_only(path) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        # Version 3 has all of this too, until the service or a sync upgrades it.
        if version not in (3, SCHEMA_VERSION):
            raise ValueError("written by a different version of stintd")
        spans, attempts = db.execute("SELECT coalesce(sum(spans), 0), coalesce(max(attempts), 0) FROM outbox").fetchone()
        tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        history = None
        if {"turns", "model_calls", "tool_calls"} <= tables:
            history = {
                "turns": db.execute("SELECT count(*) FROM turns").fetchone()[0],
                "calls": db.execute("SELECT count(*) FROM model_calls").fetchone()[0],
            }
        return {
            **dict(db.execute("SELECT key, value FROM meta")),
            "events": db.execute("SELECT count(*) FROM seen").fetchone()[0],
            "waiting": spans, "attempts": attempts, "history": history,
        }


def check_state(state):
    if state is None:
        return Check("service", "saved", "off", "nothing yet")
    message = f"{state['events']:,} events, {state['waiting']:,} spans waiting"
    if dropped := state.get("dropped_spans"):
        return Check("service", "saved", "warn", f"{message}, {dropped:,} dropped",
                     "The queue was full, or a backend refused them. The service log says which.")
    if state["attempts"]:
        return Check("service", "saved", "warn", f"{message} after {state['attempts']} failed attempts")
    if state.get("history") is None or not state.get("history_complete_ns"):
        history = state.get("history") or {}
        saved = f"{history.get('turns', 0):,} turns, {history.get('calls', 0):,} calls" if history else "no history tables yet"
        return Check("service", "saved", "warn", f"{message}; history is still being built ({saved})",
                     "Leave the service running, or run `stintd sync`, until every session has been read.")
    return Check("service", "saved", "ok", message)


def _host(url, domain):
    host = (urlsplit(url).hostname or "").lower()
    return host == domain or host.endswith("." + domain)


def _tls_hint(signal, error):
    text = str(error).lower()
    if "certificate required" in text or "certificate_required" in text:
        return "This server wants a client certificate. stintd cannot send one; put a Collector in between."
    if "hostname mismatch" in text or "ip address mismatch" in text or "doesn't match" in text:
        return "The certificate is for another name. Use a name in the certificate, or reissue it."
    if "authority key identifier" in text or "key usage" in text or "missing aki" in text:
        return "Reissue the CA certificate. Python 3.13 and later check it more strictly."
    if any(part in text for part in (
        "unable to get local issuer", "self signed", "self-signed", "unknown ca",
        "certificate verify failed",
    )):
        return f"The certificate is not trusted. Save the CA with `stintd config set {signal}-ca-file PATH`."
    return None


def advice(signal, error, url="", accepted=False):
    text = str(error).lower()
    status = getattr(error, "status", None)
    tls = _tls_hint(signal, error) if status is None else None
    if tls:
        return tls
    if status in (401, 403):
        if "no org id" in text or "x-scope-orgid" in text:
            return f"Save the tenant with `stintd config header set {signal} x-scope-orgid --public TENANT`."
        if "x-honeycomb-dataset" in text:
            return (f"Classic Honeycomb needs `stintd config header set {signal} x-honeycomb-dataset --public DATASET`, "
                    "as well as x-honeycomb-team.")
        if _host(url, "honeycomb.io"):
            return f"Save the key with `stintd config header set {signal} x-honeycomb-team`, and check the US or EU address."
        if _host(url, "signoz.cloud"):
            return f"Save the key with `stintd config header set {signal} signoz-ingestion-key`, and check the region."
        if _host(url, "grafana.net"):
            return f"Run `stintd config login {signal} --user INSTANCE_ID`, and check that the token can write."
        return (f"Save a token or password with `stintd config login {signal}`, "
                f"or a header with `stintd config header set {signal} NAME`.")
    if status in (404, 405):
        if signal == "metrics" and urlsplit(url).port == 4318:
            return "Jaeger takes only traces. A Collector needs a metrics pipeline."
        if _host(url, "grafana.net"):
            return f"The path must include /otlp/v1/{signal}."
        extra = {
            "traces": " Common paths are /v1/traces and /insert/opentelemetry/v1/traces.",
            "metrics": " Common paths are /v1/metrics, /opentelemetry/v1/metrics and /api/v1/otlp/v1/metrics.",
        }[signal]
        return f"The server is there, but not at this path. {PATHS[signal]}{extra}"
    if status == 413:
        return "A proxy or the backend refused the size. Lower the request, or raise the limit."
    if status == 429:
        return "The backend is limiting requests. stintd will retry."
    if status and 300 <= status < 400:
        return "It redirects somewhere else. Use the final address."
    if "WRONG_VERSION_NUMBER" in str(error):
        return "This server does not use https. Try http."
    if status in (400, 415, 422):
        if "unsupported path requested" in text:
            if signal == "metrics":
                return "VictoriaMetrics expects /opentelemetry/v1/metrics."
            return "VictoriaTraces expects /insert/opentelemetry/v1/traces."
        if "json encoding isn't supported" in text or "json encoding is not supported" in text:
            return f"This backend wants protobuf. Run `stintd config set {signal}-encoding protobuf`."
        if signal == "traces" and not accepted:
            return "Traces are kept until a request to this address and format succeeds."
        if status in (400, 422):
            return "This can be normal. Check that new data arrives."
    if status is None:
        return "Is it running, and is the address right?"
    return None


def check_backend(signal, settings, state, now_ns):
    def result(status, message, hint=None):
        return Check("sending", signal, status, message, hint)

    try:
        backend = settings.backend(signal)
        mode = settings.content() if signal == "traces" else DEFAULT_CONTENT
        project = settings.project_path() if signal == "traces" else None
    except (OSError, ValueError) as error:
        return result("fail", str(error))
    if backend is None:
        return result("off", "no address set", f"Set one with `stintd config set {signal}-url ADDRESS`.")
    # Only the server and path, because people share this output.
    parts = urlsplit(backend.url)
    address = f"{parts.scheme}://{parts.netloc}{parts.path}"
    accepted = bool(state and state.get("traces_accepted") == traces_key(backend)) if signal == "traces" else True
    unused_ca = None
    if backend.ca_file and parts.scheme == "http":
        unused_ca = f"{signal}-ca-file is unused with an http address."

    def other_encoding_works():
        other = "protobuf" if backend.encoding == "json" else "json"
        try:
            post(replace(backend, encoding=other), EMPTY[signal])
        except (Refused, Unavailable, ValueError):
            return None
        return other

    try:
        post(backend, EMPTY[signal])
    except Unavailable as error:
        if error.status == 415 and (other := other_encoding_works()):
            return result("fail", f"{address}: {error}",
                          f"The other encoding worked. Run `stintd config set {signal}-encoding {other}`.")
        return result("fail", f"{address}: {error}", advice(signal, error, backend.url, accepted) or unused_ca)
    except Refused as error:
        hint = None
        if error.status in (400, 422) and (other := other_encoding_works()):
            return result("fail", f"{address} answered {error} to an empty request",
                          f"The other encoding worked. Run `stintd config set {signal}-encoding {other}`.")
        hint = advice(signal, error, backend.url, accepted)
        # Some servers refuse a request with nothing in it.
        return result("warn", f"{address} answered {error} to an empty request",
                      hint or unused_ca or "This can be normal. Check that new data arrives.")
    sent = (state or {}).get(f"{signal}_sent_ns")
    extra = f", sending {mode}" if mode != DEFAULT_CONTENT else ""
    if project is not None:
        extra += f", project {project}"
    message = f"{address} works, " + (f"last sent {ago(sent, now_ns)}" if sent else "no send recorded yet") + extra
    if unused_ca:
        return result("warn", message, unused_ca)
    return result("ok", message)


def check_prices(settings):
    """Whether the user's prices.json is missing, valid, or broken."""
    from stintd.pricing import USER_PRICES, load_user

    path = settings.directory / USER_PRICES
    if not path.exists():
        return Check("settings", "prices", "off", "no file")
    try:
        table, warnings = load_user(settings.directory)
    except (OSError, ValueError) as error:
        return Check("settings", "prices", "fail", str(error))
    models = len(table.get("models") or {})
    aliases = len(table.get("aliases") or {})
    message = f"{models} model{'s' if models != 1 else ''}, {aliases} alias{'es' if aliases != 1 else ''}"
    if warnings:
        return Check("settings", "prices", "warn", f"{message}; {warnings[0]}")
    return Check("settings", "prices", "ok", message)


def check_settings(settings):
    try:
        config = settings.load()
    except (OSError, ValueError) as error:
        return [Check("settings", "settings", "fail", str(error))], None
    checks = [Check("settings", "settings", "ok", "valid")]
    for warning in (*config.warnings, *config.price_warnings):
        checks.append(Check("settings", "settings", "warn", warning))
    return checks, config


def _unit_environment():
    path = unit_path()
    if not path.exists():
        return {}
    found = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("Environment="):
            value = unquote(line.removeprefix("Environment="))
            if "=" in value:
                name, _, text = value.partition("=")
                found[name] = text
    return found


def check_environment(config):
    checks = []
    unit = _unit_environment()
    if not unit:
        return checks
    uses_default = {name: (source_id, "default" in config.sources[source_id].directories)
                    for name, source_id in variables(config).items()}
    for name, (source_id, default) in uses_default.items():
        if os.environ.get(name) and not default:
            checks.append(Check("settings", name, "warn", f"{name} is set, but {source_id} uses only explicit directories"))
    passed = passed_on(more=tuple(uses_default))
    for name in dict.fromkeys((*PASSED_ON, *uses_default)):
        if name in uses_default and not uses_default[name][1]:
            continue
        shell, saved = passed.get(name), unit.get(name)
        if shell != saved and (shell or saved):
            checks.append(Check("settings", name, "warn", "the service and this shell disagree",
                                "Reinstall the service after changing this variable."))
    return checks


def examine(sources, settings, directory, installed, now_ns):
    """Run every check. Nothing is changed, and no activity is sent."""
    setting_checks, config = check_settings(settings)
    checks = list(setting_checks)
    checks.append(check_prices(settings))
    if config is not None:
        checks.append(Check("settings", "project-path", "ok", config.project_path))
        checks += check_environment(config)
    if sources is not None:
        checks += [check_agent(source, now_ns) for source in sources]
    elif config is not None:
        broken = []
        try:
            opened = open_sources(config, include_disabled=True, problems=broken)
        except ValueError as error:
            checks.append(Check("settings", "sources", "fail", str(error)))
            opened = []
        by_id = {}
        for source in opened:
            by_id.setdefault(source.id, []).append(source)
        for source_id in source_ids():
            source_config = config.sources[source_id]
            for source in by_id.get(source_id, []):
                entry = getattr(source, "configured", "default")
                checks.append(check_agent(source, now_ns, source_config.enabled, entry != "default"))
            if not source_config.enabled and source_id not in by_id:
                checks.append(Check("agents", source_id, "off", "disabled in settings"))
        checks += [Check("agents", source_id, "fail", reason, PLUGIN_HINT) for source_id, reason in broken]
    checks.append(check_service(directory, installed))
    if config is not None and config.otlp_receiver:
        checks.append(check_receiver(config, directory, now_ns))
    state = None
    try:
        state = read_state(directory)
        checks.append(check_state(state))
    except (OSError, ValueError, sqlite3.Error) as error:
        checks.append(Check("service", "saved", "fail", f"cannot read the saved state: {error}"))
    with ThreadPoolExecutor() as pool:
        checks += pool.map(lambda signal: check_backend(signal, settings, state, now_ns), SIGNALS)
    return checks


def to_json(checks):
    return json.dumps({"ok": healthy(checks), "checks": [asdict(c) for c in checks]}, indent=2)


def healthy(checks):
    return all(c.status != "fail" for c in checks)


def to_text(checks):
    width, lines, area = max(len(c.name) for c in checks), [], None
    for check in checks:
        if check.area != area:
            area = check.area
            lines += [*([""] if lines else []), area.capitalize()]
        message = f"{check.directory}: {check.message}" if check.directory else check.message
        lines.append(f"  {check.status:<4}  {check.name:<{width}}  {message}")
        if check.hint:
            lines.append(f"  {'':<4}  {'':<{width}}  {check.hint}")
    return "\n".join(lines)
