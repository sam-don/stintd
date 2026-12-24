# 1. Build it, and contribute to the others

2026-12-24. Accepted.

Several good projects already watch coding agents. A review of
[AI Observer](https://github.com/tobilg/ai-observer),
[agento11y](https://github.com/grafana/agento11y),
[opentelemetry-hooks](https://github.com/o11y-dev/opentelemetry-hooks),
[hatel](https://github.com/junyeong-ai/hatel),
[agentsview](https://github.com/kenn-io/agentsview),
[agent-mission-control](https://github.com/rgolangh/agent-mission-control), and
[omarchy-claude-sessions](https://github.com/mikaelendale/omarchy-claude-sessions)
did not find one that combines live state, reliable export to a user's own Tempo and
Prometheus, and coverage of less common agents. The review read source and ran none
of it, so it may have missed something.

**Decision:** build stintd under MIT. Reuse compatible code with credit, and send
fixes upstream where our work fills a gap.

**Cost:** some work overlaps, and copied parts must be kept up to date.
