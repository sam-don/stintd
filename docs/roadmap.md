# Roadmap

Each step is useful by itself.

- [ ] **0. Set up.** Public repository, CI, and a baseline to compare against.
- [x] **1. One service.** Claude Code and OpenCode, saved state, reliable OTLP
  delivery, and a systemd user unit. *Done when* stopping the service or the
  backend loses and duplicates nothing.
  - [x] `stintd status` for Claude Code
  - [x] [Event format](events.md) and Claude Code transcript parser
  - [x] Saved state and outgoing queue in SQLite
  - [x] OTLP traces and metrics, sent once with `stintd sync`
  - [x] Reading only the new part of a file, and watching for changes
  - [x] The service, its settings, and passwords
  - [x] `stintd doctor`, to show whether sending works
  - [x] Claude Desktop and Cowork folders
  - [x] OpenCode 2
- [ ] **2. More agents.** Marked experimental, because their formats are undocumented.
  - [x] Antigravity CLI
  - [x] Grok Build CLI 2
  - [x] The Antigravity and Grok Build desktop apps
  - [x] Their live state in `stintd status`
  - [x] T3 Code and herdr
  - [x] Antigravity's ACP server, as T3 Code runs it
  - [x] Local agents of Grok Build's SDK (`@cursor/sdk`), as T3 Code runs them
  - [x] OpenAI Codex, also its desktop app
  - [x] GitHub Copilot CLI
  - [x] Gemini CLI, with its live state from hooks, and the calls that its files leave out from its telemetry
- [x] **3. Grafana.** Dashboards, a timeline panel, and a Compose example that works
  on a clean machine.
  - [x] Dashboards
  - [x] The Compose example
  - [x] The timeline panel
- [ ] **4. Omarchy bar plugin.** In its own repository, `omarchy-stintd`, because
  Omarchy installs a plugin from the root of a repository.
  - [x] A socket that tells what every agent is doing, as it changes
  - [x] The bar item, with live sessions and today's usage
  - [x] Going to the window of a session
- [x] **Sending content, as an option.** Comes before the settings app. It stays off
  unless the user turns it on.
  - [x] A setting for the modes in the [design](design.md#privacy), and session titles
  - [x] Masking secrets, before any content can leave the computer
  - [x] Content from every agent, not only Claude Code
  - [x] Titles, prompts, replies and tool details in the timeline panel
- [x] **Receiving telemetry.** Any program on this computer that sends OpenTelemetry data, such as
  another agent or a script, counted once. See [the receiver](receiver.md).
- [x] **Live state from hooks.** Any agent or script with hooks can show what it is doing. See
  [hooks](hooks.md).
- [ ] **5. Settings app.** *Done when* a new user gets from install to first trace
  without editing a file.
- [ ] **6. First release.**

Later: a tray icon for other desktops, and macOS.
