# Dashboards

| Dashboard | Shows |
| --- | --- |
| Overview | Cost, turns and tokens, by agent and over time, and the latest turns |
| Models and cost | Usage by model and by client, and the models without a known price |
| Tools and speed | The most used, failing and slowest tools, and how long calls and turns take |
| Session | One session: its cost, tools and turns, and the trace of a turn |
| Timeline | One session, turn by turn, and where the time went. Needs the [panel](panel) |

The [Compose example](../examples/compose) has them set up. To use them in your own
Grafana, import the files in `dashboards/` and choose your Prometheus and Tempo at the top
of the page. They were made with Grafana 13.1, Tempo 3.1 and Prometheus 3.17.

- Set **Scrape interval** to `60s` in the settings of your Prometheus data source, because
  stintd sends once a minute.
- Tempo files spans that arrive more than two minutes late under the wrong time, so the old
  sessions that the first run sends go missing from Tools and speed. It also refuses charts
  of more than a day and lists of more than a week.
  [tempo.yaml](../examples/compose/tempo.yaml) raises these limits.
- Costs are what the tokens would cost at public API prices, not what you pay.

The files are made by `build.py`. Change that, and run `python3 grafana/build.py`.
