# Design

Live session state, the [events](events.md) of each agent, the service with its
Unix socket, optional masked content, local history reports, project-path export
options, price overrides, the [OTLP receiver](receiver.md), and the Grafana dashboards
exist so far. The settings app is planned.

```text
 agent files, databases          agent telemetry (OTLP)
          |                               |
          v                               v  loopback only
     +------------------- stintd -------------------+
     | sources -> normalised events -> state.db     |
     |                  |                 |         |
     |            live sessions        outbox       |
     +------------------|-----------------|---------+
            unix socket |                 | OTLP/HTTP
          +-------------+---+             +--> traces: Tempo or any OTLP
          |                 |             +--> metrics: Prometheus or any OTLP
     bar plugin       settings app
```

One service runs per machine, because agents keep their data in local files.
With no backend configured, the live view still works.

## Sources

- Each agent has one source that finds its data and reads from a saved position.
  One failing source does not stop the others.
- Built-in sources and those from [other packages](adding-an-agent.md) follow the same contract, and
  `registry.py` lists both ([decision 15](decisions/0015-source-plugins.md)). What a package raises
  or returns is checked, so it can only break its own sessions. `doctor` says what is wrong.
- Each source has an ordered list of directories. `default` means the built-in
  folder, which environment variables can move. Including `default` adds to that
  folder; leaving it out replaces it.
- Collecting, the live view, and `doctor` use the same list.
- A folder is read once, whatever its name. An event is recorded once per agent,
  type, and id, whichever directory it came from.
- Each agent has **one authoritative input**, its files or one signal of its own
  telemetry, so usage is never counted twice. Files are the default for every agent that
  has a parser. After a change, each input keeps the time in which it was the chosen one
  ([decision 16](decisions/0016-loopback-otlp-receiver.md)).
- Gemini CLI is the one exception. Calls that it makes for itself are in no session file, and its telemetry
  marks them, so those are counted beside the files and nothing else from its telemetry is
  ([decision 20](decisions/0020-gemini-cli-from-its-files.md)).
- The receiver saves what it accepts in files, and one more source reads those.
- Messages are deduplicated by id across files, because a forked session can copy
  its history into a new file.
- Metrics from a directory count from when that directory was first seen. Older
  usage is sent as traces only. An upgrade fills `roots` from the files already
  saved, so those directories keep counting from installation.
- Disabling a source stops reading it. Saved totals and waiting traces are kept.

## Reading files

- Linux reports changes through inotify, so an idle service sleeps. It looks at every
  file once every five minutes in case something was missed, or every ten seconds if
  Linux will not watch all the folders.
- Only new, complete lines of a file are read. A file that was replaced or rewritten is
  read again from the start.
- A session is read when its size or its time of change differs from the last look. That time moves in
  steps, so a session that changed less than two seconds before a look is read again at the next one.
