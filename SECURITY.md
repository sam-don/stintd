# Security

To report a security issue privately, open a
[GitHub security advisory](https://github.com/sam-don/stintd/security/advisories/new)
or email `security@samdon.dev`.

- **Never include real agent data, tokens, or passwords** in a report. Write a
  made-up example with the same shape.

## What counts as a security issue

- Sending titles, prompts, replies, or tool data when the content mode does not
  allow it.
- Sending a project path or folder name when `project-path` does not allow it.
- Exposing saved credentials or secret headers, logging them, or sending them to a
  different server.
- Turning off certificate or host name checks, or accepting a CA file that holds a
  private key.
- A secret masking bypass for a pattern that `src/stintd/mask.py` aims to cover.
- Making the state database, credentials file, or Unix socket readable by other
  users.
- Writing to an agent's own files or databases. The one exception is the `telemetry` block in Gemini CLI's
  `settings.json`, which `stintd init` changes only after a yes or with `--gemini-telemetry`. Changing it without
  that, changing anything else in it, or turning on `logPrompts` there is an issue.
- `stintd hook` saving anything from its input except the session id and the project folder, or its files being
  readable by other users.
- The OTLP receiver accepting a request from another computer or from a web page, listening on
  another address, taking data without the right token when one is set, or saving content that the
  content mode does not allow.

Full local project paths are stored in the local `state.db`, which only the user
can read (`0600`). Default export mode never sends those paths or their folder
names. `folder` sends the folder name, and `full` also sends the path, on turn
spans only.

The OTLP receiver is off by default. When it is on, any user of the same computer can send usage to
it, unless you set a [token](docs/receiver.md#a-token). They cannot read anything from it. stintd keeps
only a hash of the token, and shows a token it made once.

If content is enabled, prompts, replies, and tool data can still contain paths.
Local logs and the live feed can contain paths. stintd does not export logs.

Secret masking is best-effort and never perfect, which is why content stays off
until you turn it on.
