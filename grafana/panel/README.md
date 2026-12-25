# Agent timeline

A Grafana panel that shows one session of a coding agent from top to bottom. Every turn
has a bar, drawn to the same scale, that shows when a model was working and when a tool
was. Click a turn to see its steps, with a subagent's calls under the tool that started
it.

- **Tools** includes the time a tool waits for your permission, because the agents do not
  record that separately.
- While a tool runs, the model call that started it does not count as **Model**. A
  subagent's model calls do.
- It shows titles, prompts, replies and tool data only if you let stintd send them. If they are
  cut short, raise [Tempo's limit](../README.md).
- A turn shows up when it has ended.

## Use it

The [Compose example](../../examples/compose) has it. For your own Grafana, 13.1 or newer:

1. Copy `dist/` to `samdon-agenttimeline-panel` in Grafana's plugin folder, which is
   usually `/var/lib/grafana/plugins`.
2. Set `GF_PLUGINS_ALLOW_LOADING_UNSIGNED_PLUGINS=samdon-agenttimeline-panel`. Grafana
   has not signed the panel.
3. Restart Grafana, and import `../dashboards/stintd-timeline.json`.

## Change it

`npm ci`, then `npm run build` and `npm test`. `dist/` is checked in, so that using the
panel needs no Node. `src/model.ts` works out what to show, and `src/TimelinePanel.tsx`
draws it.
