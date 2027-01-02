"""Turn events and counters into OTLP/HTTP JSON.

This module and otlp_rows.py are the only ones that know OpenTelemetry names. They follow
https://github.com/open-telemetry/semantic-conventions-genai at 984cd33.

Content stays off unless a content mode is given, and secrets are always masked
before anything is serialized.
"""

import hashlib
import json
import os
from pathlib import Path

from stintd import __version__
from stintd.events import DEFAULT_CONTENT, filter_content
from stintd.mask import MAX_TITLE_CHARS, mask, prepare, prepare_data

SCOPE = {"name": "stintd", "version": __version__}
# The attributes that hold content.
MESSAGE_CONTENT = ("stintd.session.title", "gen_ai.input.messages", "gen_ai.output.messages")
TOOL_CONTENT = ("gen_ai.tool.call.arguments", "gen_ai.tool.call.result")
# Grok Build and Codex are not here, because they also run models of other makers.
PROVIDERS = {"claude": "anthropic", "antigravity": "gcp.gen_ai", "gemini-cli": "gcp.gen_ai"}
PROJECT_MODES = ("none", "folder", "full")
DEFAULT_PROJECT = "none"
PROJECT_NAME = "stintd.project.name"
PROJECT_PATH = "stintd.project.path"
# Attributes a project mode no longer allows.
PROJECT_BANNED = {
    "full": (),
    "folder": (PROJECT_PATH,),
    "none": (PROJECT_PATH, PROJECT_NAME),
}
CONTENT_BANNED = {
    "full": (),
    "no_tool_content": TOOL_CONTENT,
    "metadata_only": MESSAGE_CONTENT + TOOL_CONTENT,
}


def _id(length, *parts):
    return hashlib.sha256("\n".join(parts).encode("utf-8", "surrogatepass")).hexdigest()[:length]


def _value(value):
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, list):
        return {"arrayValue": {"values": [_value(v) for v in value]}}
    return {"stringValue": value}


def _attributes(pairs):
    return [{"key": k, "value": _value(v)} for k, v in pairs.items() if v is not None]


