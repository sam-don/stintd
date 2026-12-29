# Backends

How to connect stintd to the backend you already run. stintd sends OTLP over HTTP, and
traces and metrics each have their own address and settings.

| Backend | Traces | Metrics | Format | Recipe |
| --- | --- | --- | --- | --- |
| [Tempo and Prometheus](#tempo-and-prometheus) | Yes | Yes | JSON or protobuf | tested in canary |
| [OpenTelemetry Collector](#opentelemetry-collector) | Yes | Yes | JSON or protobuf | tested in canary |
| [Jaeger](#jaeger) | Yes | No | JSON or protobuf | tested in canary |
| [VictoriaMetrics and VictoriaTraces](#victoriametrics-and-victoriatraces) | Yes | Yes | Metrics need protobuf | tested in canary |
| [Grafana Cloud](#grafana-cloud) | Yes | Yes | Protobuf preferred | from documentation |
| [Honeycomb](#honeycomb) | Yes | Yes | JSON or protobuf | from documentation |
| [SigNoz](#signoz) | Yes | Yes | Protobuf | from documentation |
| [ClickHouse](#clickhouse) | Through a Collector | Through a Collector | | from documentation |

- **Tested in canary:** the [canary](../canary) sends a made-up turn to the real backend with
  these settings and reads it back, with a pinned version and with the newest one.
- **From documentation:** written from the backend's own documentation, and not tried
  against it. If one is wrong, please open an issue.

After any recipe, run `stintd doctor`. It sends an empty request to each address and says
what to fix. Then run `stintd service install`, if the service is not installed yet.

## Before you start

- **The first run sends past sessions as traces.** A hosted service may charge for them, or
  refuse them because they are old.
- **The trace panels of the [dashboards](../grafana) need Tempo,** because they use TraceQL.
- **Content stays off** unless you turn it on, whichever backend you use.
- **Header values are secret.** `config header set` and `config login` ask for the value, so
  it does not end up in your shell history.
- **A private certificate authority** needs `stintd config set traces-ca-file PATH`, and the
  same for `metrics-ca-file`.
- **Traces wait until an address works.** Until one request has succeeded, stintd keeps
  traces that a backend refuses with HTTP 400, because the cause may be a setting.

## Tempo and Prometheus

*Tested in canary, with JSON, and with protobuf and gzip.*

The [Compose example](../examples/compose) starts both, with Grafana and the dashboards.

```bash
stintd config set traces-url http://localhost:4318/v1/traces
stintd config set metrics-url http://localhost:9090/api/v1/otlp/v1/metrics
```

- Prometheus needs `--web.enable-otlp-receiver`.
- If Tempo has several tenants, name yours with
  `stintd config header set traces x-scope-orgid --public TENANT`. For Mimir, which stores
  metrics, use `metrics` in place of `traces`.

## OpenTelemetry Collector

*Tested in canary, with JSON.*

A Collector can pass the data on to any backend it has an exporter for.

```bash
stintd config set traces-url http://localhost:4318/v1/traces
stintd config set metrics-url http://localhost:4318/v1/metrics
```

The Collector needs a pipeline for each signal. Put your own exporters in place of `debug`:

```yaml
receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
exporters:
  debug:
service:
  pipelines:
    traces: {receivers: [otlp], exporters: [debug]}
    metrics: {receivers: [otlp], exporters: [debug]}
```

- Without a metrics pipeline, it answers metrics with HTTP 404.
- If it asks for a password or token, use `stintd config login traces`, and the same for
  `metrics`.
- stintd cannot send a client certificate. A Collector on your computer can.

## Jaeger

*Tested in canary, with JSON.*

```bash
stintd config set traces-url http://localhost:4318/v1/traces
```

- **Jaeger takes only traces.** Leave `metrics-url` unset, or send metrics somewhere else.
- Without a configuration file, Jaeger listens only on its own `localhost`. To reach it from
  another computer, start it with `JAEGER_LISTEN_HOST=0.0.0.0`. The Docker image already does.

## VictoriaMetrics and VictoriaTraces

*Tested in canary, with protobuf metrics and JSON traces.*

```bash
stintd config set metrics-url http://localhost:8428/opentelemetry/v1/metrics
stintd config set metrics-encoding protobuf
stintd config set traces-url http://localhost:10428/insert/opentelemetry/v1/traces
```

- **VictoriaMetrics accepts only protobuf.** VictoriaTraces accepts both.
- Start VictoriaMetrics with `-opentelemetry.usePrometheusNaming`. Otherwise a metric is called
  `stintd.tokens`, and the dashboards look for `stintd_tokens_total`.
- Both answer a wrong path with HTTP 400, not 404.

## Grafana Cloud

*From documentation:
[setup](https://grafana.com/docs/grafana-cloud/send-data/otlp/send-data-otlp/) and
[formats](https://grafana.com/docs/grafana-cloud/send-data/otlp/otlp-format-considerations/).*

Use the region and instance ID that Grafana Cloud shows for OpenTelemetry. `login` asks for
the token, which needs permission to write traces and metrics.

```bash
stintd config set traces-url https://otlp-gateway-REGION.grafana.net/otlp/v1/traces
stintd config set metrics-url https://otlp-gateway-REGION.grafana.net/otlp/v1/metrics
stintd config login traces --user INSTANCE_ID
stintd config login metrics --user INSTANCE_ID
stintd config set traces-encoding protobuf
stintd config set metrics-encoding protobuf
stintd config set traces-compression gzip
stintd config set metrics-compression gzip
```

- Grafana recommends JSON only for testing with little data.
- The path must include `/otlp`.

## Honeycomb

*From [documentation](https://docs.honeycomb.io/send-data/opentelemetry).*

```bash
stintd config set traces-url https://api.honeycomb.io/v1/traces
stintd config header set traces x-honeycomb-team
stintd config set traces-compression gzip
```

If your plan includes metrics:

```bash
stintd config set metrics-url https://api.honeycomb.io/v1/metrics
stintd config header set metrics x-honeycomb-team
stintd config set metrics-compression gzip
```

- In the EU, the server is `api.eu1.honeycomb.io`.
- Honeycomb Classic also needs a dataset:
  `stintd config header set traces x-honeycomb-dataset --public DATASET`. If you send
  metrics, do the same for `metrics`.

## SigNoz

*From documentation: [Cloud](https://signoz.io/docs/ingestion/signoz-cloud/overview/) and
[self-hosted](https://signoz.io/docs/ingestion/self-hosted/overview/).*

For SigNoz Cloud, with your own region:

```bash
stintd config set traces-url https://ingest.REGION.signoz.cloud:443/v1/traces
stintd config set metrics-url https://ingest.REGION.signoz.cloud:443/v1/metrics
stintd config set traces-encoding protobuf
stintd config set metrics-encoding protobuf
stintd config header set traces signoz-ingestion-key
stintd config header set metrics signoz-ingestion-key
```

- SigNoz Cloud does not document JSON, so this uses protobuf.
- For your own SigNoz, use the [Collector](#opentelemetry-collector) commands with its host
  name. It needs no key.

## ClickHouse

*From documentation.*

ClickHouse does not take OTLP itself. Send to a [Collector](#opentelemetry-collector) that has the
[ClickHouse exporter](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/exporter/clickhouseexporter),
which is in the `contrib` build.
