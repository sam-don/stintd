"""Turn events and counters into OTLP/HTTP JSON.

This is the only module that knows OpenTelemetry names. They follow
https://github.com/open-telemetry/semantic-conventions-genai at 984cd33.

Prompts, replies, and tool data are never sent. Exporting them needs secret
masking first, which does not exist yet.
"""

import hashlib
import json

from stintd import __version__

SCOPE = {"name": "stintd", "version": __version__}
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


def span(event):
    """One span. Its ids depend only on the event, so sending twice is harmless."""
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
        attributes = {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": agent,
            **common,
            "stintd.turn.id": event.id,
            "stintd.client": event.client,
            "stintd.turn.origin": event.origin,
            "stintd.turn.outcome": event.outcome,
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


def _resource(service, host):
    return {"attributes": _attributes({"service.name": service, "service.instance.id": host, "host.name": host})}


def _encode(payload):
    # ASCII only, because a transcript can hold half a character pair that UTF-8
    # cannot carry.
    return json.dumps(payload, separators=(",", ":")).encode("ascii")


def traces(events, host):
    """An OTLP trace request for events from one agent."""
    return _encode({
        "resourceSpans": [{
            "resource": _resource(events[0].agent, host),
            "scopeSpans": [{"scope": SCOPE, "spans": [span(e) for e in events]}],
        }]
    })


def metrics(counters, host, now_ns, sent_ns=0, zeros=True):
    """An OTLP metrics request with the running total of every counter.

    `sent_ns` is when metrics were last sent. Prometheus refuses a whole request if any
    of it is older than that.
    """
    by_name = {}
    for counter in counters:
        start, zero = str(counter.start_ns), max(counter.start_ns, sent_ns + 1_000_000)
        attributes = _attributes({**counter.labels, "host": host})
        points = by_name.setdefault(counter.name, [])

        def point(when, value):
            number = {"asDouble": value / 1e9} if counter.name == "stintd.cost.usd" else {"asInt": str(value)}
            points.append({"attributes": attributes, "startTimeUnixNano": start, "timeUnixNano": when, **number})

        if zeros and not counter.sent and zero < now_ns:
            # Without a zero first, Prometheus cannot see the first increase.
            point(str(zero), 0)
        point(str(now_ns), counter.value)
    return _encode({
        "resourceMetrics": [{
            "resource": _resource("stintd", host),
            "scopeMetrics": [{
                "scope": SCOPE,
                "metrics": [
                    {"name": name, "sum": {"aggregationTemporality": 2, "isMonotonic": True, "dataPoints": points}}
                    for name, points in sorted(by_name.items())
                ],
            }],
        }]
    })
