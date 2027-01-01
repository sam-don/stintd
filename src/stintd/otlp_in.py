"""Read OTLP requests, as protobuf or JSON, into plain records.

Field numbers come from https://github.com/open-telemetry/opentelemetry-proto at v1.12.0,
like those in otlp_proto.py. Only what stintd uses is read. Unknown fields are skipped, as
the protocol asks, and anything damaged is a ValueError.
"""

import json
import math
import re
import struct
from dataclasses import dataclass, field

from stintd.wire import fields

# Values inside values. Message content that is sent as structured data needs a few levels.
MAX_DEPTH = 16
DELTA = 1
_TRACE, _SPAN = 32, 16
_HEX = re.compile("[0-9a-fA-F]+")


@dataclass
class Record:
    """What spans, log records, and data points have in common."""

    resource: dict
    scope: str
    attributes: dict = field(default_factory=dict)
    name: str = ""
    start_ns: int = 0
    end_ns: int = 0


@dataclass
class Span(Record):
    trace_id: str = ""
    span_id: str = ""
    parent_id: str | None = None
    failed: bool = False


@dataclass
class Log(Record):
    trace_id: str = ""
    body: str | None = None


@dataclass
class Point(Record):
    """One data point of a histogram."""

    delta: bool = False
    count: int = 0
    # None when the sender left it out.
    sum: float | None = None


def decode(signal, body, is_json):
    """The records in a request body. `signal` is traces, logs, or metrics."""
    try:
        return _decode(signal, body, is_json)
    except OverflowError:
        raise ValueError("a number is too large") from None


def _decode(signal, body, is_json):
    if not is_json:
        return _PROTOBUF[signal](body)
    try:
        payload = json.loads(body, parse_constant=_refuse_constant)
    except RecursionError:
        raise ValueError("the JSON is nested too deeply") from None
    except UnicodeDecodeError:
        raise ValueError("the JSON is not UTF-8") from None
    except ValueError:
        raise ValueError("the JSON is not valid") from None
    return _JSON[signal](_object(payload))


def _refuse_constant(name):
    raise ValueError(f"{name} is not JSON")


def _identity(value, size):
    """A trace or span id as lower-case hex, or "" when it is missing or all zero."""
    if not value:
        return ""
    if not isinstance(value, str) or len(value) != size or not _HEX.fullmatch(value):
        raise ValueError(f"a trace or span id is not {size} hex characters")
    return value.lower() if value.strip("0") else ""


# JSON


