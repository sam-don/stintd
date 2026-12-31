"""Made-up OTLP requests, as JSON and as protobuf."""

import json

from stintd import otlp_proto
from stintd.otlp_proto import _any_value, _double, _fixed64, _len, _resource, _scope, _string, _varint_field

SECOND = 1_000_000_000
# 2026-01-02T12:00:00Z
NOON = 1_767_355_200 * SECOND


def value(item):
    if isinstance(item, bool):
        return {"boolValue": item}
    if isinstance(item, int):
        return {"intValue": str(item)}
    if isinstance(item, float):
        return {"doubleValue": item}
    if isinstance(item, (list, tuple)):
        return {"arrayValue": {"values": [value(i) for i in item]}}
    return {"stringValue": item}


def pairs(items):
    return [{"key": key, "value": value(item)} for key, item in items.items() if item is not None]


def trace_id(number):
    return f"{number:032x}"


def span(number, parent=None, trace=1, name="span", start=0, end=1, failed=False, **attributes):
    """`start` and `end` are seconds after NOON. Attribute names have __ for a dot."""
    made = {
        "traceId": trace_id(trace), "spanId": f"{number:016x}", "name": name, "kind": 1,
        "startTimeUnixNano": str(NOON + start * SECOND), "endTimeUnixNano": str(NOON + end * SECOND),
        "attributes": pairs({key.replace("__", "."): item for key, item in attributes.items()}),
        "status": {"code": 2} if failed else {},
    }
    if parent is not None:
        made["parentSpanId"] = f"{parent:016x}"
    return made


def chat(number, parent=None, model="gpt-made-up", tokens=(100, 20), **more):
    given, answered = tokens or (None, None)
    return span(number, parent, name=f"chat {model}", **{
        "gen_ai__operation__name": "chat", "gen_ai__request__model": model,
        "gen_ai__usage__input_tokens": given, "gen_ai__usage__output_tokens": answered, **more,
    })


def agent(number, parent=None, session="talk-1", **more):
    return span(number, parent, name="invoke_agent", **{
        "gen_ai__operation__name": "invoke_agent", "gen_ai__conversation__id": session, **more})


def tool(number, parent=None, name="search", **more):
    return span(number, parent, name=f"execute_tool {name}", **{
        "gen_ai__operation__name": "execute_tool", "gen_ai__tool__name": name, **more})


def traces(*spans, service="my-agent", scope="made-up"):
    return {"resourceSpans": [{
        "resource": {"attributes": pairs({"service.name": service})},
        "scopeSpans": [{"scope": {"name": scope}, "spans": list(spans)}],
    }]}


def log(name, at=0, body=None, **attributes):
    return {
        "timeUnixNano": str(NOON + at * SECOND), "body": {"stringValue": body or name},
        "attributes": pairs({"event.name": name, **{k.replace("__", "."): v for k, v in attributes.items()}}),
    }


def logs(*records, service="my-agent"):
    return {"resourceLogs": [{
        "resource": {"attributes": pairs({"service.name": service})},
        "scopeLogs": [{"scope": {"name": "made-up"}, "logRecords": list(records)}],
    }]}


def histogram(name, total, count=1, start=0, end=60, temporality=1, **attributes):
    return {"name": name, "histogram": {"aggregationTemporality": temporality, "dataPoints": [{
        "startTimeUnixNano": str(NOON + start * SECOND), "timeUnixNano": str(NOON + end * SECOND),
        "count": str(count), "sum": float(total),
        "attributes": pairs({k.replace("__", "."): v for k, v in attributes.items()}),
    }]}}


def metrics(*items, service="my-agent"):
    return {"resourceMetrics": [{
        "resource": {"attributes": pairs({"service.name": service})},
        "scopeMetrics": [{"scope": {"name": "made-up"}, "metrics": list(items)}],
    }]}


def to_json(payload):
    return json.dumps(payload).encode()


def _attributes(number, items):
    return b"".join(_len(number, _string(1, p["key"]) + _len(2, _any_value(p["value"]))) for p in items)


def _log(item):
    return (_fixed64(1, item["timeUnixNano"]) + _len(5, _any_value(item["body"])) + _attributes(6, item["attributes"])
            + (_string(12, item["eventName"]) if "eventName" in item else b""))


def _histogram(item):
    points = b"".join(
        _len(1, _fixed64(2, p["startTimeUnixNano"]) + _fixed64(3, p["timeUnixNano"]) + _fixed64(4, p["count"])
             + _double(5, p["sum"]) + _attributes(9, p["attributes"]))
        for p in item["histogram"]["dataPoints"]
    )
    return _string(1, item["name"]) + _len(9, points + _varint_field(2, item["histogram"]["aggregationTemporality"]))


def to_protobuf(payload):
    if "resourceSpans" in payload:
        return otlp_proto.traces(json.dumps(payload))
    kind, scopes, items, encode = (
        ("resourceLogs", "scopeLogs", "logRecords", _log) if "resourceLogs" in payload
        else ("resourceMetrics", "scopeMetrics", "metrics", _histogram)
    )
    return b"".join(
        _len(1, _len(1, _resource(group["resource"])) + b"".join(
            _len(2, _len(1, _scope(scope["scope"])) + b"".join(_len(2, encode(item)) for item in scope[items]))
            for scope in group[scopes]
        ))
        for group in payload[kind]
    )
