"""Send made-up activity to the other backends in docs/backends.md, and read it back.

    python3 canary/recipes.py collector           the versions below
    python3 canary/recipes.py jaeger --latest     the newest releases
    python3 canary/recipes.py victoria

It uses the settings that docs/backends.md shows, with ports of its own. Every span and
total must come back, without any content. It needs Docker, and removes what it started.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).parent))
from backends import ARRIVE_SECONDS, OUTPUT, ROOT, SESSION, Stack, fetch, fetch_text, free_port, newest, run, send, wait_for  # noqa: E402

# The Collector has no store to ask, so it writes what it received to files.
COLLECTOR = {
    "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
    "exporters": {"file/traces": {"path": "/received/traces.jsonl"}, "file/metrics": {"path": "/received/metrics.jsonl"}},
    "service": {"pipelines": {
        "traces": {"receivers": ["otlp"], "exporters": ["file/traces"]},
        "metrics": {"receivers": ["otlp"], "exporters": ["file/metrics"]},
    }},
}
# {service: (image, pinned tag, where its releases are, start of a release's name that is not in the tag, ports)}
# The first port takes stintd's data. The last one answers questions.
SERVICES = {
    "collector": ("otel/opentelemetry-collector", "0.167.0", "open-telemetry/opentelemetry-collector-releases", "v", (4318,)),
    "jaeger": ("jaegertracing/jaeger", "2.23.0", "jaegertracing/jaeger", "v", (4318, 16686)),
    "victoriametrics": ("victoriametrics/victoria-metrics", "v1.159.0", "VictoriaMetrics/VictoriaMetrics", "", (8428,)),
    "victoriatraces": ("victoriametrics/victoria-traces", "v0.13.0", "VictoriaMetrics/VictoriaTraces", "", (10428,)),
}
# {recipe: {setting: value, or (service, path) for an address}}, as in docs/backends.md.
RECIPES = {
    "collector": {"traces-url": ("collector", "/v1/traces"), "metrics-url": ("collector", "/v1/metrics")},
    "jaeger": {"traces-url": ("jaeger", "/v1/traces")},
    "victoria": {
        "metrics-url": ("victoriametrics", "/opentelemetry/v1/metrics"),
        "metrics-encoding": "protobuf",
        "traces-url": ("victoriatraces", "/insert/opentelemetry/v1/traces"),
    },
}
SPANS = ["chat", "chat", "execute_tool", "execute_tool", "invoke_agent"]
# The attributes that hold content.
CONTENT = {"stintd.session.title", "gen_ai.input.messages", "gen_ai.output.messages",
           "gen_ai.tool.call.arguments", "gen_ai.tool.call.result"}


def settings(recipe, url):
    """The settings of a recipe, with addresses made by url(service, path)."""
    return {name: value if isinstance(value, str) else url(*value) for name, value in RECIPES[recipe].items()}


class Containers(Stack):
    def __init__(self, recipe, latest, folder):
        self.received = folder / "received"
        self.received.mkdir()
        (folder / "collector.json").write_text(json.dumps(COLLECTOR))
        extra = {
            "collector": {
                "command": ["--config", "/collector.json"],
                "volumes": [f"{folder}/collector.json:/collector.json:ro", f"{self.received}:/received"],
                # So that this script can read and delete the files.
                "user": f"{os.getuid()}:{os.getgid()}",
            },
            # The names that the dashboards use.
            "victoriametrics": {"command": ["-opentelemetry.usePrometheusNaming"]},
            # By default it hides the last 30 seconds.
            "victoriatraces": {"command": ["-search.latencyOffset=1s"]},
        }
        self.ports, self.versions, services = {}, {}, {}
        for service in dict.fromkeys(v[0] for v in RECIPES[recipe].values() if not isinstance(v, str)):
            image, version, repository, start, ports = SERVICES[service]
            self.versions[service] = newest(repository).removeprefix(start) if latest else version
            found = [free_port() for _ in ports]
            self.ports[service], self.ports[f"{service} answers"] = found[0], found[-1]
            services[service] = {
                "image": f"{image}:{self.versions[service]}",
                "ports": [f"127.0.0.1:{outside}:{inside}" for outside, inside in zip(found, ports)],
                **extra.get(service, {}),
            }
        path = folder / "compose.json"
        path.write_text(json.dumps({"services": services}))
        self.environment = dict(os.environ)
        self.command = ["docker", "compose", "-p", f"stintd-canary-{recipe}-{os.getpid()}", "-f", str(path)]


def plain(value):
    """The value inside an OTLP JSON attribute."""
    kind, inner = next(iter(value.items()))
    return int(inner) if kind == "intValue" else inner


def attributes(items):
    return {a["key"]: plain(a["value"]) for a in items}


def read_file(path):
    """Every OTLP request in a file that the Collector wrote."""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def otlp_spans(requests):
    """The attributes of every span in some OTLP JSON."""
    return [attributes(span["attributes"]) for request in requests
            for resource in request.get("resourceSpans", []) for scope in resource["scopeSpans"] for span in scope["spans"]]


def collector_totals(stack):
    """The newest turns and output tokens, added up over their labels."""
    newest_points = {}
    for request in read_file(stack.received / "metrics.jsonl"):
        for resource in request.get("resourceMetrics", []):
            for scope in resource["scopeMetrics"]:
                for metric in scope["metrics"]:
                    for point in metric["sum"]["dataPoints"]:
                        labels = attributes(point["attributes"])
                        key = metric["name"], json.dumps(labels, sort_keys=True)
                        when = int(point["timeUnixNano"])
                        if when >= newest_points.get(key, (0,))[0]:
                            newest_points[key] = when, labels, float(point.get("asInt", point.get("asDouble", 0)))
    add = lambda name, **wanted: sum(value for (metric, _), (_, labels, value) in newest_points.items()
                                     if metric == name and wanted.items() <= labels.items())
    return {"turns": add("stintd.turns"), "output tokens": add("stintd.tokens", type="output")}


def jaeger_spans(stack):
    """Jaeger streams its answer: one JSON object on each line, with some of the spans."""
    stamp = lambda ago: datetime.fromtimestamp(time.time() - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = urlencode({"query.service_name": "claude", "query.start_time_min": stamp(3600), "query.start_time_max": stamp(-60)})
    answer = fetch_text(stack.url("jaeger answers", f"/api/v3/traces?{query}"))
    return otlp_spans([json.loads(line)["result"] for line in answer.split("\n") if line.strip()])


def victoria_spans(stack):
    """VictoriaTraces answers Jaeger's older query API, which Jaeger itself has dropped."""
    query = urlencode({"service": "claude", "limit": 20, "lookback": "1h"})
    answer = fetch(stack.url("victoriatraces answers", f"/select/jaeger/api/traces?{query}"))
    return [{tag["key"]: tag["value"] for tag in span["tags"]} for trace in answer.get("data") or [] for span in trace["spans"]]


