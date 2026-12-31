# 14. Read Antigravity in T3 Code's folders, and take the orchestrator from them

2026-12-31. Accepted. Supersedes "folder names are never used" in
[decision 11](0011-orchestrator-field-and-label.md) and
[decision 12](0012-claude-sdk-client-and-entrypoint-orchestrator.md), for this one folder.

T3 Code runs Antigravity through its ACP server (`agy acp`), and gives each of its Antigravity
instances a data folder of its own:
`<T3 state>/providers/antigravity/<instance>/antigravity-acp`. The files are the same as the
CLI's. Nothing in them names T3 Code, and stintd did not read them.

The older decisions rule out folder names because a project folder, such as a worktree that
T3 Code made, does not show what ran an agent there. This folder is different. It is not where
the agent worked but where it keeps its own data, it is inside T3 Code's state, and T3 Code makes
it only for the server that it starts.

**Decision:**

- A new source, `antigravity-acp`, has T3 Code's `providers/antigravity` as its folder, below
  `$T3CODE_HOME` when that is set. It is one source for every instance, not one for each. So an
  instance that is made while stintd runs is noticed like any new session, and its metrics count
  from when the source was first read, not from when the instance was noticed.
- `client` is `acp`. `agent` stays `antigravity`, and the model is the one of each step.
- Being in that folder is an exact sign of `t3code`. It is a hint on every turn and model call, as
  in decision 12, so the order stays the same: what was seen live or saved wins, and then the hint.
  "Seen running in neither" wins only for turns and calls that had started by then, as in
  [decision 13](0013-neither-covers-what-had-started.md). The parser leaves `orchestrator` as `null`.
- One server runs all sessions of an instance, so its process says nothing about each, and stintd
  does not look at it. Nothing it does look at can therefore say "neither" about these sessions, so
  the time that decision 13 keeps in memory, and forgets at a restart, does not matter for them.
- In the live view, the sessions that T3 Code has open in Antigravity belong to this source and not
  to `antigravity`. Turning off `antigravity-acp` hides them, and turning off `antigravity` no
  longer does.

**Cost:** if someone starts Antigravity by hand with one of these data folders, it counts as
T3 Code. A folder that a user already added to the `antigravity` source stays there, with `cli` as
its client, until the user removes it.
