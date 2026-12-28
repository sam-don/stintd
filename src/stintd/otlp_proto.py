"""Convert the OTLP JSON that stintd sends into OTLP protobuf.

Field numbers come from
https://github.com/open-telemetry/opentelemetry-proto at v1.12.0
(ecc4a208ffff407fe3d29740ae7cc7f998e4a9d0). Only the fields stintd sends are
encoded. Anything else is refused, so a later JSON field cannot be dropped
quietly.
"""

import json
import struct

# Protobuf wire types.
_VARINT, _FIXED64, _LEN = 0, 1, 2


def traces(body):
    """Encode an ExportTraceServiceRequest. An empty request is empty bytes."""
    payload = _object(json.loads(body), "request")
    _only(payload, {"resourceSpans"}, "request")
    return b"".join(_len(1, _resource_spans(item)) for item in _list(payload.get("resourceSpans"), "resourceSpans"))


def metrics(body):
    """Encode an ExportMetricsServiceRequest. An empty request is empty bytes."""
    payload = _object(json.loads(body), "request")
    _only(payload, {"resourceMetrics"}, "request")
    return b"".join(_len(1, _resource_metrics(item)) for item in _list(payload.get("resourceMetrics"), "resourceMetrics"))


def _resource_spans(item):
    item = _object(item, "resourceSpans")
    _only(item, {"resource", "scopeSpans"}, "resourceSpans")
    out = b""
    if "resource" in item:
        out += _len(1, _resource(item["resource"]))
    for scope in _list(item.get("scopeSpans"), "scopeSpans"):
        out += _len(2, _scope_spans(scope))
    return out


def _resource_metrics(item):
    item = _object(item, "resourceMetrics")
    _only(item, {"resource", "scopeMetrics"}, "resourceMetrics")
    out = b""
    if "resource" in item:
        out += _len(1, _resource(item["resource"]))
    for scope in _list(item.get("scopeMetrics"), "scopeMetrics"):
        out += _len(2, _scope_metrics(scope))
    return out


def _scope_spans(item):
    item = _object(item, "scopeSpans")
    _only(item, {"scope", "spans"}, "scopeSpans")
    out = b""
    if "scope" in item:
        out += _len(1, _scope(item["scope"]))
    for span in _list(item.get("spans"), "spans"):
        out += _len(2, _span(span))
    return out


def _scope_metrics(item):
    item = _object(item, "scopeMetrics")
    _only(item, {"scope", "metrics"}, "scopeMetrics")
    out = b""
    if "scope" in item:
        out += _len(1, _scope(item["scope"]))
    for metric in _list(item.get("metrics"), "metrics"):
        out += _len(2, _metric(metric))
    return out


def _resource(item):
    item = _object(item, "resource")
    _only(item, {"attributes"}, "resource")
    return b"".join(_len(1, _key_value(pair)) for pair in _list(item.get("attributes"), "attributes"))


def _scope(item):
    item = _object(item, "scope")
    _only(item, {"name", "version"}, "scope")
    out = b""
    if "name" in item:
        out += _string(1, item["name"])
    if "version" in item:
        out += _string(2, item["version"])
    return out


def _span(item):
    item = _object(item, "span")
    _only(item, {
        "traceId", "spanId", "parentSpanId", "name", "kind",
        "startTimeUnixNano", "endTimeUnixNano", "attributes", "status",
    }, "span")
    out = b""
    if "traceId" in item:
        out += _len(1, _ident(item["traceId"], 16, "traceId"))
    if "spanId" in item:
        out += _len(2, _ident(item["spanId"], 8, "spanId"))
    if "parentSpanId" in item:
        out += _len(4, _ident(item["parentSpanId"], 8, "parentSpanId"))
    if "name" in item:
        out += _string(5, item["name"])
    if "kind" in item:
        out += _varint_field(6, _uint(item["kind"], "kind", 32))
    if "startTimeUnixNano" in item:
        out += _fixed64(7, _time(item["startTimeUnixNano"], "startTimeUnixNano"))
    if "endTimeUnixNano" in item:
        out += _fixed64(8, _time(item["endTimeUnixNano"], "endTimeUnixNano"))
    for pair in _list(item.get("attributes"), "attributes"):
        out += _len(9, _key_value(pair))
    if "status" in item:
        out += _len(15, _status(item["status"]))
    return out


def _status(item):
    item = _object(item, "status")
    _only(item, {"code", "message"}, "status")
    out = b""
    if "message" in item:
        out += _string(2, item["message"])
    if "code" in item:
        out += _varint_field(3, _uint(item["code"], "status.code", 32))
    return out


def _metric(item):
    item = _object(item, "metric")
    _only(item, {"name", "sum"}, "metric")
    out = b""
    if "name" in item:
        out += _string(1, item["name"])
    if "sum" in item:
        out += _len(7, _sum(item["sum"]))
    return out


def _sum(item):
    item = _object(item, "sum")
    _only(item, {"dataPoints", "aggregationTemporality", "isMonotonic"}, "sum")
    out = b""
    for point in _list(item.get("dataPoints"), "dataPoints"):
        out += _len(1, _point(point))
    if "aggregationTemporality" in item:
        out += _varint_field(2, _uint(item["aggregationTemporality"], "aggregationTemporality", 32))
    if "isMonotonic" in item:
        out += _varint_field(3, _bool(item["isMonotonic"], "isMonotonic"))
    return out


