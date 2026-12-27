"""Send waiting traces and metrics to OTLP/HTTP backends."""

import http.client
import json
import random
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from stintd import __version__, otlp

TIMEOUT_SECONDS = 10
FIRST_WAIT_SECONDS = 5
LONGEST_WAIT_SECONDS = 300


class Unavailable(Exception):
    """The backend may accept the same data later."""

    def __init__(self, message, status=None):
        super().__init__(message)
        # The HTTP status, or None when there was no answer.
        self.status = status


class Refused(Exception):
    """The backend will never accept this data."""


class TooLarge(Refused):
    """The backend may accept the same data in smaller requests."""


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    # Following one would turn the POST into a GET, and its 200 would look like
    # success although nothing was stored.
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirects)


def check_url(url):
    try:
        parts = urlsplit(url)
        valid = parts.scheme in ("http", "https") and parts.hostname and parts.port != 0
    except ValueError:
        valid, parts = False, None
    if parts and "@" in parts.netloc:
        # Not repeated in the message, because it probably holds a password.
        raise ValueError("leave the password out of the address, and use `stintd config login`")
    if not valid or any(c.isspace() or not c.isprintable() for c in url):
        raise ValueError(f"not an http or https address: {url!r}")
    return url


def _reason(error):
    """What the server says is wrong, if that is short enough to show."""
    try:
        text = error.read(200).decode("utf-8", "replace").strip()
    except (OSError, http.client.HTTPException):
        return ""
    if text[:1] in ("", "<") or text == "{}":
        return ""
    return ": " + "".join(c if c.isprintable() else " " for c in text)


def post(backend, body):
    """Send one request. Return a warning from the backend, or None."""
    headers = {"Content-Type": "application/json", "User-Agent": f"stintd/{__version__}"}
    if backend.authorization:
        headers["Authorization"] = backend.authorization
    request = urllib.request.Request(backend.url, data=body, headers=headers)
    try:
        with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            answer = response.read(65536)
    except urllib.error.HTTPError as error:
        with error:
            message = f"HTTP {error.code} {error.reason}{_reason(error)}"
        # These say the data itself is bad. Anything else, such as a wrong
        # address or password, can be fixed, so the data is kept.
        if error.code == 413:
            raise TooLarge(message) from None
        if error.code in (400, 422):
            raise Refused(message) from None
        raise Unavailable(message, error.code) from None
    except (OSError, http.client.HTTPException) as error:
        raise Unavailable(str(getattr(error, "reason", error)) or type(error).__name__) from None
    if answer.lstrip()[:1] == b"<":
        # Something else lives at this address, and it did not keep the data.
        raise Unavailable("answered with a web page", 404)
    try:
        partial = json.loads(answer or b"{}").get("partialSuccess") or {}
        rejected = int(partial.get("rejectedSpans") or partial.get("rejectedDataPoints") or 0)
        return f"{rejected} rejected: {partial.get('errorMessage', '')}" if rejected else None
    except (ValueError, TypeError, AttributeError):
        return None


def wait_ns(attempts):
    """How long to wait after a failure: longer each time, and never in step."""
    seconds = min(LONGEST_WAIT_SECONDS, FIRST_WAIT_SECONDS * 2 ** min(attempts, 10))
    return int(seconds * random.uniform(0.5, 1) * 1_000_000_000)


def send_traces(store, backend, clock=time.time_ns):
    """Send everything that is due. Return a list of problems."""
    problems = []
    while waiting := store.next_trace(clock()):
        row_id, body, spans, attempts = waiting
        try:
            warning = post(backend, body)
        except Refused as error:
            if isinstance(error, TooLarge) and store.trace_too_large(row_id, body):
                continue
            store.trace_refused(row_id, spans)
            problems.append(f"traces: dropped {spans} spans: {error}")
        except Unavailable as error:
            store.trace_failed(row_id, clock() + wait_ns(attempts))
            problems.append(f"traces: will retry: {error}")
            # The rest would fail in the same way.
            break
        else:
            store.trace_sent(row_id, clock())
            if warning:
                problems.append(f"traces: {warning}")
    return problems


def send_metrics(store, backend, clock=time.time_ns):
    """Send the running totals. A failure needs no queue: the next total covers it."""
    counters = store.counters()
    if not counters:
        return []
    try:
        try:
            warning = post(backend, otlp.metrics(counters, store.host, clock(), store.metrics_sent_ns(), attributes=store.attributes))
        except Refused:
            if all(c.sent for c in counters):
                raise
            # An earlier request may have arrived although its answer was lost. The zeros
            # of new counters are then too old, and would be refused for ever.
            warning = post(backend, otlp.metrics(counters, store.host, clock(), zeros=False, attributes=store.attributes))
    except (Refused, Unavailable) as error:
        return [f"metrics: will retry: {error}"]
    store.counters_sent(counters, clock())
    return [f"metrics: {warning}"] if warning else []
