# Tempo, Prometheus and Grafana for stintd

Everything you need to see your agents' history on one computer. It needs Docker with
Compose.

```bash
cd examples/compose
docker compose up -d
stintd config set traces-url http://localhost:4318/v1/traces
stintd config set metrics-url http://localhost:9090/api/v1/otlp/v1/metrics
stintd service install
```

Then open <http://localhost:3000>. Grafana can take a minute to start the first time.

- **Old sessions take a few minutes to show up.** The first run sends them as traces. Costs, tokens and turns on the Overview
  count from the moment you install stintd.
- **Only this computer can connect.** Anyone on it can look at the dashboards without a
  password. To change something, sign in as `admin` with the password `admin`, and pick a
  new one.
- **If a port is taken**, choose another one: `GRAFANA_PORT=3001 docker compose up -d`. The
  others are `TEMPO_PORT` and `PROMETHEUS_PORT`.
- Traces are kept for 90 days and metrics for a year.
- `docker compose down` stops it. `docker compose down -v` also deletes the data.