def _point(item):
    item = _object(item, "dataPoint")
    _only(item, {"attributes", "startTimeUnixNano", "timeUnixNano", "asDouble", "asInt"}, "dataPoint")
    if ("asDouble" in item) == ("asInt" in item):
        raise ValueError("a data point needs exactly one of asInt or asDouble")
    out = b""
    if "startTimeUnixNano" in item:
        out += _fixed64(2, _uint(item["startTimeUnixNano"], "startTimeUnixNano", 64))
    if "timeUnixNano" in item:
        out += _fixed64(3, _uint(item["timeUnixNano"], "timeUnixNano", 64))
    if "asDouble" in item:
        out += _double(4, item["asDouble"])
    if "asInt" in item:
        out += _sfixed64(6, _int(item["asInt"], "asInt"))
    for pair in _list(item.get("attributes"), "attributes"):
        out += _len(7, _key_value(pair))
    return out


def _key_value(item):
    item = _object(item, "attribute")
    _only(item, {"key", "value"}, "attribute")
    out = b""
    if "key" in item:
        out += _string(1, item["key"])
    if "value" in item:
        out += _len(2, _any_value(item["value"]))
    return out


def _any_value(item):
    item = _object(item, "value")
    kinds = [name for name in ("stringValue", "boolValue", "intValue", "doubleValue", "arrayValue") if name in item]
    _only(item, {"stringValue", "boolValue", "intValue", "doubleValue", "arrayValue"}, "value")
    if len(kinds) != 1:
        raise ValueError("a value needs exactly one known type")
    kind = kinds[0]
    value = item[kind]
    # Write the chosen field even when it holds "", false or 0.
    if kind == "stringValue":
        return _string(1, value)
    if kind == "boolValue":
        return _varint_field(2, _bool(value, "boolValue"))
    if kind == "intValue":
        return _varint_field(3, _int(value, "intValue"))
    if kind == "doubleValue":
        return _double(4, value)
    array = _object(value, "arrayValue")
    _only(array, {"values"}, "arrayValue")
    return _len(5, b"".join(_len(1, _any_value(entry)) for entry in _list(array.get("values"), "arrayValue.values")))


def _object(value, where):
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be an object")
    return value


def _list(value, where):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list")
    return value


def _only(item, allowed, where):
    extra = set(item) - allowed
    if extra:
        raise ValueError(f"unknown field {sorted(extra)[0]} in {where}")


def _text(value, where):
    if not isinstance(value, str):
        raise ValueError(f"{where} must be text")
    # Protobuf strings must be valid UTF-8. A half character pair becomes U+FFFD.
    return "".join("\ufffd" if 0xD800 <= ord(c) <= 0xDFFF else c for c in value).encode("utf-8")


def _ident(value, size, where):
    if not isinstance(value, str) or len(value) != size * 2:
        raise ValueError(f"{where} must be {size * 2} hex characters")
    try:
        raw = bytes.fromhex(value)
    except ValueError:
        raise ValueError(f"{where} must be {size * 2} hex characters") from None
    if len(raw) != size:
        raise ValueError(f"{where} must be {size * 2} hex characters")
    return raw


def _int(value, where):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{where} must be an integer")
    try:
        number = int(value)
    except ValueError:
        raise ValueError(f"{where} must be an integer") from None
    if not -(1 << 63) <= number < (1 << 63):
        raise ValueError(f"{where} is outside 64 bits")
    return number


def _time(value, where):
    # Unknown times stay unknown. Queued traces only hold finished events.
    if value in (None, "None"):
        raise ValueError(f"{where} is unknown")
    return _uint(value, where, 64)


def _uint(value, where, bits):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{where} must be an integer")
    try:
        number = int(value)
    except ValueError:
        raise ValueError(f"{where} must be an integer") from None
    if not 0 <= number < (1 << bits):
        raise ValueError(f"{where} is outside {bits} bits")
    return number


def _bool(value, where):
    if not isinstance(value, bool):
        raise ValueError(f"{where} must be true or false")
    return int(value)


def _key(field, wire):
    return _varint((field << 3) | wire)


def _varint(number):
    if number < 0:
        number &= (1 << 64) - 1
    out = bytearray()
    while number > 0x7F:
        out.append((number & 0x7F) | 0x80)
        number >>= 7
    out.append(number)
    return bytes(out)


def _varint_field(field, number):
    return _key(field, _VARINT) + _varint(number)


def _len(field, data):
    return _key(field, _LEN) + _varint(len(data)) + data


def _string(field, value):
    return _len(field, _text(value, "text"))


def _fixed64(field, number):
    return _key(field, _FIXED64) + int(number).to_bytes(8, "little")


def _sfixed64(field, number):
    return _key(field, _FIXED64) + int(number).to_bytes(8, "little", signed=True)


def _double(field, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("doubleValue must be a number")
    return _key(field, _FIXED64) + struct.pack("<d", float(value))
