# 16. Receive OTLP on loopback, and count each agent from one input

2026-12-31. Accepted.

Some agents cannot be read from files, and scripts have none. Many can send OpenTelemetry
data. Taking it adds a second way in, and with it the risk of counting a request twice. Agents
make that worse, because they repeat a request in several signals: Claude Code sends it as a
span, a log event, and metrics, and Gemini CLI even as two log records.

**Decision:**

- The service has an optional OTLP/HTTP receiver, off by default. It binds to `127.0.0.1` and
  `::1`, and the address cannot be changed. It takes protobuf and JSON, with or without gzip,
  and uses only the standard library.
- **Each agent has one input: `files`, `traces`, `logs`, `metrics`, or `off`.** A signal is an
  input of its own, because "files or OTLP" would still count a request three times. An agent
  with a file parser uses `files` until the user says otherwise. Codex and Gemini CLI use
  `logs`, all others `traces`.
- A change is saved with its time. An event counts only if it lies entirely within a time when
  its input was the chosen one. So no request counts twice after a change, whatever is read
  again.
- Data from another input is accepted, dropped, and named in the OTLP partial success. An
  error would make the sender repeat it for ever.
- The receiver only checks, reduces, masks, and appends rows to private files. A source reads
  those files like those of any agent. So the store, the history, prices, privacy, and export
  are the same code, and only the main thread uses the database.
- That source follows the contract of [decision 15](0015-source-plugins.md) and is in the same list
  as the other built-in ones. Two things differ. Its events name their own agents and the input they
  came by (`many_agents`), which a package may not do, because it could then speak for any agent. And
  it has no place in the settings of sources: the receiver has its own switch, and stintd chooses the
  folder.
- An agent whose files a package reads uses `files`, like a built-in one, and keeps doing so when the
  package is turned off or removed. If telemetry of that agent was saved before the package came,
  that time stays with the telemetry.
- The answer is sent after the rows are on the disk. Ids come from the trace and span, or from
  the content of a log record or data point, so a repeated request changes nothing. The input
  and output of one metric period share an id, because they can come in separate requests. A
  period with only one of them is held back until its file has been quiet for ten minutes,
  counted from when something last arrived and not from the end of the period.
- **A saved half can be completed later, once.** It is the only saved event that ever changes.
  Its row in the history gets the missing tokens, and the counters and days get only the
  difference. A backend gets the difference as a span of its own, because the first span may
  already be there. So every sum is right, but that period has two spans.
- One trace is one turn, as in [decision 4](0004-one-trace-per-turn.md). `invoke_agent` spans
  give the turn and never tokens. Of nested spans for one request, the innermost counts.
- Attributes are read by their GenAI names. Agents that use others have a small table each.
  What is not given stays unknown. Usage from metrics has no price, because it does not say
  what the cache read. A cache write without a duration has none if the model's price depends
  on it, which is so for every such call in Claude Code's spans.
- Ids that stintd makes start with `otlp:` and are not exported as the agent's own, because
  the conventions forbid made-up conversation ids.
- What carries stintd's own scope is ignored, and its own address is refused as a backend, so
  nothing goes round in a loop.

**Considered, not chosen:**

- *Matching requests across inputs by id.* Not every agent has the same id in its files and in
  every signal, metrics have none, and a wrong match loses or repeats usage without a sign.
- *Writing to the database from the receiver.* It needs a second path for prices, privacy, and
  history, and locks between threads. It would also lose what arrives while a long history is
  read.
- *Port 4318.* The Compose example and a local Collector use it.
- *A token.* Many exporters can send a header, but any program that can read the agent's
  settings could read it too. It can be added without breaking anything.
- *Cumulative metrics.* The first value after a start covers an unknown time, and a missed
  reset counts twice.
- *gRPC.* It needs HTTP/2, which the standard library does not have.

**Cost:** other users of the same computer can send made-up usage. A request that runs while
the input changes is not counted. A program that describes Claude's requests under its own
name is still a second agent, and the user has to turn one off. Several requests of an agent
below one caller's trace are one turn. Received rows use up to 256 MB for a day. The names in
the agents' tables can change with a new version.