- Databases are opened read-only, in a way that leaves no files beside them.
- stintd never writes what an agent recorded, with one exception: [Gemini CLI's telemetry](receiver.md#gemini-cli), which
  Gemini CLI writes to a file only for stintd. `stintd init` turns that on in Gemini CLI's `settings.json`, after a yes or with
  `--gemini-telemetry`. It keeps a copy and can undo it.
- That file only ever grows, so stintd takes out what it has saved, at the look every five minutes. When no program has the
  file open, which a lease of Linux can tell, it is emptied. Otherwise the space of the part that was read is given back and the
  size stays, so Gemini CLI can go on writing at the end. What is not saved yet is never taken out.
  After each of these stintd forgets what it knew about the file and finds its place again, because one run can end with the
  same bytes as the one before.
- The service keeps no more content in memory than the [mode](#privacy) allows, and only the
  start of long texts. It forgets an event once it is saved.

## Events and tokens

Events are session, turn, model call, tool call, and state change. Token buckets
never overlap: `input`, `cache_read`, `cache_write_5m`, `cache_write_1h`, and
`output`. `reasoning` is part of `output` and shown for information.

Agents disagree about whether input includes cached tokens. Each source converts
to these buckets, so nothing later needs to know which agent it came from.

## Delivery

- What was read, the running totals, the local history, and the traces to send are
  saved in one SQLite transaction, so a crash cannot lose or repeat part of it.
- The database keeps one metadata row per finished turn, model call, and tool call.
  Turns and model calls keep the full project path when the agent records one.
  Titles, prompts, replies, and tool data are never stored in these tables. `null`
  means unknown. The first saved version of an event is kept, and only an unknown
  project can be filled in later.
- An upgrade from an older database fills `roots` first, then clears `files` so
  every session is read again. Events already counted or sent are not counted or
  sent again.
- Traces wait in a queue of up to 64 MB. When it is full, the oldest lose their content. If
  that is not enough, the oldest are dropped and counted.
- A request stays under 1 MB. If a backend says that is too large, it is sent in halves, and
  a single span without its content.
- Metrics need no queue. They are running totals, so the next one that arrives covers
  any that failed.
- After a failure everything waits, longer each time up to five minutes. A batch that
  fails goes behind the others. Only data the backend calls invalid is dropped. A wrong
  address or password keeps it.
- JSON is the default and the only format in the queue. Traces and metrics can each
  use protobuf, converted just before sending. Gzip is a separate choice and comes
  last. Size limits apply to the JSON.
- Until a traces address, path, encoding and compression have accepted a request,
  HTTP 400 or 422 keeps the batch and retries. After that, a batch the backend calls
  invalid is dropped and counted.
- A web page in reply means the address is wrong, so the data is kept. A protobuf
  reply is read as protobuf.
- `stintd doctor` tests each backend with a valid request that has nothing in it, so
  checking never stores anything. After HTTP 400 or 415 it can try the other encoding
  once and say which setting to change. It never changes settings by itself.
- Span ids are derived from the source data, so a retry cannot create duplicates.
- The first run sends old sessions as traces only. Metrics start at installation,
  or old usage would appear as today's. A directory added later counts metrics from
  then.
- Settings, credentials, sources, and `prices.json` are loaded as one snapshot.
  If they are broken at startup, nothing is read or sent. A failed reload keeps the
  last good snapshot. A change to prices only does not reset sending.
- `host.name` and `service.instance.id` are the configured host name. Waiting
  traces take a new identity when it changes. A host name change restarts each
  running total with only the part that was not yet accepted.

## Traces

One trace per turn, joined by `gen_ai.conversation.id`. Attribute names follow a
pinned version of the OpenTelemetry GenAI conventions, which are still changing,
and live in one module.

## Metrics

```text
stintd_tokens_total{agent, client, host, model, orchestrator, type}
stintd_cost_usd_total{agent, client, host, model, orchestrator}
stintd_turns_total{agent, client, host, orchestrator, origin, outcome}
```

`client` is left out when the agent does not say. `orchestrator` is `herdr` or `t3code`, and is
left out when neither is known to have run the agent
([decision 11](decisions/0011-orchestrator-field-and-label.md),
[decision 12](decisions/0012-claude-sdk-client-and-entrypoint-orchestrator.md),
[decision 14](decisions/0014-t3-code-antigravity-folders.md)).
A model with no known price has no cost series. A known zero creates a cost series
of zero. The session id is not a label, because it would grow without limit. Cost is
worked out once, when the call is saved, from the user's `prices.json` when it
matches and otherwise from the bundled price file. New prices apply only to later
calls. Local reports use these saved costs too. Sessions a report reads directly
from transcripts use the current prices, until the service saves them.

## Live state

| Field | Values |
|---|---|
| `state` | `blocked`, `working`, `done`, `idle`, `error`, `unknown` |
| `reason` | `permission`, `question`, `approval`, `dialog`, `background`, `other` |
| `state_source` | `native`, `log`, `herdr`, `t3code`, `hook`, `inferred` |
| `orchestrator` | `herdr`, `t3code`, or `null` when not known |

`state_source` says who told the `state`, and `orchestrator` what runs the agent. They can differ:
a session in herdr whose agent reports nothing to herdr has `orchestrator` `herdr` and
`state_source` `native`.

stintd reads what these agents do from their own files, and installs no hooks. None of this is
documented and it may change, so an unrecognised status is `unknown`.

| Agent | A session is open when | It works when | It is blocked when |
|---|---|---|---|
| Claude Code | The process in `<config>/sessions/<pid>.json` runs | `status` there is `busy` | `status` there is `waiting` |
| Antigravity CLI and app | `presence/<id>.lock` is locked | The last step in its database is not a finished reply | A step has status 9 |
| Codex | `thread-writer-locks/<id>.lock` is locked | Its last turn has no end, or that of a subagent | Only a hook or T3 Code knows |
| Copilot CLI | `session-state/<id>/inuse.<pid>.hold` is locked | Its last turn has no end, or a subagent has none | `permission.requested` has no answer, or the tool `ask_user` has no result |
| Grok Build CLI 2 | `session-writers/<id>.lock` is locked | `grok-started-run` exists | The unfinished tool is `AskQuestion` |
| Grok Build app | It works | Its last turn has no end, and the app runs | A tool of that turn is `pending` |
| Grok Build SDK | It works, or its process has the agent's `store.db` open | Its last run is `RUNNING`, and the process that runs it exists | Only T3 Code knows |
| OpenCode 2 | It works | `time_busy` is after `time_idle`, and OpenCode runs | Its server lists a permission request or a form |

- The kernel lists held locks in `/proc/locks`, so a killed agent never looks alive.
- While a turn runs in the Grok Build app, its status already says `aborted`, in case the
  app crashes. A real cancel also sets a later time.
- Codex does not write down that it waits for the user, so that shows as `working`. [Its hook](hooks.md#codex)
  adds `blocked`. A turn from before its process started was cut off by a crash, and is `idle`.
- A Copilot session has a process id only when the CLI has that one session open. After a fork it has two. A turn from
  before its process started is `idle`, as with Codex.
- Copilot warns before it opens a session that another program has open. If the user goes on, both write to one file, and
  nothing says which of them wrote a row. The session then has no process id, and can show as `idle` when one of them
  ends a turn while the other still works.
- Gemini CLI is not in the table. Its files name no process and hold nothing open, so only [its hooks](hooks.md#gemini-cli)
  say what it does. Its usage is read from its files, and if its telemetry is on, also from that.
- Editors and T3 Code run Codex as a server with many sessions, so such a session has no process id.
- A Grok CLI tool that waits for permission looks the same as one that runs, so it shows as
  `working`.
- An OpenCode or Grok Build app session is only listed during a turn, because they do not
  record which ones are open. If OpenCode runs with a private server, a session that waits shows as
  `working`.
- Grok Build's SDK records the process id of each run with its start time, so a run that was killed
  never looks alive. It does not write down that a tool waits for the user. In T3 Code that is known
  from T3 Code, and elsewhere such a session shows as `working`.
- T3 Code calls Grok Build `cursor`, its old name. It runs it with the SDK.
- To ask OpenCode's server, stintd uses the address and password OpenCode saves for its
  own command. It only sends them to this computer, and only reads.

### Hooks

Any other agent or script can [say what it does](hooks.md) with `stintd hook`
([decision 18](decisions/0018-live-state-from-hooks.md)).

- It writes one file per session in `$XDG_STATE_HOME/stintd/live`, which only the user can open. So it
  works without the service, and the live view reads and watches that folder like any other.
- There is one row per agent and session id. The agent's own files win, unless they say `unknown`, or
  `working` while a newer hook says `blocked`. Then `state_source` is `hook`. In T3 Code, such a session
  is `working` again as soon as T3 Code has the answer.
- A session is gone with its process. Without news, `working` becomes `unknown` after an hour and
  `blocked` after twelve. Without a process, a session is listed for an hour. `--ttl` replaces these
  times, for every state.
- `permission` is for the use of a tool, `question` for an answer, `approval` for a yes to a plan, and
  `dialog` for a form. `background` belongs to `idle`: a command still runs. No reason is unknown.
- What hooks say is never exported and not in the database.

### herdr and T3 Code

Both run agents for the user. stintd only reads their files, and shows each session once.

| | herdr | T3 Code |
|---|---|---|
| Read from | `$XDG_STATE_HOME/herdr-core/default/terminals.json` | `~/.t3/userdata/statev2.sqlite`, or below `$T3CODE_HOME` |
| Which sessions | Those whose process runs in one of its terminals, or has `HC_TERMINAL_SOCKET` or `HERDR_PANE_ID` in its environment | Those whose native session id it keeps |
| Its state counts when | `core.lock` is locked, and the agent is the first one in front | The server in `provider-processes/*.json` runs, with the same start time and boot |
| It replaces the agent's own state | Whenever it is a known one | When the agent's is `unknown`, when T3 Code waits for an answer, or when the run failed |

- herdr does not say which session a terminal shows. It is found from the agent's own
  session list, or from the files the process has open. Two possible answers count as none,
  and a program that only reads a conversation, such as `tail`, is not a session.
- A saved terminal without a start time counts only while herdr-core runs, because its
  process id may belong to another program after a restart.
- Terminals on other computers are skipped, because their process ids mean nothing here.
- When T3 Code itself runs in herdr, the nearest one is the orchestrator. An agent that
  outlived T3 Code is known by `T3CODE_THREAD_ID` in its environment. If its herdr terminal
  has the same value, herdr was started from T3 Code, and herdr is the nearest.
- When something cannot be read, a session has no orchestrator in that look, but what was
  saved about it is kept.
- An app, a server, or a program that uses an SDK can run many sessions in one process, so its process
  says nothing about their orchestrator.
- What an earlier T3 Code server left running is `unknown`, and nothing is shown for a server
  that has stopped.
- A session that only an orchestrator knows is shown when the `default` directory of the
  agent's command line is read. The folder of an app does not count. In T3 Code it is the
  `default` directory of `antigravity-acp` for Antigravity, and of `grok-sdk` for Grok Build.

### The socket

The service listens on `$XDG_RUNTIME_DIR/stintd.sock`, which only the user can open. A
client connects and reads. Each message is one line of JSON:

| Field | Meaning |
|---|---|
| `protocol` | `1`. A client should ignore messages with a number it does not know |
| `number` | Goes up by one with every message |
| `sessions` | The same objects as `stintd status --json` |
| `today` | `day`, and for each of the `agents` its `turns`, `tokens` and `cost_usd`, or `null` |
| `problems` | Agents that could not be read, in words |

- A message holds everything there is to show, so a client needs no history. A slow client
  gets the newest message next, not each one it missed.
- `cost_usd` leaves out calls whose price is not known.
- While no one is connected nothing is read. Otherwise the agents are looked at when their
  files change, when one of their processes ends, and every ten seconds in case something
  was missed. That is at most twice a second.
- The view has a thread of its own. If it fails, collecting goes on.

## Local reports

`stintd usage`, `stintd sessions`, and `stintd show` read the local database
without writing or migrating it. If the database is missing, older, or behind,
they also read the configured sources for sessions that are not saved yet.
Disabled sources keep the history already saved. Days are local calendar days.
Usage belongs to the day a call or turn ended. Tables show folder names, or full
paths when two projects share a name. JSON and CSV keep the full path.

## Privacy

| Mode | What leaves the machine |
|---|---|
| `metadata_only` (default) | Agent, model, tokens, cost, times, tool names, ids, and this computer's name |
| `no_tool_content` | Also session titles, prompts, and replies |
| `full` | Also tool inputs and results |

- Secrets are masked in every mode, but masking is never perfect.
- A Bedrock ARN used as a model name can contain an AWS account id. stintd exports
  the reported model name even in `metadata_only`, and a pricing alias does not hide it.
- A stricter mode also applies to traces already waiting to be sent.
- The project path is kept in the local database for reports on this computer.
  Export is a separate choice: `project-path` is `none` unless you change it.
  `folder` sends `stintd.project.name`, and `full` also sends `stintd.project.path`,
  on turn spans only. A project is never a metric label, a resource attribute, or
  part of a span id. If the project is the home folder, the name is `~`. `/` has
  no name. An unknown project stays unknown.
- A stricter project choice removes what is no longer allowed from traces waiting
  to be sent. A looser one adds nothing to them. Content privacy, project privacy,
  and identity changes are applied to waiting traces together, before sending.
- Settings are checked before each request. If they changed, sending stops and
  they are reloaded. One request already being sent can still use the previous
  setting.
- Prompts, replies, and tool data can still contain paths when content is turned
  on. Local logs and the live feed can contain paths. stintd does not export logs.
- No product telemetry.
- Of what an agent gives its hook, `stintd hook` keeps only the session id and the project folder.
- Incoming telemetry is off by default and accepted from this machine only, never from a web
  page. Of what arrives, only known names and numbers are saved. Content is dropped before it
  reaches the disk unless the mode allows it, and masked first. A stricter mode also removes
  it from what was received earlier. Any user of this machine can send, unless a
  token is set, but not read. Of that token only a hash is saved.
- Passwords, tokens, and secret headers are kept in their own file that only the user
  can read. They are never logged or accepted as a command argument, and are sent only
  to the server they were saved for. A public header is kept in `config.json`, also
  tied to that server. Redirects are not followed.
- A change to the settings files holds a lock, `.settings.lock`, so two commands at once lose nothing.
- Each signal can use a custom CA file. Certificates and host names are always
  verified.