def _object(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def _list(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("expected a JSON list")
    return value


def _text(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("expected text")
    return value


def _whole(value):
    """A 64-bit number, which JSON holds as text or as a number."""
    if value is None or value == "":
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("expected a whole number")
    if isinstance(value, str) and len(value) > 20:
        raise ValueError("a number is too large")
    number = int(value)
    if not -(1 << 63) <= number < 1 << 64:
        raise ValueError("a number is too large")
    return number


def _json_value(value, depth=0):
    if depth > MAX_DEPTH:
        raise ValueError("a value is nested too deeply")
    value = _object(value)
    if "stringValue" in value:
        return _text(value["stringValue"])
    if "boolValue" in value:
        return value["boolValue"] is True
    if "intValue" in value:
        return _whole(value["intValue"])
    if "doubleValue" in value:
        number = value["doubleValue"]
        return float(number) if type(number) in (int, float) else None
    if "arrayValue" in value:
        return [_json_value(item, depth + 1) for item in _list(_object(value["arrayValue"]).get("values"))]
    if "kvlistValue" in value:
        return _json_attributes(_object(value["kvlistValue"]).get("values"), depth + 1)
    return None


def _json_attributes(items, depth=0):
    return {_text(pair.get("key")): _json_value(pair.get("value"), depth) for pair in map(_object, _list(items))}


def _json_groups(payload, resources, scopes, items):
    """Every item with its resource attributes and the name of its scope."""
    for group in map(_object, _list(payload.get(resources))):
        resource = _json_attributes(_object(group.get("resource")).get("attributes"))
        for scoped in map(_object, _list(group.get(scopes))):
            scope = _text(_object(scoped.get("scope")).get("name"))
            for item in map(_object, _list(scoped.get(items))):
                yield resource, scope, item


def _json_traces(payload):
    return [
        Span(
            resource, scope, _json_attributes(item.get("attributes")), _text(item.get("name")),
            _whole(item.get("startTimeUnixNano")), _whole(item.get("endTimeUnixNano")),
            _identity(item.get("traceId"), _TRACE), _identity(item.get("spanId"), _SPAN),
            _identity(item.get("parentSpanId"), _SPAN) or None,
            _object(item.get("status")).get("code") in (2, "STATUS_CODE_ERROR"),
        )
        for resource, scope, item in _json_groups(payload, "resourceSpans", "scopeSpans", "spans")
    ]


def _json_logs(payload):
    records = []
    for resource, scope, item in _json_groups(payload, "resourceLogs", "scopeLogs", "logRecords"):
        body = _json_value(item.get("body"))
        at = _whole(item.get("timeUnixNano")) or _whole(item.get("observedTimeUnixNano"))
        records.append(Log(
            resource, scope, _json_attributes(item.get("attributes")), _text(item.get("eventName")), at, at,
            _identity(item.get("traceId"), _TRACE), body if isinstance(body, str) else None,
        ))
    return records


def _json_metrics(payload):
    points = []
    for resource, scope, item in _json_groups(payload, "resourceMetrics", "scopeMetrics", "metrics"):
        histogram = _object(item.get("histogram") or item.get("exponentialHistogram"))
        delta = histogram.get("aggregationTemporality") in (DELTA, "AGGREGATION_TEMPORALITY_DELTA")
        for point in map(_object, _list(histogram.get("dataPoints"))):
            total = point.get("sum")
            points.append(Point(
                resource, scope, _json_attributes(point.get("attributes")), _text(item.get("name")),
                _whole(point.get("startTimeUnixNano")), _whole(point.get("timeUnixNano")),
                delta, _whole(point.get("count")), float(total) if type(total) in (int, float) else None,
            ))
    return points


# Protobuf


def _parts(found, number):
    """Every value of a field that holds bytes."""
    values = found.get(number, [])
    if any(not isinstance(value, bytes) for value in values):
        raise ValueError("damaged protobuf data")
    return values


def _part(found, number):
    return (_parts(found, number) or [b""])[-1]


def _string(data):
    return data.decode("utf-8", "replace")


def _varint(found, number):
    value = found.get(number, [0])[-1]
    if not isinstance(value, int):
        raise ValueError("damaged protobuf data")
    return value


def _fixed(found, number):
    data = _part(found, number)
    if len(data) not in (0, 8):
        raise ValueError("damaged protobuf data")
    return int.from_bytes(data, "little")


def _double(found, number):
    data = _part(found, number)
    if len(data) != 8:
        raise ValueError("damaged protobuf data")
    return struct.unpack("<d", data)[0]


def _value(data, depth=0):
    if depth > MAX_DEPTH:
        raise ValueError("a value is nested too deeply")
    found = fields(data)
    if 1 in found:
        return _string(_part(found, 1))
    if 2 in found:
        return bool(_varint(found, 2))
    if 3 in found:
        number = _varint(found, 3) & (1 << 64) - 1
        return number - (1 << 64) if number >> 63 else number
    if 4 in found:
        return _double(found, 4)
    if 5 in found:
        return [_value(item, depth + 1) for item in _parts(fields(_part(found, 5)), 1)]
    if 6 in found:
        return _attributes(_parts(fields(_part(found, 6)), 1), depth + 1)
    return None


def _attributes(items, depth=0):
    pairs = {}
    for item in items:
        found = fields(item)
        pairs[_string(_part(found, 1))] = _value(_part(found, 2), depth)
    return pairs


def _groups(body):
    """All three signals have resources in field 1, scopes in field 2, and items in field 2 of those."""
    for group in _parts(fields(body), 1):
        found = fields(group)
        resource = _attributes(_parts(fields(_part(found, 1)), 1))
        for scoped in _parts(found, 2):
            inner = fields(scoped)
            scope = _string(_part(fields(_part(inner, 1)), 1))
            for item in _parts(inner, 2):
                yield resource, scope, fields(item)


def _traces(body):
    return [
        Span(
            resource, scope, _attributes(_parts(found, 9)), _string(_part(found, 5)),
            _fixed(found, 7), _fixed(found, 8),
            _identity(_part(found, 1).hex(), _TRACE), _identity(_part(found, 2).hex(), _SPAN),
            _identity(_part(found, 4).hex(), _SPAN) or None,
            _varint(fields(_part(found, 15)), 3) == 2,
        )
        for resource, scope, found in _groups(body)
    ]


def _logs(body):
    records = []
    for resource, scope, found in _groups(body):
        text = _value(_part(found, 5))
        at = _fixed(found, 1) or _fixed(found, 11)
        records.append(Log(
            resource, scope, _attributes(_parts(found, 6)), _string(_part(found, 12)), at, at,
            _identity(_part(found, 9).hex(), _TRACE), text if isinstance(text, str) else None,
        ))
    return records


def _metrics(body):
    points = []
    for resource, scope, found in _groups(body):
        # A histogram and an exponential one differ only in where the attributes are.
        for number, attributes in ((9, 9), (10, 1)):
            for data in _parts(found, number):
                histogram = fields(data)
                for item in _parts(histogram, 1):
                    point = fields(item)
                    points.append(Point(
                        resource, scope, _attributes(_parts(point, attributes)), _string(_part(found, 1)),
                        _fixed(point, 2), _fixed(point, 3), _varint(histogram, 2) == DELTA, _fixed(point, 4),
                        _double(point, 5) if 5 in point else None,
                    ))
    return points


_JSON = {"traces": _json_traces, "logs": _json_logs, "metrics": _json_metrics}
_PROTOBUF = {"traces": _traces, "logs": _logs, "metrics": _metrics}


def reply(is_json, rejected=0, message="", signal="traces"):
    """The body of a successful answer. It names what was left out, if anything was."""
    if not rejected and not message:
        return b"{}" if is_json else b""
    if is_json:
        name = {"traces": "rejectedSpans", "logs": "rejectedLogRecords", "metrics": "rejectedDataPoints"}[signal]
        return json.dumps({"partialSuccess": {name: str(rejected), "errorMessage": message}}).encode()
    text = message.encode()
    partial = (b"\x08" + _number(rejected) if rejected else b"") + b"\x12" + _number(len(text)) + text
    return b"\x0a" + _number(len(partial)) + partial


def _number(value):
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    return bytes([*out, value])


def finite(value):
    return value is not None and math.isfinite(value)
