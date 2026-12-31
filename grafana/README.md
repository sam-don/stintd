# Dashboards

| Dashboard | Shows |
| --- | --- |
| Overview | Cost, turns and tokens, by agent, by orchestrator and over time, and the latest turns |
| Models and cost | Usage by model and by client, cost by orchestrator, and the models without a known price |
| Tools and speed | The most used, failing and slowest tools, and how long calls and turns take |
| Session | One session: its cost, tools and turns, and the trace of a turn |
| Timeline | One session, turn by turn, and where the time went. Needs the [panel](panel) |

Overview and Models and cost can be filtered by orchestrator, the program that ran the agent:
`herdr`, `t3code`, or `unknown`. Unknown is everything without that label, including all usage
from before stintd recorded it, so All shows the same totals as before. Tools and speed has no
such filter, because tool spans do not say what ran their agent.

The [Compose example](../examples/compose) has them set up. To use them in your own
Grafana, import the files in `dashboards/` and choose your Prometheus and Tempo at the top
of the page. They were made with Grafana 13.1, Tempo 3.1 and Prometheus 3.17.

- Set **Scrape interval** to `60s` in the settings of your Prometheus data source, because
  stintd sends once a minute.
- Tempo files spans that arrive more than two minutes late under the wrong time, so the old
  sessions that the first run sends go missing from Tools and speed. It also refuses charts
  of more than a day and lists of more than a week.
  [tempo.yaml](../examples/compose/tempo.yaml) raises these limits.
- If you [turn on content](../README.md), Tempo cuts prompts, replies and tool data at 2 KB and
  refuses turns over 5 MB. [tempo.yaml](../examples/compose/tempo.yaml) raises
  `max_attribute_bytes` and `max_bytes_per_trace`.
- Costs are what the tokens would cost at public API prices, or at the user's own prices, not what you pay.

The files are made by `build.py`. Change that, and run `python3 grafana/build.py`.

## Screenshots

### Overview

![stintd Overview dashboard in Grafana](../docs/overview.png)

### Models and cost

![stintd Models and cost dashboard in Grafana](../docs/models.png)

### Tools and speed

![stintd Tools and speed dashboard in Grafana](../docs/tools.png)

### Session

![stintd Session dashboard in Grafana](../docs/session.png)

### Timeline

![stintd Timeline dashboard in Grafana](../docs/timeline.png)
