"""Send waiting traces and metrics to OTLP/HTTP backends."""

import base64
import codecs
import gzip
import http.client
import json
import os
import random
import re
import ssl
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from stintd import __version__, otlp, otlp_proto, wire

TIMEOUT_SECONDS = 10
FIRST_WAIT_SECONDS = 5
LONGEST_WAIT_SECONDS = 300
# Read this much of an error, then redact, then keep a short piece.
ERROR_READ = 4096
ERROR_SHOW = 200
# What str.strip() removes from text that was decoded as Latin-1.
LATIN_1_SPACE = "".join(c for c in map(chr, range(256)) if c.isspace())

# path -> ((path, size, mtime), context)
_tls_cache = {}


class Unavailable(Exception):
    """The backend may accept the same data later."""

    def __init__(self, message, status=None):
        super().__init__(message)
        # The HTTP status, or None when there was no answer.
        self.status = status


class Refused(Exception):
    """The backend will never accept this data."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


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


def traces_key(backend):
    """The server, path, encoding and compression a successful trace send is tied to."""
    parts = urlsplit(backend.url)
    port = parts.port or {"http": 80, "https": 443}[parts.scheme]
    encoding = getattr(backend, "encoding", "json")
    compression = getattr(backend, "compression", "none")
    return f"{parts.scheme}://{parts.hostname}:{port}{parts.path}|{encoding}|{compression}"


def authorization_secrets(authorization):
    """The Authorization header, its bare token, and a Basic password."""
    if not authorization:
        return []
    found = [authorization]
    scheme, _, token = authorization.partition(" ")
    if token:
        found.append(token)
        if scheme.lower() == "basic":
            try:
                decoded = base64.b64decode(token.encode()).decode()
            except (ValueError, UnicodeDecodeError):
                decoded = ""
            if ":" in decoded:
                password = decoded.split(":", 1)[1]
                if password and password not in found:
                    found.append(password)
    return found


def _secrets(backend):
    found = []
    for item in (*(getattr(backend, "secrets", ()) or ()), *authorization_secrets(getattr(backend, "authorization", None))):
        if item and item not in found:
            found.append(item)
    return found


def _secret_forms(secret):
    """The secret as it is, and as JSON encoders write it."""
    escaped = json.dumps(secret)[1:-1]
    # Some encoders write \u00E4 instead of \u00e4. Every escape is matched, so that
    # an escaped backslash followed by "u00e4" is left alone.
    upper = re.sub(r"\\(?:u([0-9a-f]{4})|.)", lambda m: "\\u" + m[1].upper() if m[1] else m[0], escaped)
    return list(dict.fromkeys((secret, json.dumps(secret, ensure_ascii=False)[1:-1], escaped, upper)))


def _read_limit(secrets):
    # Characters are as good as bytes here: the ASCII-escaped form is counted too,
    # and it is never shorter than the secret in UTF-8.
    longest = 0
    for secret in secrets:
        for form in _secret_forms(secret):
            longest = max(longest, len(form))
    return max(ERROR_READ, longest + ERROR_READ)


def _read_reply(handle, secrets, minimum=ERROR_READ):
    limit = max(minimum, _read_limit(secrets))
    raw = handle.read(limit + 1)
    return raw[:limit], len(raw) > limit


def _redact(text, secrets):
    if any(secret and len(secret) < 4 for secret in secrets):
        return ""
    forms = []
    for secret in secrets:
        if secret:
            forms.extend(_secret_forms(secret))
    for secret in sorted(forms, key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    return text


def _redact_tail(text, secrets, public=None):
    """Hide a secret prefix left at the end of a truncated reply.

    `public` gives, by secret, how many characters at its start are not secret.
    A prefix that lies within them is kept.
    """
    forms = []
    for secret in secrets:
        if secret and len(secret) >= 4:
            shortest = max(3, (public or {}).get(secret, 0))
            forms.extend((form, shortest) for form in _secret_forms(secret))
    # The longest piece of any form wins. The end of an escape can also look like the
    # start of another form, and hiding only that would leave the rest visible.
    longest = 0
    for form, shortest in forms:
        for size in range(min(len(form) - 1, len(text)), max(longest, shortest), -1):
            if text.endswith(form[:size]):
                longest = size
                break
    return text[:-longest] + "[redacted]" if longest else text


def _shown(text, secrets, truncated=False, public=None):
    # _plain comes last. A secret can hold characters that it replaces, such as a
    # no-break space, and would then no longer match.
    text = _redact(text, secrets)
    if truncated and text:
        text = _redact_tail(text, secrets, public)
    return _plain(text)


def _scheme_length(authorization):
    """The length of a known scheme and its space, which are not secret."""
    scheme, space, _ = (authorization or "").partition(" ")
    return len(scheme + space) if space and scheme.lower() in ("basic", "bearer") else 0


def _shown_status(text, secrets, authorization=None):
    """Like _shown, for text from the status line.

    http.client reads that line as Latin-1, so a secret written as UTF-8 looks different.
    It also strips the ends of the reason. That can take a space, or half a character,
    off a secret, so the text always counts as truncated.
    """
    found = []
    public = {}
    for secret in secrets:
        for form in (secret, secret.encode().decode("latin-1")):
            # Other spaces, such as U+3000, are never stripped from Latin-1 text. Without
            # them a secret could look too short, and that would hide the whole line.
            forms = (form, form.strip(LATIN_1_SPACE))
            found.extend(forms)
            if secret == authorization:
                public.update(dict.fromkeys(forms, _scheme_length(authorization)))
    text = _shown(text.strip(), list(dict.fromkeys(found)), truncated=True, public=public)
    # Cut only now. Cutting first could split a secret, and its start would be shown.
    return text.strip()[:ERROR_SHOW]


def _protobuf(content_type):
    return "application/x-protobuf" in (content_type or "").split(";")[0].strip().lower()


def _plain(text):
    return "".join(c if c.isprintable() else " " for c in text)


def _decode(raw, truncated):
    """Decode a reply. A character that the read limit cut in half is left out.

    As U+FFFD it would follow a secret prefix and hide it from _redact_tail.
    """
    return codecs.getincrementaldecoder("utf-8")("replace").decode(raw, final=not truncated)


def _error_text(raw, content_type, secrets, truncated=False):
    """What the server says is wrong, if that is short enough to show."""
    if _protobuf(content_type):
        try:
            text = wire.message(wire.fields(raw), 2).decode("utf-8", "replace")
        except ValueError:
            text = ""
        # A field that was cut is damaged data, so a message found here is whole.
        truncated = False
    else:
        text = _decode(raw, truncated)
        start = text.strip()
        if start[:1] in ("", "<") or start == "{}":
            return ""
    # Stripped only now, because a secret can start or end with a space.
    text = _shown(text, secrets, truncated).strip()
    if not text:
        return ""
    return ": " + text[:ERROR_SHOW]


def _reason(error, secrets):
    try:
        raw, truncated = _read_reply(error, secrets)
    except (OSError, http.client.HTTPException):
        return ""
    content_type = error.headers.get("Content-Type", "") if error.headers else ""
    return _error_text(raw, content_type, secrets, truncated)


def _tls_context(path):
    try:
        info = os.stat(path)
    except OSError as error:
        raise Unavailable(f"cannot read the CA file: {error.strerror}") from None
    key = (path, info.st_size, info.st_mtime_ns)
    cached = _tls_cache.get(path)
    if cached and cached[0] == key:
        return cached[1]
    try:
        # Hostname and certificate checks stay on. A custom file replaces the system CAs.
        context = ssl.create_default_context(cafile=path)
    except (OSError, ssl.SSLError):
        raise Unavailable("cannot load the CA file") from None
    _tls_cache[path] = (key, context)
    return context


def _open(request, backend):
    ca_file = getattr(backend, "ca_file", None)
    if ca_file and urlsplit(backend.url).scheme == "https":
        opener = urllib.request.build_opener(_NoRedirects, urllib.request.HTTPSHandler(context=_tls_context(ca_file)))
        return opener.open(request, timeout=TIMEOUT_SECONDS)
    return _opener.open(request, timeout=TIMEOUT_SECONDS)


def _prepare(backend, body):
    encoding = getattr(backend, "encoding", "json")
    compression = getattr(backend, "compression", "none")
    content_type = "application/json"
    if encoding == "protobuf":
        try:
            payload = json.loads(body)
            if "resourceSpans" in payload:
                body = otlp_proto.traces(body)
            elif "resourceMetrics" in payload:
                body = otlp_proto.metrics(body)
            else:
                raise ValueError("not an OTLP request")
        except (ValueError, TypeError, KeyError) as error:
            raise Refused(f"cannot encode protobuf: {error}") from None
        content_type = "application/x-protobuf"
    elif encoding != "json":
        raise Unavailable(f"unknown encoding {encoding}")
    if compression == "gzip":
        # Level 6 and a fixed mtime keep probes and retries identical.
        body = gzip.compress(body, compresslevel=6, mtime=0)
    elif compression != "none":
        raise Unavailable(f"unknown compression {compression}")
    return body, content_type, compression


def _safe_warning(text, secrets):
    """Redact a backend warning and keep it short enough to log."""
    if not text:
        return None
    # Redacted before _plain, for the same reason as in _shown.
    redacted = _redact(text, secrets)
    if redacted:
        return _plain(redacted)[:ERROR_SHOW]
    # A short secret hides the server's words, not that data was rejected.
    head, sep, _ = _plain(text).partition(" rejected")
    if sep and head.isdigit():
        return f"{head} rejected"
    return None


def _success(answer, content_type):
    if _protobuf(content_type):
        try:
            partial = wire.fields(wire.message(wire.fields(answer), 1))
            rejected = wire.whole(partial, 1)
            message = wire.message(partial, 2).decode("utf-8", "replace")
        except ValueError:
            return None
        if rejected:
            return f"{rejected} rejected: {message}"
        return message or None
    if answer.lstrip()[:1] == b"<":
        # Something else lives at this address, and it did not keep the data.
        raise Unavailable("answered with a web page", 404)
    try:
        partial = json.loads(answer or b"{}").get("partialSuccess") or {}
        rejected = int(partial.get("rejectedSpans") or partial.get("rejectedDataPoints") or 0)
        message = partial.get("errorMessage") or ""
        if rejected:
            return f"{rejected} rejected: {message}"
        return message or None
    except (ValueError, TypeError, AttributeError):
        return None


def post(backend, body):
    """Send one request. Return a warning from the backend, or None."""
    secrets = _secrets(backend)
    body, content_type, compression = _prepare(backend, body)
    headers = {}
    for name, value in getattr(backend, "headers", ()) or ():
        headers[name] = value
    headers["Content-Type"] = content_type
    headers["User-Agent"] = f"stintd/{__version__}"
    if compression == "gzip":
        headers["Content-Encoding"] = "gzip"
    if backend.authorization:
        headers["Authorization"] = backend.authorization
    request = urllib.request.Request(backend.url, data=body, headers=headers)
    try:
        with _open(request, backend) as response:
            answer, _ = _read_reply(response, secrets, minimum=65536)
            reply_type = response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as error:
        with error:
            reason = _shown_status(str(error.reason or ""), secrets, backend.authorization)
            message = f"HTTP {error.code} {reason}{_reason(error, secrets)}"
        # These say the data itself is bad. Anything else, such as a wrong
        # address or password, can be fixed, so the data is kept.
        if error.code == 413:
            raise TooLarge(message, error.code) from None
        if error.code in (400, 422):
            raise Refused(message, error.code) from None
        raise Unavailable(message, error.code) from None
    except ValueError:
        # http.client puts a damaged header value in this error. Do not repeat it.
        raise Unavailable("a saved header or password is not valid") from None
    except (OSError, http.client.HTTPException) as error:
        # These errors repeat the status line, or its first word. RemoteDisconnected, a
        # subclass of BadStatusLine for a closed connection, does not.
        if type(error) in (http.client.BadStatusLine, http.client.UnknownProtocol):
            shown = _shown_status(str(error), secrets, backend.authorization)
            raise Unavailable(shown or type(error).__name__) from None
        raise Unavailable(str(getattr(error, "reason", error)) or type(error).__name__) from None
    return _safe_warning(_success(answer, reply_type), secrets)


def wait_ns(attempts):
    """How long to wait after a failure: longer each time, and never in step."""
    seconds = min(LONGEST_WAIT_SECONDS, FIRST_WAIT_SECONDS * 2 ** min(attempts, 10))
    return int(seconds * random.uniform(0.5, 1) * 1_000_000_000)


def send_traces(store, backend, clock=time.time_ns, stop=None):
    """Send everything that is due. Return a list of problems."""
    problems = []
    accepted = traces_key(backend)
    while waiting := store.next_trace(clock()):
        if stop is not None and stop():
            break
        row_id, body, spans, attempts = waiting
        try:
            warning = post(backend, body)
        except Refused as error:
            if isinstance(error, TooLarge) and store.trace_too_large(row_id, body):
                continue
            # Until this address and format have worked, a 400 may be a setting,
            # not bad data. Keep the batch and try again later.
            if error.status in (400, 422) and not store.traces_accepted(accepted):
                store.trace_failed(row_id, clock() + wait_ns(attempts))
                problems.append(f"traces: will retry: {error}")
                break
            store.trace_refused(row_id, spans)
            problems.append(f"traces: dropped {spans} spans: {error}")
        except Unavailable as error:
            store.trace_failed(row_id, clock() + wait_ns(attempts))
            problems.append(f"traces: will retry: {error}")
            # The rest would fail in the same way.
            break
        else:
            store.trace_sent(row_id, clock(), accepted)
            if warning:
                problems.append(f"traces: {warning}")
    return problems


def send_metrics(store, backend, clock=time.time_ns, stop=None):
    """Send the running totals. A failure needs no queue: the next total covers it."""
    counters = store.counters()
    if not counters:
        return []
    if stop is not None and stop():
        return []
    try:
        try:
            warning = post(backend, otlp.metrics(counters, store.host, clock(), store.metrics_sent_ns(), attributes=store.attributes))
        except Refused:
            if all(c.sent or c.value == 0 for c in counters):
                raise
            # An earlier request may have arrived although its answer was lost. The zeros
            # of new counters are then too old, and would be refused for ever.
            if stop is not None and stop():
                return []
            warning = post(backend, otlp.metrics(counters, store.host, clock(), zeros=False, attributes=store.attributes))
    except (Refused, Unavailable) as error:
        return [f"metrics: will retry: {error}"]
    store.counters_sent(counters, clock())
    return [f"metrics: {warning}"] if warning else []
