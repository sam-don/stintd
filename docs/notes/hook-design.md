# Design note: `stintd hook` (draft)

For [#13](https://github.com/sam-don/stintd/issues/13). Any agent or wrapper with lifecycle hooks can say what
a session is doing: `stintd hook --agent codex --state working --stdin --pid $PPID`.

**Transport: private files, not a socket or the receiver.** The command writes one small file per session in
`$XDG_STATE_HOME/stintd/live/` (folder `0700`, files `0600`), under a lock, and replaces it in one step. The live view
reads that folder like an agent's own files. So it works in `stintd status` without the service, a restart loses
nothing, and the service sees a change through inotify. The [receiver](../receiver.md) is off by default, reachable by
other users, and about usage. Its token is not needed here, because the folder's permissions decide who can write.
The command is the API. The file format is private.

**State.** `--state` takes the existing states, and `--end` says the session closed. `since` stays the same while state
and reason do. A hook that started earlier never replaces a later one, because agents run hooks side by side.

| `--reason` | With | Waits for |
|---|---|---|
| `permission`, `question`, `approval`, `dialog`, `other` | `blocked` | leave to use a tool, an answer, a yes to a plan, a form, something else |
| `background` | `idle` | nothing: a command it started still runs |

No reason stays unknown.

**Merging.** One row per agent and session id. What the agent's own files say wins, with two exceptions: they say
`unknown`, or they say `working` and a newer hook says `blocked`. Then `state_source` is `hook`. herdr and T3 Code come
after that, as today. A session whose process the agent's own files give to another session is not shown.

**Crashes.** `--pid` is saved with the process start time and the boot, so a killed agent or a reused pid is gone at
once. Time is also limited, as an interrupt may have no hook (`--ttl` changes it):

| | `working` | `blocked` | Others |
|---|---|---|---|
| With `--pid` | `unknown` after 1 hour | `unknown` after 12 hours | until the process ends |
| Without | not listed after 1 hour | not listed after 1 hour | not listed after 1 hour |

**Security.** Nothing listens and nothing is sent or exported. From a hook's JSON only the session id and the folder
are kept. At most 16 MB and 5 seconds of input, 256 sessions, and fixed lengths. Errors never repeat the input. The
command prints nothing to stdout and never exits with 2, because agents read those as an answer or a refusal.

**Snippets, from official docs only.** Codex, Gemini CLI, Copilot CLI, Claude Code, Qwen Code, and a shell wrapper. None has
been tried with the real agent, so they are marked that way. Claude Code, Grok, OpenCode and Antigravity need no hook.