def victoria_query(stack, query):
    # By default it hides the last 30 seconds.
    path = "/api/v1/query?" + urlencode({"query": query, "latency_offset": "1s", "nocache": "1"})
    return fetch(stack.url("victoriametrics answers", path))["data"]["result"]


def victoria_totals(stack):
    total = lambda query: sum(float(series["value"][1]) for series in victoria_query(stack, query))
    return {"turns": total("sum(stintd_turns_total)"), "output tokens": total('sum(stintd_tokens_total{type="output"})')}


def dashboard_names(stack):
    """The metrics that a dashboard asks for and VictoriaMetrics does not have."""
    wanted = {name for path in (ROOT / "grafana" / "dashboards").glob("*.json")
              for name in re.findall(r"\bstintd_\w+_total\b", path.read_text())}
    found = {series["metric"]["__name__"] for series in victoria_query(stack, '{__name__=~"stintd_.+"}')}
    return [f"no metric {name}, which the dashboards use" for name in sorted(wanted - found)]


def check_spans(spans):
    """What is wrong with the attributes of the spans that came back."""
    problems = []
    names = sorted(str(s.get("gen_ai.operation.name")) for s in spans)
    if names != SPANS:
        problems.append(f"traces: got {names or 'nothing'}, not {SPANS}")
    if any(s.get("gen_ai.conversation.id") != SESSION for s in spans):
        problems.append("traces: a span has another session")
    tokens = sum(int(s.get("gen_ai.usage.output_tokens", 0)) for s in spans)
    if tokens != 2 * OUTPUT:
        problems.append(f"traces: {tokens} output tokens, not {2 * OUTPUT}")
    # Content is off unless someone turns it on.
    if any(text in json.dumps(spans) for text in ("Canary prompt", "Canary reply", "Canary title")):
        problems.append("traces: content was sent although it is off")
    if found := sorted(CONTENT & set().union(*spans)):
        problems.append(f"traces: {', '.join(found)} was sent although content is off")
    return problems


def check_totals(totals):
    wanted = {"turns": 1, "output tokens": 2 * OUTPUT}
    return [f"metrics: {totals[name]:g} {name}, not {value}" for name, value in wanted.items() if totals[name] != value]


# {recipe: what is wrong with what came back}
READ_BACK = {
    "collector": lambda stack: check_spans(otlp_spans(read_file(stack.received / "traces.jsonl"))) + check_totals(collector_totals(stack)),
    "jaeger": lambda stack: check_spans(jaeger_spans(stack)),
    "victoria": lambda stack: (check_spans(victoria_spans(stack))
                               + check_totals(victoria_totals(stack)) + dashboard_names(stack)),
}


def check(recipe, stack, folder):
    wanted = settings(recipe, stack.url)
    signals = [signal for signal in ("traces", "metrics") if f"{signal}-url" in wanted]
    return (send(folder, wanted, signals)
            or wait_for("everything comes back", lambda: READ_BACK[recipe](stack), ARRIVE_SECONDS))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("recipe", choices=RECIPES)
    parser.add_argument("--latest", action="store_true", help="use the newest releases, not the versions in this file")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="stintd-canary-", ignore_cleanup_errors=True) as name:
        folder = Path(name)
        return run(Containers(args.recipe, args.latest, folder), folder, lambda *a: check(args.recipe, *a))


if __name__ == "__main__":
    sys.exit(main())
