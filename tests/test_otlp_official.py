"""Compare the encoder with the official OTLP protobuf definitions.

The package is a test dependency only. The daemon itself stays standard-library-only.
"""

import base64
import json
import unittest
from pathlib import Path

from stintd import otlp, otlp_proto
from stintd.claude_transcript import Claude
from stintd.store import Counter, ready_at

try:
    from google.protobuf.json_format import MessageToDict
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
except ImportError:
    MessageToDict = None
    ExportMetricsServiceRequest = ExportTraceServiceRequest = None

FIXTURES = Path(__file__).parent / "fixtures" / "claude"
_IDS = {"traceId", "spanId", "parentSpanId"}


def _from_json(payload):
    def convert(value, key=None):
        if isinstance(value, dict):
            return {name: convert(item, name) for name, item in value.items()}
        if isinstance(value, list):
            return [convert(item) for item in value]
        if key in _IDS and isinstance(value, str):
            return value.lower()
        return value

    return convert(payload)


def _from_official(kind, raw):
    message = kind()
    message.ParseFromString(raw)
    known = kind()
    known.ParseFromString(raw)
    known.DiscardUnknownFields()
    if known.ByteSize() != message.ByteSize():
        raise AssertionError("the official decoder ignored unknown fields")
    decoded = MessageToDict(message, use_integers_for_enums=True)

    def convert(value, key=None):
        if isinstance(value, dict):
            return {name: convert(item, name) for name, item in value.items()}
        if isinstance(value, list):
            return [convert(item) for item in value]
        if key in _IDS and isinstance(value, str):
            return base64.b64decode(value).hex()
        return value

    return convert(decoded)


@unittest.skipIf(ExportTraceServiceRequest is None, "opentelemetry-proto is not installed")
class OfficialDecoder(unittest.TestCase):
    def assertDecoded(self, kind, encode, body):
        self.assertEqual(_from_official(kind, encode(body)), _from_json(json.loads(body)))

    def test_fixture_traces_decode(self):
        events = []
        for path in (FIXTURES / "projects" / "demo").rglob("*.jsonl"):
            events.extend(Claude(FIXTURES).read(path, content="full").events())
        events = [event for event in events if ready_at(event) is not None]
        self.assertTrue(events)
        for content in ("metadata_only", "full"):
            for body, count in otlp.traces(events, "host", content=content):
                with self.subTest(content=content, spans=count):
                    self.assertDecoded(ExportTraceServiceRequest, otlp_proto.traces, body)

    def test_metrics_decode(self):
        body = otlp.metrics([
            Counter("stintd.turns", {"agent": "claude"}, 1, 3, 0),
            Counter("stintd.cost.usd", {"agent": "made-up"}, 1, 1_234_567_890, 0),
        ], "host", 2_000_000_000)
        self.assertDecoded(ExportMetricsServiceRequest, otlp_proto.metrics, body)

    def test_every_value_type_status_and_double(self):
        values = [
            {"stringValue": ""},
            {"stringValue": "made-up é"},
            {"boolValue": False},
            {"boolValue": True},
            {"intValue": "0"},
            {"intValue": str(-(1 << 63))},
            {"doubleValue": -0.5},
            {"doubleValue": 0.0},
            {"arrayValue": {"values": [{"stringValue": "a"}, {"intValue": "-1"}, {"boolValue": False}]}},
        ]
        traces = json.dumps({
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
                        "attributes": [{"key": str(index), "value": value} for index, value in enumerate(values)],
                        "status": {"code": 2, "message": "made-up failure"},
                    }, {
                        "traceId": "44" * 16,
                        "spanId": "55" * 8,
                        "name": "invoke_agent claude",
                        "kind": 1,
                        "startTimeUnixNano": "1000",
                        "endTimeUnixNano": "1500",
                        "attributes": [{"key": "gen_ai.input.messages", "value": {"stringValue": "made-up prompt"}}],
                        "status": {},
                    }],
                }],
            }],
        }).encode()
        self.assertDecoded(ExportTraceServiceRequest, otlp_proto.traces, traces)
        metrics = json.dumps({
            "resourceMetrics": [{
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "stintd"}}]},
                "scopeMetrics": [{
                    "scope": {"name": "stintd", "version": "0.0.2"},
                    "metrics": [{
                        "name": "stintd.cost.usd",
                        "sum": {
                            "aggregationTemporality": 2,
                            "isMonotonic": True,
                            "dataPoints": [{
                                "attributes": [{"key": "agent", "value": {"stringValue": "made-up"}}],
                                "startTimeUnixNano": "10",
                                "timeUnixNano": "20",
                                "asDouble": 1.25,
                            }],
                        },
                    }, {
                        "name": "stintd.turns",
                        "sum": {
                            "aggregationTemporality": 2,
                    "isMonotonic": True,
                    "dataPoints": [{
                        "attributes": [{"key": "agent", "value": {"stringValue": "made-up"}}],
                        "startTimeUnixNano": "10",
                        "timeUnixNano": "20",
                        "asInt": "0",
                    }],
                        },
                    }],
                }],
            }],
        }).encode()
        self.assertDecoded(ExportMetricsServiceRequest, otlp_proto.metrics, metrics)
