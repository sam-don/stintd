"""Protobuf encoding of the OTLP JSON that stintd sends."""

import json
import struct
import unittest

import otlp_decode
import isolated  # noqa: F401
from stintd import otlp, otlp_proto, wire
from pathlib import Path

from stintd.claude_transcript import Claude
from stintd.events import ModelCall, Tokens, ToolCall, Turn
from stintd.store import ready_at

FIXTURES = Path(__file__).parent / "fixtures" / "claude"


def _fields(data):
    return wire.fields(data)


class WireFormat(unittest.TestCase):
    def test_empty_requests_are_empty(self):
        self.assertEqual(otlp_proto.traces(b'{"resourceSpans":[]}'), b"")
        self.assertEqual(otlp_proto.metrics(b'{"resourceMetrics":[]}'), b"")

    def test_span_field_numbers_and_wire_types(self):
        body = json.dumps({
            "resourceSpans": [{
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "claude"}}]},
                "scopeSpans": [{
                    "scope": {"name": "stintd", "version": "0.0.2"},
                    "spans": [{
                        "traceId": "11" * 16,
                        "spanId": "22" * 8,
                        "parentSpanId": "33" * 8,
                        "name": "chat",
                        "kind": 3,
                        "startTimeUnixNano": "1000",
                        "endTimeUnixNano": "2000",
                        "attributes": [
                            {"key": "empty", "value": {"stringValue": ""}},
                            {"key": "flag", "value": {"boolValue": False}},
                            {"key": "zero", "value": {"intValue": "0"}},
                            {"key": "neg", "value": {"intValue": "-2"}},
                            {"key": "ratio", "value": {"doubleValue": 1.5}},
                            {"key": "list", "value": {"arrayValue": {"values": [{"stringValue": "a"}]}}},
                        ],
                        "status": {"code": 2},
                    }],
                }],
            }]
        }).encode()
        encoded = otlp_proto.traces(body)
        request = _fields(encoded)
        self.assertEqual(set(request), {1})
        resource_spans = _fields(request[1][0])
        self.assertEqual(set(resource_spans), {1, 2})
        resource = _fields(resource_spans[1][0])
        self.assertEqual(set(resource), {1})
        pair = _fields(resource[1][0])
        self.assertEqual(wire.message(pair, 1), b"service.name")
        self.assertEqual(wire.message(_fields(wire.message(pair, 2)), 1), b"claude")
        scope_spans = _fields(resource_spans[2][0])
        scope = _fields(scope_spans[1][0])
        self.assertEqual(wire.message(scope, 1), b"stintd")
        self.assertEqual(wire.message(scope, 2), b"0.0.2")
        span = _fields(scope_spans[2][0])
        self.assertEqual(span[1][0], bytes.fromhex("11" * 16))
        self.assertEqual(span[2][0], bytes.fromhex("22" * 8))
        self.assertEqual(span[4][0], bytes.fromhex("33" * 8))
        self.assertEqual(span[5][0], b"chat")
        self.assertEqual(span[6][0], 3)
        self.assertEqual(span[7][0], (1000).to_bytes(8, "little"))
        self.assertEqual(span[8][0], (2000).to_bytes(8, "little"))
        self.assertEqual(wire.whole(_fields(span[15][0]), 3), 2)
        values = {wire.message(_fields(item), 1): _fields(wire.message(_fields(item), 2)) for item in span[9]}
        self.assertEqual(wire.message(values[b"empty"], 1), b"")
        self.assertEqual(wire.whole(values[b"flag"], 2), 0)
        self.assertEqual(wire.whole(values[b"zero"], 3), 0)
        self.assertEqual(wire.whole(values[b"neg"], 3), (1 << 64) - 2)
        self.assertEqual(struct.unpack("<d", values[b"ratio"][4][0])[0], 1.5)
        array = _fields(wire.message(values[b"list"], 5))
        self.assertEqual(wire.message(_fields(array[1][0]), 1), b"a")

    def test_metric_field_numbers_and_wire_types(self):
        body = json.dumps({
            "resourceMetrics": [{
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "stintd"}}]},
                "scopeMetrics": [{
                    "scope": {"name": "stintd", "version": "0.0.2"},
                    "metrics": [{
                        "name": "stintd.tokens",
                        "sum": {
                            "aggregationTemporality": 2,
                            "isMonotonic": True,
                            "dataPoints": [{
                                "attributes": [{"key": "type", "value": {"stringValue": "input"}}],
                                "startTimeUnixNano": "10",
                                "timeUnixNano": "20",
                                "asInt": "0",
                            }, {
                                "attributes": [],
                                "startTimeUnixNano": "10",
                                "timeUnixNano": "20",
                                "asDouble": 0.25,
                            }],
                        },
                    }],
                }],
            }]
        }).encode()
        encoded = otlp_proto.metrics(body)
        metric = _fields(_fields(_fields(_fields(encoded)[1][0])[2][0])[2][0])
        self.assertEqual(wire.message(metric, 1), b"stintd.tokens")
        total = _fields(metric[7][0])
        self.assertEqual(wire.whole(total, 2), 2)
        self.assertEqual(wire.whole(total, 3), 1)
        first, second = (_fields(point) for point in total[1])
        self.assertEqual(first[2][0], (10).to_bytes(8, "little"))
        self.assertEqual(first[3][0], (20).to_bytes(8, "little"))
        self.assertEqual(first[6][0], (0).to_bytes(8, "little", signed=True))
        self.assertEqual(struct.unpack("<d", second[4][0])[0], 0.25)

    def test_half_character_pairs_become_replacement(self):
        body = b'{"resourceSpans":[{"scopeSpans":[{"spans":[{"name":"\\ud800"}]}]}]}'
        encoded = otlp_proto.traces(body)
        span = _fields(_fields(_fields(_fields(encoded)[1][0])[2][0])[2][0])
        self.assertEqual(span[5][0], "\ufffd".encode())

    def test_unknown_fields_and_wide_integers_are_refused(self):
        with self.assertRaisesRegex(ValueError, "unknown field"):
            otlp_proto.traces(b'{"resourceSpans":[], "extra": 1}')
        with self.assertRaisesRegex(ValueError, "64 bits"):
            otlp_proto.traces(json.dumps({
                "resourceSpans": [{"scopeSpans": [{"spans": [{
                    "attributes": [{"key": "n", "value": {"intValue": str(1 << 63)}}],
                }]}]}]
            }).encode())
        with self.assertRaisesRegex(ValueError, "unknown"):
            otlp_proto.traces(b'{"resourceSpans":[{"scopeSpans":[{"spans":[{"endTimeUnixNano":"None"}]}]}]}')
        with self.assertRaisesRegex(ValueError, "unknown"):
            otlp_proto.traces(b'{"resourceSpans":[{"scopeSpans":[{"spans":[{"startTimeUnixNano":null}]}]}]}')

    def test_fixture_round_trip(self):
        events = []
        for path in (FIXTURES / "projects" / "demo").rglob("*.jsonl"):
            events.extend(Claude(FIXTURES).read(path, content="full").events())
        # Unfinished tools are not queued, and their unknown end time stays unknown.
        events = [event for event in events if ready_at(event) is not None]
        self.assertTrue(events)
        for body, _ in otlp.traces(events, "host", content="full"):
            decoded = otlp_decode.traces(otlp_proto.traces(body))
            original = json.loads(body)
            self.assertEqual(_span_ids(decoded), _span_ids(original))
            self.assertEqual(_attr_keys(decoded), _attr_keys(original))

    def test_made_up_events_round_trip(self):
        events = [
            Turn("claude", "s1", "t1", "human", 1, 2, "completed", title="Title", prompt="Hi"),
            ModelCall("claude", "s1", "t1", "m1", "model", 1, 2, True, False, "end_turn",
                      Tokens(input=1, output=2), output="Hello"),
            ToolCall("claude", "s1", "t1", "x1", "m1", "Bash", 1, 2, False, input="{}", output="ok"),
        ]
        body, count = next(otlp.traces(events, "host", content="full"))
        self.assertEqual(count, 3)
        decoded = otlp_decode.traces(otlp_proto.traces(body))
        self.assertEqual(_span_ids(decoded), _span_ids(json.loads(body)))


def _span_ids(payload):
    return [span["spanId"] for resource in payload["resourceSpans"]
            for scope in resource["scopeSpans"] for span in scope["spans"]]


def _attr_keys(payload):
    return [sorted(a["key"] for a in span["attributes"]) for resource in payload["resourceSpans"]
            for scope in resource["scopeSpans"] for span in scope["spans"]]


class MetricsRoundTrip(unittest.TestCase):
    def test_metrics_round_trip(self):
        from stintd.store import Counter
        counters = [Counter("stintd.tokens", {"agent": "claude", "model": "m", "type": "input"}, 1, 5, 0)]
        body = otlp.metrics(counters, "host", 2_000_000_000, zeros=True)
        decoded = otlp_decode.metrics(otlp_proto.metrics(body))
        original = json.loads(body)
        self.assertEqual(decoded["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["name"],
                         original["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["name"])
        points = decoded["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["sum"]["dataPoints"]
        self.assertEqual([p["asInt"] for p in points], ["0", "5"])
