"""Compare the encoder and the reader with the official OTLP protobuf definitions.

The package is a test dependency only. The daemon itself stays standard-library-only.
"""

import base64
import json
import unittest
from pathlib import Path

from stintd import otlp, otlp_in, otlp_proto
from stintd.claude_transcript import Claude
from stintd.store import Counter, ready_at

try:
    from google.protobuf.json_format import MessageToDict
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest, ExportLogsServiceResponse
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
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


@unittest.skipIf(ExportTraceServiceRequest is None, "opentelemetry-proto is not installed")
class OfficialEncoder(unittest.TestCase):
    """What official exporters send is read as it was meant."""

    def attributes(self, target):
        nested = AnyValue()
        nested.kvlist_value.values.append(KeyValue(key="inside", value=AnyValue(int_value=-7)))
        listed = AnyValue()
        listed.array_value.values.extend([AnyValue(string_value="é"), nested])
        target.extend([
            KeyValue(key="text", value=AnyValue(string_value="")), KeyValue(key="flag", value=AnyValue(bool_value=False)),
            KeyValue(key="number", value=AnyValue(double_value=-0.5)), KeyValue(key="list", value=listed),
            KeyValue(key="raw", value=AnyValue(bytes_value=b"\xff")), KeyValue(key="nothing"),
        ])
        return {"text": "", "flag": False, "number": -0.5, "list": ["é", {"inside": -7}], "raw": None, "nothing": None}

    def test_traces(self):
        request = ExportTraceServiceRequest()
        group = request.resource_spans.add()
        group.resource.attributes.append(KeyValue(key="service.name", value=AnyValue(string_value="made-up")))
        scoped = group.scope_spans.add()
        scoped.scope.name = "scope"
        span = scoped.spans.add(
            trace_id=b"\x11" * 16, span_id=b"\x22" * 8, parent_span_id=b"\x33" * 8, name="chat", kind=3, trace_state="a=b",
            start_time_unix_nano=1000, end_time_unix_nano=2000, flags=257, dropped_attributes_count=3,
        )
        expected = self.attributes(span.attributes)
        span.events.add(name="event", time_unix_nano=5)
        span.links.add(trace_id=b"\x44" * 16, span_id=b"\x55" * 8)
        span.status.code = 2
        span.status.message = "made-up"
        self.assertEqual(otlp_in.decode("traces", request.SerializeToString(), False), [otlp_in.Span(
            {"service.name": "made-up"}, "scope", expected, "chat", 1000, 2000, "11" * 16, "22" * 8, "33" * 8, True)])

    def test_logs(self):
        request = ExportLogsServiceRequest()
        record = request.resource_logs.add().scope_logs.add().log_records.add(
            time_unix_nano=1000, observed_time_unix_nano=2000, severity_number=9, severity_text="INFO", trace_id=b"\x11" * 16,
            span_id=b"\x22" * 8, event_name="event", flags=1,
        )
        record.body.string_value = "body"
        expected = self.attributes(record.attributes)
        self.assertEqual(otlp_in.decode("logs", request.SerializeToString(), False),
                         [otlp_in.Log({}, "", expected, "event", 1000, 1000, "11" * 16, "body")])

    def test_metrics(self):
        request = ExportMetricsServiceRequest()
        scoped = request.resource_metrics.add().scope_metrics.add()
        plain, scaled = scoped.metrics.add(name="plain"), scoped.metrics.add(name="scaled")
        plain.histogram.aggregation_temporality = 1
        first = plain.histogram.data_points.add(
            start_time_unix_nano=1, time_unix_nano=2, count=3, sum=4.5, bucket_counts=[1, 2], explicit_bounds=[1.0], min=1, max=2)
        expected = self.attributes(first.attributes)
        scaled.exponential_histogram.aggregation_temporality = 2
        second = scaled.exponential_histogram.data_points.add(start_time_unix_nano=1, time_unix_nano=2, count=3, sum=6.5, scale=2)
        self.attributes(second.attributes)
        scoped.metrics.add(name="total").sum.data_points.add(as_int=5)
        self.assertEqual(otlp_in.decode("metrics", request.SerializeToString(), False), [
            otlp_in.Point({}, "", expected, "plain", 1, 2, True, 3, 4.5),
            otlp_in.Point({}, "", expected, "scaled", 1, 2, False, 3, 6.5),
        ])

    def test_replies(self):
        for rejected, why in ((3, "why"), (100_000, "é" * 500)):
            answer = ExportLogsServiceResponse.FromString(otlp_in.reply(False, rejected, why, "logs"))
            self.assertEqual((answer.partial_success.rejected_log_records, answer.partial_success.error_message), (rejected, why))
