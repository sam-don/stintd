# Live state from hooks

stintd reads what most agents are doing from their own files. For an agent whose files do not say it, or
for a script of your own, `stintd hook` says it instead. The session then shows up in
`stintd status`, `stintd watch`, and the bar, with `state_source` `hook`.

```bash
stintd hook --agent gemini-cli --session "$id" --state working --pid "$pid"
stintd hook --agent gemini-cli --session "$id" --state blocked --reason permission
stintd hook --agent gemini-cli --session "$id" --end
```

It works whether or not the service runs. It only says what a session is *doing*. For its tokens
and cost, stintd needs [its files](events.md#what-each-agent-records) or [its telemetry](receiver.md).

| Option | Meaning |
|---|---|
| `--agent` | The agent's name in lower case. Use the name it has in `stintd usage`, such as `codex` or `gemini-cli` |
| `--session` | The agent's own id of the session |
| `--stdin` | Take the session and the folder from the JSON that the agent gives its hook. Nothing else in it is kept |
| `--state` | `working`, `blocked`, `idle`, `done`, `error`, or `unknown` |
| `--end` | Instead of `--state`: the session is closed |
| `--reason` | For `blocked`: `permission`, `question`, `approval`, `dialog`, or `other`. For `idle`: `background`, when a command it started still runs |
| `--pid` | The agent's process. When it ends, so does the session |
| `--cwd` | The project folder, as a full path |
| `--ttl` | How many seconds to believe this when nothing new is said, at most 86400 |

What you leave out stays unknown, or stays as it was said before.

## When nothing more is said

An agent can crash, and some have no hook for an interrupted turn. So no state lasts for ever:

| | `working` | `blocked` | Other states |
|---|---|---|---|
| With `--pid` | `unknown` after 1 hour | `unknown` after 12 hours | Until the process ends |
| Without `--pid` | Not listed after 1 hour | Not listed after 1 hour | Not listed after 1 hour |

`--ttl` replaces these times. With `--pid`, every state is then `unknown` after it, also `idle`, `done`,
and `error`.

With `--pid`, a session is gone as soon as its process is. So give it whenever you can. In the
snippets below, `$PPID` is the program that started the shell of the hook, which is the agent. If a
session never shows up, the agent has something in between: leave out `--pid` and try again.

Of several sessions in one process, those that are not working or blocked are shown only until
another one is heard from, because `/clear` and `/resume` go on in the same process.

## Together with what stintd reads itself

Claude Code, GitHub Copilot CLI, Antigravity, Grok Build, and OpenCode **need no hook**. Codex needs one only to show that it
waits for a permission, which is not in its files. If you add a hook anyway, each
session is still shown once, and the agent's own files win. A hook only counts when they say
`unknown`, or when they say `working` and a newer hook says `blocked`. If herdr or T3 Code runs the
session, what they know [comes after that](design.md#herdr-and-t3-code). Turning off a
source does not turn off hooks.

## Snippets

> **Tested in canary.** These follow each agent's official documentation, read on 2027-01-01.
> [`canary/hooks.py`](../canary/hooks.py) runs them in the real agents, at the version in each section, against a fake
> model and without an account. It covers a turn with a tool, a permission that you allow, and where it says so an
> interrupted or a failed turn. A question, a dialog, a tool that fails, `/clear`, and resuming are only
> from documentation. Please [say so](https://github.com/sam-don/stintd/issues) if something does not work.

- They need `stintd` on the `PATH` of the agent. `uvx stintd` works too, but takes longer, and agents wait for their hooks.
- Put them in your own settings, not in those of a project, so that nobody else needs stintd.
  If the file has hooks already, add these to them.
- After you allow a tool, no hook runs until the tool ends. Until then the session can show as `blocked`.
- With several tools at once, one that ends can hide that another still waits.

### Codex

*Tested in canary with Codex 0.180.0, also an interrupted turn.*

stintd reads from Codex's own files whether it works. These hooks add `blocked`, for a permission. Use all of them,
because the later ones say that it no longer waits.

> **After an import, look at `~/.codex/hooks.json`.** When the Codex desktop app imports from Claude Code, it copies
> Claude Code's hooks there too. If the [snippet for Claude Code](#claude-code) was among them, Codex now says
> `--agent claude`, and its sessions can also show up as `claude`. Replace those lines with the ones below, or remove them.

In `~/.codex/hooks.json`. Codex asks you to trust new hooks: open `/hooks`. Until then it skips them, and
`codex exec` does not say so.
([Documentation](https://developers.openai.com/codex/hooks))

```json codex
{
  "hooks": {
    "SessionStart": [{"matcher": "startup|resume|clear|fork", "hooks": [{"type": "command", "command": "stintd hook --agent codex --state idle --stdin --pid $PPID"}]}],
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "stintd hook --agent codex --state working --stdin --pid $PPID"}]}],
    "PermissionRequest": [{"hooks": [{"type": "command", "command": "stintd hook --agent codex --state blocked --reason permission --stdin --pid $PPID"}]}],
    "PostToolUse": [{"hooks": [{"type": "command", "command": "stintd hook --agent codex --state working --stdin --pid $PPID"}]}],
    "Stop": [{"hooks": [{"type": "command", "command": "stintd hook --agent codex --state idle --stdin --pid $PPID"}]}],
    "Interrupt": [{"hooks": [{"type": "command", "command": "stintd hook --agent codex --state idle --stdin --pid $PPID"}]}],
    "SessionEnd": [{"hooks": [{"type": "command", "command": "stintd hook --agent codex --end --stdin"}]}]
  }
}
```

### Gemini CLI

*Tested in canary with Gemini CLI 0.74.1.*

stintd reads the usage from Gemini CLI's own files, but they do not say what a session is doing. So without these
hooks it is missing from `stintd status`. Its [telemetry](receiver.md#gemini-cli), which `stintd init` can turn on in the
same settings, adds usage and not the state, so you need both.

In `~/.gemini/settings.json`. It has no hook for an interrupted turn, so that one shows as `working`
until the next prompt, or for an hour. It cleans the environment of its hooks, so if you moved
`XDG_STATE_HOME`, check that the session shows up.
([Documentation](https://github.com/google-gemini/gemini-cli/blob/main/docs/hooks/reference.md))

```json gemini-cli
{
  "hooks": {
    "SessionStart": [{"hooks": [{"type": "command", "command": "stintd hook --agent gemini-cli --state idle --stdin --pid $PPID"}]}],
    "BeforeAgent": [{"hooks": [{"type": "command", "command": "stintd hook --agent gemini-cli --state working --stdin --pid $PPID"}]}],
    "Notification": [{"matcher": "ToolPermission", "hooks": [{"type": "command", "command": "stintd hook --agent gemini-cli --state blocked --reason permission --stdin --pid $PPID"}]}],
    "AfterTool": [{"hooks": [{"type": "command", "command": "stintd hook --agent gemini-cli --state working --stdin --pid $PPID"}]}],
    "AfterAgent": [{"hooks": [{"type": "command", "command": "stintd hook --agent gemini-cli --state idle --stdin --pid $PPID"}]}],
    "SessionEnd": [{"hooks": [{"type": "command", "command": "stintd hook --agent gemini-cli --end --stdin"}]}]
  }
}
```

### GitHub Copilot CLI

*Tested in canary with GitHub Copilot CLI 1.0.129.*

**You do not need this.** stintd reads the state from Copilot's own files, also when it waits for a permission or an
answer. It is only useful if `stintd status` shows your sessions as `unknown`, for example after an update of Copilot CLI.

In `~/.copilot/hooks/stintd.json`. Do not use `sessionStart`: it only runs with the first prompt, side by side
with `userPromptSubmitted`, and can then hide that the session is working. So a session shows up with its
first prompt. Do not use `preToolUse`: there, any failure of a hook refuses the tool. `permissionRequest`
also runs when nobody has to answer, so this uses `notification`. It has no hook for an interrupted turn.
In a sandboxed session, hooks run in the sandbox too, and may not reach stintd's folder.
([Documentation](https://docs.github.com/en/copilot/reference/hooks-reference))

```json copilot-cli
{
  "version": 1,
  "hooks": {
    "userPromptSubmitted": [{"type": "command", "bash": "stintd hook --agent copilot-cli --state working --stdin --pid $PPID"}],
    "notification": [
      {"type": "command", "matcher": "permission_prompt", "bash": "stintd hook --agent copilot-cli --state blocked --reason permission --stdin --pid $PPID"},
      {"type": "command", "matcher": "elicitation_dialog", "bash": "stintd hook --agent copilot-cli --state blocked --reason question --stdin --pid $PPID"}
    ],
    "postToolUse": [{"type": "command", "bash": "stintd hook --agent copilot-cli --state working --stdin --pid $PPID"}],
    "postToolUseFailure": [{"type": "command", "bash": "stintd hook --agent copilot-cli --state working --stdin --pid $PPID"}],
    "agentStop": [{"type": "command", "bash": "stintd hook --agent copilot-cli --state idle --stdin --pid $PPID"}],
    "sessionEnd": [{"type": "command", "bash": "stintd hook --agent copilot-cli --end --stdin"}]
  }
}
```

### Qwen Code

*Tested in canary with Qwen Code 0.36.0, also a failed turn.*

In `~/.qwen/settings.json`. It has no hook for an interrupted turn. `StopFailure` has no `--pid`, because
Qwen Code runs it from a process that ends right after. Without a terminal (`-p`), `SessionEnd` does not run, and
the session is gone with its process.
([Documentation](https://github.com/QwenLM/qwen-code/blob/main/docs/users/features/hooks.md))

```json qwen-code
{
  "hooks": {
    "SessionStart": [{"matcher": "startup|resume|clear", "hooks": [{"type": "command", "command": "stintd hook --agent qwen-code --state idle --stdin --pid $PPID"}]}],
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "stintd hook --agent qwen-code --state working --stdin --pid $PPID"}]}],
    "PermissionRequest": [{"hooks": [{"type": "command", "command": "stintd hook --agent qwen-code --state blocked --reason permission --stdin --pid $PPID"}]}],
    "PostToolUse": [{"hooks": [{"type": "command", "command": "stintd hook --agent qwen-code --state working --stdin --pid $PPID"}]}],
    "PostToolUseFailure": [{"hooks": [{"type": "command", "command": "stintd hook --agent qwen-code --state working --stdin --pid $PPID"}]}],
    "Stop": [{"hooks": [{"type": "command", "command": "stintd hook --agent qwen-code --state idle --stdin --pid $PPID"}]}],
    "StopFailure": [{"hooks": [{"type": "command", "command": "stintd hook --agent qwen-code --state error --stdin"}]}],
    "SessionEnd": [{"hooks": [{"type": "command", "command": "stintd hook --agent qwen-code --end --stdin"}]}]
  }
}
```

### Claude Code

*Tested in canary with Claude Code 2.1.358, also an interrupted and a failed turn.*

**You do not need this.** stintd reads the state that Claude Code saves itself. It is only useful if
`stintd status` shows your sessions as `unknown`, for example after an update of Claude Code.

It goes in `~/.claude/settings.json`. `Interrupt` needs Claude Code 2.1.335 or newer. Other agents,
such as Grok Build and Copilot CLI, can read Claude Code's settings files too, and then run these hooks in their
own sessions as `claude`. `elicitation_dialog` is a `dialog` here, because Claude Code opens the form of
an MCP server then. Copilot CLI describes it as the agent asking for information, so there it is a `question`.
([Documentation](https://code.claude.com/docs/en/hooks))

```json claude
{
  "hooks": {
    "SessionStart": [{"matcher": "startup|resume|clear|fork", "hooks": [{"type": "command", "command": "stintd hook --agent claude --state idle --stdin --pid $PPID"}]}],
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "stintd hook --agent claude --state working --stdin --pid $PPID"}]}],
    "PreToolUse": [{"matcher": "AskUserQuestion", "hooks": [{"type": "command", "command": "stintd hook --agent claude --state blocked --reason question --stdin --pid $PPID"}]}],
    "PermissionRequest": [{"hooks": [{"type": "command", "command": "stintd hook --agent claude --state blocked --reason permission --stdin --pid $PPID"}]}],
    "Notification": [{"matcher": "elicitation_dialog", "hooks": [{"type": "command", "command": "stintd hook --agent claude --state blocked --reason dialog --stdin --pid $PPID"}]}],
    "PostToolUse": [{"hooks": [{"type": "command", "command": "stintd hook --agent claude --state working --stdin --pid $PPID"}]}],
    "PostToolUseFailure": [{"hooks": [{"type": "command", "command": "stintd hook --agent claude --state working --stdin --pid $PPID"}]}],
    "Stop": [{"hooks": [{"type": "command", "command": "stintd hook --agent claude --state idle --stdin --pid $PPID"}]}],
    "StopFailure": [{"hooks": [{"type": "command", "command": "stintd hook --agent claude --state error --stdin --pid $PPID"}]}],
    "Interrupt": [{"hooks": [{"type": "command", "command": "stintd hook --agent claude --state idle --stdin --pid $PPID"}]}],
    "SessionEnd": [{"hooks": [{"type": "command", "command": "stintd hook --agent claude --end --stdin"}]}]
  }
}
```

### Grok Build, OpenCode, and Antigravity

stintd reads their files. Grok's CLI and SDK do not save that they wait for a permission, and the
[documentation of its hooks](https://docs.grok.com/build/features/hooks) names no event for that
either, so there is no snippet.

### A script or a wrapper

```sh
#!/bin/sh
id="nightly-$$"
say() { stintd hook --agent my-script --session "$id" --cwd "$PWD" "$@" || true; }
trap 'say --end' EXIT
say --state working --pid $$
# ... the work ...
say --state blocked --reason question
# ... after the answer ...
say --state working
```

## For writing your own hook

- The command prints nothing to stdout. It ends with 0, or with 1 and a reason on stderr that does
  not repeat its input. It never ends with 2, which several agents take as "refuse this".
- When hooks run side by side, the one that started last counts.
- `--stdin` knows `session_id`, `sessionId`, and `cwd`. It takes at most 16 MB within 5 seconds.
- There can be 256 sessions at once.
- The command is the interface. The files it writes in `~/.local/state/stintd/live` can change.
  Only you can open them. They hold the values of the options above, when they were said, and nothing
  else, and are never exported.