def _messages(role, text):
    """One OTel GenAI message array, as a JSON string, or None."""
    safe = prepare(text)
    if not safe:
        return None
    return json.dumps(
        [{"role": role, "parts": [{"type": "text", "content": safe}]}],
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _home(home=None):
    if home is not None:
        return str(home)
    return str(Path(os.environ.get("HOME") or Path.home()))


def home_roots(home=None):
    """HOME and its resolved path, both normalised, so a symlink still matches."""
    raw = _home(home)
    roots = {os.path.normpath(raw)}
    try:
        roots.add(os.path.normpath(os.path.realpath(raw)))
    except OSError:
        pass
    return roots


def project_name(path, home=None, homes=None):
    """The folder name to export, `~` for the home folder, or None when there is none."""
    if not path:
        return None
    normalised = os.path.normpath(path)
    if normalised == "/":
        return None
    roots = home_roots(home) if homes is None else homes
    if normalised in roots:
        return "~"
    return Path(normalised).name or None


def project_attributes(path, mode, home=None, homes=None):
    """Project attributes allowed by `mode`. Unknown paths stay unknown."""
    if mode not in PROJECT_MODES:
        raise ValueError(f"project-path must be one of {', '.join(PROJECT_MODES)}")
    if mode == DEFAULT_PROJECT or not path:
        return {}
    found = {}
    name = project_name(path, home, homes)
    if name is not None:
        found[PROJECT_NAME] = mask(name)
    if mode == "full":
        found[PROJECT_PATH] = mask(path)
    return found


def _provider(agent, model):
    """Who serves the model of a call, or None when that is not known."""
    if agent == "grok":
        return "x_ai" if (model or "").startswith("grok-") else None
    return PROVIDERS.get(agent)


def _own_id(event):
    """The id that the agent itself knows a call by, or None when stintd made it up."""
    if event.id.startswith("otlp:"):
        return None
    if event.agent == "codex":
        # stintd puts the thread or turn before it, because not every provider gives unique ones. See codex.py.
        _, mark, own = event.id.partition(":" if event.type == "model_call" else "/")
        return own.partition("#")[0] or None if mark else None
    if event.agent == "copilot-cli":
        # A turn goes before the id of a tool call, and stintd makes that of a model call. See copilot.py.
        return event.id.partition("/")[2].partition("#")[0] or None if event.type == "tool_call" else None
    if event.agent == "gemini-cli" and event.type == "tool_call":
        # The answer that asked for it comes first. See gemini_cli.py.
        _, mark, own = event.id.partition("/")
        return event.id if not mark else None if own.startswith("#") else own
    return event.id


def span(event, content=DEFAULT_CONTENT, project_path=DEFAULT_PROJECT, home=None, homes=None):
    """One span. Its ids depend only on the event, so sending twice is harmless."""
    event = filter_content(event, content)
    agent, session = event.agent, event.session_id
    turn_id = event.id if event.type == "turn" else event.turn_id
    turn_span = _id(16, agent, "turn", turn_id) if turn_id else None
    common = {
        "gen_ai.provider.name": PROVIDERS.get(agent),
        # Ids that stintd made for what it received are not the agent's own.
        "gen_ai.conversation.id": None if session.startswith("otlp:") else session,
    }
    if event.type == "turn":
        span_id, parent = turn_span, None
        name, kind, failed = f"invoke_agent {agent}", 1, event.outcome == "error"
        role = "system" if event.origin == "system" else "user"
        attributes = {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": agent,
            **common,
            "stintd.turn.id": event.id,
            "stintd.client": event.client,
            "stintd.orchestrator": event.orchestrator,
            "stintd.turn.origin": event.origin,
            "stintd.turn.outcome": event.outcome,
            "stintd.session.title": prepare(event.title, MAX_TITLE_CHARS),
            "gen_ai.input.messages": _messages(role, event.prompt),
            **project_attributes(event.project, project_path, home, homes),
        }
    elif event.type == "model_call":
        span_id = _id(16, agent, "model_call", event.id)
        parent = _id(16, agent, "tool_call", event.parent_tool_id) if event.parent_tool_id else turn_span
        name, kind, failed = f"chat {event.model}" if event.model else "chat", 3, event.error
        tokens = event.tokens
        usage = {} if tokens is None else {
            "gen_ai.usage.input_tokens": tokens.prompt,
            "gen_ai.usage.output_tokens": tokens.output,
            "gen_ai.usage.cache_read.input_tokens": tokens.cache_read,
            "gen_ai.usage.cache_write.input_tokens": tokens.cache_write_5m + tokens.cache_write_1h,
            "gen_ai.usage.reasoning.output_tokens": tokens.reasoning,
        }
        attributes = {
            "gen_ai.operation.name": "chat",
            **common,
            "gen_ai.provider.name": event.provider or _provider(agent, event.model),
            "stintd.client": event.client,
            "stintd.orchestrator": event.orchestrator,
            "gen_ai.request.model": event.model,
            "gen_ai.response.id": _own_id(event),
            "gen_ai.response.finish_reasons": [event.stop_reason] if event.stop_reason else None,
            **usage,
            # No standard name exists for cost yet.
            "stintd.cost.usd": None if event.cost_nano_usd is None else event.cost_nano_usd / 1e9,
            "stintd.model_calls": event.calls,
            "stintd.turn.id": turn_id,
            "stintd.subagent.id": event.subagent_id,
            "gen_ai.agent.name": event.subagent_name or agent,
            "gen_ai.output.messages": _messages("assistant", event.output),
        }
    else:
        span_id = _id(16, agent, "tool_call", event.id)
        parent = _id(16, agent, "model_call", event.model_call_id) if event.model_call_id else turn_span
        name, kind, failed = f"execute_tool {event.name}", 1, event.error
        attributes = {
            "gen_ai.operation.name": "execute_tool",
            **common,
            "gen_ai.tool.name": event.name,
            "gen_ai.tool.call.id": _own_id(event),
            "stintd.turn.id": turn_id,
            "gen_ai.tool.call.arguments": prepare_data(event.input),
            "gen_ai.tool.call.result": prepare_data(event.output),
        }
    if failed:
        attributes["error.type"] = "_OTHER"
    result = {
        # Metrics have no session, and one trace for all of them would never end.
        "traceId": _id(32, agent, "trace", turn_id or (event.id if session == "otlp:unknown" else session)),
        "spanId": span_id,
        "name": name,
        "kind": kind,
        "startTimeUnixNano": str(event.start_ns),
        "endTimeUnixNano": str(event.end_ns),
        "attributes": _attributes(attributes),
        "status": {"code": 2} if failed else {},
    }
    if parent:
        result["parentSpanId"] = parent
    return result


def _resource(service, host, attributes=None):
    pairs = {"service.name": service, "service.instance.id": host, "host.name": host}
    pairs.update(attributes or {})
    return {"attributes": _attributes(pairs)}


def _encode(payload):
    # ASCII only, because a transcript can hold half a character pair that UTF-8
    # cannot carry.
    return json.dumps(payload, separators=(",", ":")).encode("ascii")


def limit_content(body, mode):
    """An encoded trace request without the content that `mode` does not allow."""
    return limit(body, mode, "full")


def limit(body, content, project):
    """An encoded trace request without content or project attributes the modes forbid."""
    banned = CONTENT_BANNED[content] + PROJECT_BANNED[project]
    if not any(name.encode() in body for name in banned):
        return body
    payload = json.loads(body)
    _strip(payload, banned)
    return _encode(payload)


def _strip(payload, banned):
    banned = set(banned)
    for resource in payload["resourceSpans"]:
        for scope in resource["scopeSpans"]:
            for item in scope["spans"]:
                item["attributes"] = [a for a in item["attributes"] if a["key"] not in banned]


def rewrite(body, content, project, host=None, attributes=None):
    """Queued JSON with identity updated and disallowed content and project removed."""
    banned = CONTENT_BANNED[content] + PROJECT_BANNED[project]
    needs_limit = any(name.encode() in body for name in banned)
    if host is None and not needs_limit:
        return body
    payload = json.loads(body)
    if host is not None:
        for resource in payload["resourceSpans"]:
            current = {item["key"]: item["value"] for item in resource["resource"]["attributes"]}
            service = current.get("service.name", {}).get("stringValue")
            resource["resource"] = _resource(service, host, attributes)
    if needs_limit:
        _strip(payload, banned)
    return _encode(payload)


def _trace_request(resource, scope, spans):
    """A request with spans that are already encoded."""
    return (b'{"resourceSpans":[{"resource":' + _encode(resource) + b',"scopeSpans":[{"scope":' + _encode(scope)
            + b',"spans":[' + b",".join(spans) + b"]}]}]}")


def traces(events, host, content=DEFAULT_CONTENT, max_spans=None, max_bytes=None, attributes=None,
           project_path=DEFAULT_PROJECT, home=None):
    """OTLP trace requests for events from one agent, as (body, number of spans) pairs.

    A single span over `max_bytes` still gets a request of its own.
    """
    resource = _resource(events[0].agent, host, attributes)
    homes = home_roots(home) if project_path != DEFAULT_PROJECT else None
    spans, size = [], 0
    for event in events:
        encoded = _encode(span(event, content, project_path, home, homes))
        if spans and (len(spans) == max_spans or (max_bytes and size + len(encoded) > max_bytes)):
            yield _trace_request(resource, SCOPE, spans), len(spans)
            spans, size = [], 0
        spans.append(encoded)
        size += len(encoded) + 1
    yield _trace_request(resource, SCOPE, spans), len(spans)


def smaller(body):
    """Requests to send instead of one that was too large, like traces(). Empty if there is no way."""
    group = json.loads(body)["resourceSpans"][0]
    scope = group["scopeSpans"][0]
    spans = [_encode(s) for s in scope["spans"]]
    if len(spans) == 1:
        limited = limit_content(body, DEFAULT_CONTENT)
        return [(limited, 1)] if limited != body else []
    half = len(spans) // 2
    return [(_trace_request(group["resource"], scope["scope"], part), len(part)) for part in (spans[:half], spans[half:])]


def metrics(counters, host, now_ns, sent_ns=0, zeros=True, attributes=None):
    """An OTLP metrics request with the running total of every counter.

    `sent_ns` is when metrics were last sent. Prometheus refuses a whole request if any
    of it is older than that.
    """
    by_name = {}
    for counter in counters:
        start, zero = str(counter.start_ns), max(counter.start_ns, sent_ns + 1_000_000)
        labels = _attributes({**counter.labels, "host": host})
        points = by_name.setdefault(counter.name, [])

        def point(when, value):
            number = {"asDouble": value / 1e9} if counter.name == "stintd.cost.usd" else {"asInt": str(value)}
            points.append({"attributes": labels, "startTimeUnixNano": start, "timeUnixNano": when, **number})

        if zeros and not counter.sent and zero < now_ns and counter.value:
            # Without a zero first, Prometheus cannot see the first increase.
            # A counter that is already zero does not need a second zero point.
            point(str(zero), 0)
        point(str(now_ns), counter.value)
    return _encode({
        "resourceMetrics": [{
            "resource": _resource("stintd", host, attributes),
            "scopeMetrics": [{
                "scope": SCOPE,
                "metrics": [
                    {"name": name, "sum": {"aggregationTemporality": 2, "isMonotonic": True, "dataPoints": points}}
                    for name, points in sorted(by_name.items())
                ],
            }],
        }]
    })
