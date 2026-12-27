"""Compare the encoder with the official OTLP protobuf definitions.

The package is a test dependency only. The daemon itself stays standard-library-only.
"""

import json
import unittest
from pathlib import Path

from stintd import otlp, otlp_proto
from stintd.claude_transcript import Claude
from stintd.store import ready_at

try:
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
except ImportError:
    ExportMetricsServiceRequest = ExportTraceServiceRequest = None

FIXTURES = Path(__file__).parent / "fixtures" / "claude"


@unittest.skipIf(ExportTraceServiceRequest is None, "opentelemetry-proto is not installed")
class OfficialDecoder(unittest.TestCase):
    def test_fixture_traces_decode(self):
        events = []
        for path in (FIXTURES / "projects" / "demo").rglob("*.jsonl"):
            events.extend(Claude(FIXTURES).read(path).events())
        events = [event for event in events if ready_at(event) is not None]
        body, count = next(otlp.traces(events, "host"))
        request = ExportTraceServiceRequest()
        request.ParseFromString(otlp_proto.traces(body))
        spans = [span for resource in request.resource_spans for scope in resource.scope_spans for span in scope.spans]
        self.assertEqual(len(spans), count)
        original = [span for resource in json.loads(body)["resourceSpans"]
                    for scope in resource["scopeSpans"] for span in scope["spans"]]
        self.assertEqual([span.span_id.hex() for span in spans], [span["spanId"] for span in original])
        self.assertEqual([span.name for span in spans], [span["name"] for span in original])

    def test_metrics_decode(self):
        from stintd.store import Counter
        body = otlp.metrics([Counter("stintd.turns", {"agent": "claude"}, 1, 3, 3)], "host", 2_000_000_000)
        request = ExportMetricsServiceRequest()
        request.ParseFromString(otlp_proto.metrics(body))
        metric = request.resource_metrics[0].scope_metrics[0].metrics[0]
        self.assertEqual(metric.name, "stintd.turns")
        self.assertEqual(metric.sum.data_points[0].as_int, 3)
