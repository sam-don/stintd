# Decisions

Choices that would be hard to reverse, and why they were made. Do not rewrite an
old one. Add a new one that replaces it.

1. [Build it, and contribute to the others](0001-build-and-contribute.md)
2. [Python, standard library only](0002-python-first.md)
3. [Content stays on the machine by default](0003-content-off-by-default.md)
4. [One trace per turn](0004-one-trace-per-turn.md)
5. [Omarchy first](0005-omarchy-first.md)
6. [Metrics are running totals](0006-metrics-are-running-totals.md)
7. [Several directories per source, and one identity per machine](0007-several-directories-and-one-identity.md)
8. [Keep history locally, and keep projects private](0008-local-history-and-project-privacy.md)
9. [Keep OTLP JSON, and convert when sending](0009-otlp-json-convert-when-sending.md)
10. [A cost is fixed when it is saved](0010-cost-fixed-when-saved.md)
11. [Record the orchestrator separately from agent and client](0011-orchestrator-field-and-label.md)
12. [Report Claude Agent SDK runs as sdk and use a T3 Code entrypoint as an orchestrator sign](0012-claude-sdk-client-and-entrypoint-orchestrator.md)
13. [Seen running in neither covers only what had started](0013-neither-covers-what-had-started.md)
14. [Read Antigravity in T3 Code's folders, and take the orchestrator from them](0014-t3-code-antigravity-folders.md)
15. [One contract for sources, and other packages can add one](0015-source-plugins.md)
16. [Receive OTLP on loopback, and count each agent from one input](0016-loopback-otlp-receiver.md)
17. [Grok Build is one agent, whatever its parts are called](0017-grok-build-is-one-agent.md)
18. [Hooks say what a session does through private files](0018-live-state-from-hooks.md)
19. [Read Codex from its files, and count it from them](0019-codex-from-its-files.md)
20. [Read Gemini CLI from its files, and its helper calls from its telemetry](0020-gemini-cli-from-its-files.md)
21. [Read GitHub Copilot CLI from its files, and do not convert its credits](0021-copilot-cli-from-its-files.md)
22. [One platform layer, and `proc` is opaque](0022-one-platform-layer.md)
23. [Where stintd lives on macOS](0023-where-stintd-lives-on-macos.md)
