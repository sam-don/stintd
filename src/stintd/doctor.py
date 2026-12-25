"""Check each step between an agent's files and the backends, and say what to fix."""

import fcntl
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit

from stintd.events import DEFAULT_CONTENT
from stintd.sender import Refused, Unavailable, post
from stintd.settings import SIGNALS
from stintd.store import SCHEMA_VERSION
from stintd.transcript import read_only

# How many of an agent's newest sessions to try.
SAMPLE = 5
# Valid requests with nothing in them, so checking stores nothing.
EMPTY = {"traces": b'{"resourceSpans":[]}', "metrics": b'{"resourceMetrics":[]}'}
PATHS = {
    "traces": "The path is usually /v1/traces.",
    "metrics": "For Prometheus the path is /api/v1/otlp/v1/metrics, and it needs --web.enable-otlp-receiver.",
}


@dataclass(frozen=True)
class Check:
    area: str
    name: str
    # ok, off (not in use), warn, or fail.
    status: str
    message: str
    hint: str | None = None


def ago(then_ns, now_ns):
    seconds = max(0, now_ns - then_ns) // 1_000_000_000
    for size, unit in ((86_400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return f"{seconds}s ago"


def check_agent(source, now_ns):
    def result(status, message, hint=None):
        return Check("agents", source.name, status, message, hint)

    if not source.root.is_dir():
        return result("off", "not found")
    found = []
    try:
        for path in source.find():
            try:
                found.append((source.stat(path)[1], path))
            except FileNotFoundError:
                continue
    except OSError as error:
        return result("fail", f"cannot read its folder: {error.strerror}")
    if not found:
        return result("off", "no sessions yet")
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
    changed = f"last change {ago(found[0][0], now_ns)}"
    if not events:
        return result("warn", f"nothing recognised in the newest sessions, {changed}",
                      "Its format may have changed. Look for a newer version of stintd.")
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


def read_state(directory):
    """Return the saved state as numbers, or None when there is none yet."""
    path = directory / "state.db"
    if not path.exists():
        return None
    with read_only(path) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            raise ValueError("written by a different version of stintd")
        spans, attempts = db.execute("SELECT coalesce(sum(spans), 0), coalesce(max(attempts), 0) FROM outbox").fetchone()
        return {
            **dict(db.execute("SELECT key, value FROM meta")),
            "events": db.execute("SELECT count(*) FROM seen").fetchone()[0],
            "waiting": spans, "attempts": attempts,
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
    return Check("service", "saved", "ok", message)


def advice(signal, error):
    if error.status in (401, 403):
        return f"Save a token or password with `stintd config login {signal}`."
    if error.status in (404, 405):
        return f"The server is there, but not at this path. {PATHS[signal]}"
    if error.status and 300 <= error.status < 400:
        return "It redirects somewhere else. Use the final address."
    if "WRONG_VERSION_NUMBER" in str(error):
        return "This server does not use https. Try http."
    if error.status is None:
        return "Is it running, and is the address right?"
    return None


def check_backend(signal, settings, state, now_ns):
    def result(status, message, hint=None):
        return Check("sending", signal, status, message, hint)

    try:
        backend = settings.backend(signal)
        mode = settings.content() if signal == "traces" else DEFAULT_CONTENT
    except (OSError, ValueError) as error:
        return result("fail", str(error))
    if backend is None:
        return result("off", "no address set", f"Set one with `stintd config set {signal}-url ADDRESS`.")
    # Only the server and path, because people share this output.
    parts = urlsplit(backend.url)
    address = f"{parts.scheme}://{parts.netloc}{parts.path}"
    try:
        post(backend, EMPTY[signal])
    except Unavailable as error:
        return result("fail", f"{address}: {error}", advice(signal, error))
    except Refused as error:
        # Some servers refuse a request with nothing in it.
        return result("warn", f"{address} answered {error} to an empty request",
                      "This can be normal. Check that new data arrives.")
    sent = (state or {}).get(f"{signal}_sent_ns")
    extra = f", sending {mode}" if mode != DEFAULT_CONTENT else ""
    return result("ok", f"{address} works, " + (f"last sent {ago(sent, now_ns)}" if sent else "no send recorded yet") + extra)


def examine(sources, settings, directory, installed, now_ns):
    """Run every check. Nothing is changed, and no activity is sent."""
    checks = [check_agent(source, now_ns) for source in sources]
    checks.append(check_service(directory, installed))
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
        lines.append(f"  {check.status:<4}  {check.name:<{width}}  {check.message}")
        if check.hint:
            lines.append(f"  {'':<4}  {'':<{width}}  {check.hint}")
    return "\n".join(lines)
