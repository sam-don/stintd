"""Turn events and counters into OTLP/HTTP JSON.

This is the only module that knows OpenTelemetry names. They follow
https://github.com/open-telemetry/semantic-conventions-genai at 984cd33.

Content stays off unless a content mode is given, and secrets are always masked
before anything is serialized.
"""

import hashlib
import json

from stintd import __version__
from stintd.events import DEFAULT_CONTENT, filter_content
from stintd.mask import MAX_TITLE_CHARS, prepare, prepare_data

SCOPE = {"name": "stintd", "version": __version__}
# The attributes that hold content.
MESSAGE_CONTENT = ("stintd.session.title", "gen_ai.input.messages", "gen_ai.output.messages")
TOOL_CONTENT = ("gen_ai.tool.call.arguments", "gen_ai.tool.call.result")
PROVIDERS = {"claude": "anthropic", "antigravity": "gcp.gen_ai", "grok": "x_ai"}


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


def span(event, content=DEFAULT_CONTENT):
    """One span. Its ids depend only on the event, so sending twice is harmless."""
    event = filter_content(event, content)
    agent, session = event.agent, event.session_id
    turn_id = event.id if event.type == "turn" else event.turn_id
    turn_span = _id(16, agent, "turn", turn_id) if turn_id else None
    common = {
        "gen_ai.provider.name": PROVIDERS.get(agent),
        "gen_ai.conversation.id": session,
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
            "stintd.turn.origin": event.origin,
            "stintd.turn.outcome": event.outcome,
            "stintd.session.title": prepare(event.title, MAX_TITLE_CHARS),
            "gen_ai.input.messages": _messages(role, event.prompt),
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
            "gen_ai.provider.name": event.provider or PROVIDERS.get(agent),
            "stintd.client": event.client,
            "gen_ai.request.model": event.model,
            "gen_ai.response.id": event.id,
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
            "gen_ai.tool.call.id": event.id,
            "stintd.turn.id": turn_id,
            "gen_ai.tool.call.arguments": prepare_data(event.input),
            "gen_ai.tool.call.result": prepare_data(event.output),
        }
    if failed:
        attributes["error.type"] = "_OTHER"
    result = {
        "traceId": _id(32, agent, "trace", turn_id or session),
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
    banned = {"full": (), "no_tool_content": TOOL_CONTENT, "metadata_only": MESSAGE_CONTENT + TOOL_CONTENT}[mode]
    if not any(name.encode() in body for name in banned):
        return body
    payload = json.loads(body)
    for resource in payload["resourceSpans"]:
        for scope in resource["scopeSpans"]:
            for item in scope["spans"]:
                item["attributes"] = [a for a in item["attributes"] if a["key"] not in banned]
    return _encode(payload)


def _trace_request(resource, scope, spans):
    """A request with spans that are already encoded."""
    return (b'{"resourceSpans":[{"resource":' + _encode(resource) + b',"scopeSpans":[{"scope":' + _encode(scope)
            + b',"spans":[' + b",".join(spans) + b"]}]}]}")


def reidentify(body, host, attributes=None):
    """The same trace request with a new host and resource attributes. `service.name` stays."""
    payload = json.loads(body)
    for resource in payload["resourceSpans"]:
        current = {item["key"]: item["value"] for item in resource["resource"]["attributes"]}
        service = current.get("service.name", {}).get("stringValue")
        resource["resource"] = _resource(service, host, attributes)
    return _encode(payload)


def traces(events, host, content=DEFAULT_CONTENT, max_spans=None, max_bytes=None, attributes=None):
    """OTLP trace requests for events from one agent, as (body, number of spans) pairs.

    A single span over `max_bytes` still gets a request of its own.
    """
    resource = _resource(events[0].agent, host, attributes)
    spans, size = [], 0
    for event in events:
        encoded = _encode(span(event, content))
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

        if zeros and not counter.sent and zero < now_ns:
            # Without a zero first, Prometheus cannot see the first increase.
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
