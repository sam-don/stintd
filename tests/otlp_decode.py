"""Turn the protobuf that stintd sends back into the JSON shapes the tests already use."""

import struct

from stintd.wire import fields, message, whole


def _signed(number):
    return number - (1 << 64) if number >= 1 << 63 else number


def _text(data):
    return data.decode("utf-8")


def _fixed64(data):
    return int.from_bytes(data, "little")


def _sfixed64(data):
    return int.from_bytes(data, "little", signed=True)


def _double(data):
    return struct.unpack("<d", data)[0]


def _any_value(data):
    found = fields(data)
    if 1 in found:
        return {"stringValue": _text(message(found, 1))}
    if 2 in found:
        return {"boolValue": bool(whole(found, 2))}
    if 3 in found:
        return {"intValue": str(_signed(whole(found, 3)))}
    if 4 in found:
        return {"doubleValue": _double(found[4][-1])}
    if 5 in found:
        array = fields(message(found, 5))
        return {"arrayValue": {"values": [_any_value(item) for item in array.get(1, [])]}}
    return {}


def _attributes(found, number):
    result = []
    for item in found.get(number, []):
        pair = fields(item)
        result.append({"key": _text(message(pair, 1)), "value": _any_value(message(pair, 2))})
    return result


def _resource(data):
    return {"attributes": _attributes(fields(data), 1)}


def _scope(data):
    found = fields(data)
    scope = {}
    if 1 in found:
        scope["name"] = _text(message(found, 1))
    if 2 in found:
        scope["version"] = _text(message(found, 2))
    return scope


def _span(data):
    found = fields(data)
    span = {
        "traceId": message(found, 1).hex(),
        "spanId": message(found, 2).hex(),
        "name": _text(message(found, 5)),
        "kind": whole(found, 6),
        "startTimeUnixNano": str(_fixed64(found[7][-1])) if 7 in found else "0",
        "endTimeUnixNano": str(_fixed64(found[8][-1])) if 8 in found else "0",
        "attributes": _attributes(found, 9),
        "status": {},
    }
    if 4 in found:
        span["parentSpanId"] = message(found, 4).hex()
    if 15 in found:
        status = fields(message(found, 15))
        span["status"] = {"code": whole(status, 3)} if 3 in status else {}
        if 2 in status:
            span["status"]["message"] = _text(message(status, 2))
    return span


def traces(body):
    if not body:
        return {"resourceSpans": []}
    payload = {"resourceSpans": []}
    for item in fields(body).get(1, []):
        group = fields(item)
        resource = {"resource": _resource(message(group, 1)), "scopeSpans": []}
        for scope_item in group.get(2, []):
            scope = fields(scope_item)
            resource["scopeSpans"].append({
                "scope": _scope(message(scope, 1)),
                "spans": [_span(span) for span in scope.get(2, [])],
            })
        payload["resourceSpans"].append(resource)
    return payload


def _point(data):
    found = fields(data)
    point = {
        "attributes": _attributes(found, 7),
        "startTimeUnixNano": str(_fixed64(found[2][-1])) if 2 in found else "0",
        "timeUnixNano": str(_fixed64(found[3][-1])) if 3 in found else "0",
    }
    if 4 in found:
        point["asDouble"] = _double(found[4][-1])
    if 6 in found:
        point["asInt"] = str(_sfixed64(found[6][-1]))
    return point


def metrics(body):
    if not body:
        return {"resourceMetrics": []}
    payload = {"resourceMetrics": []}
    for item in fields(body).get(1, []):
        group = fields(item)
        resource = {"resource": _resource(message(group, 1)), "scopeMetrics": []}
        for scope_item in group.get(2, []):
            scope = fields(scope_item)
            metrics_out = []
            for metric in scope.get(2, []):
                found = fields(metric)
                total = fields(message(found, 7))
                metrics_out.append({
                    "name": _text(message(found, 1)),
                    "sum": {
                        "aggregationTemporality": whole(total, 2),
                        "isMonotonic": bool(whole(total, 3)),
                        "dataPoints": [_point(point) for point in total.get(1, [])],
                    },
                })
            resource["scopeMetrics"].append({"scope": _scope(message(scope, 1)), "metrics": metrics_out})
        payload["resourceMetrics"].append(resource)
    return payload
