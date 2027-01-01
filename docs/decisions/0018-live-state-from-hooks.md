# 18. Hooks say what a session does through private files

2027-01-01. Accepted.

Live state comes from the files of each agent. stintd cannot read every agent, and some do not
save that they wait for the user. But many run a command of the user when something happens, and a
wrapper can do the same.

**Decision:**

- `stintd hook` is the interface. It writes one file per session in `stintd/live` in the state folder,
  which only the user can open, and the live view reads that folder like the files of an agent. The
  format of the files is private and can change.
- So it works without the service, needs no address, and nothing listens. Who can write is decided by
  the permissions of the folder, so there is no token. A folder or file that is a link or belongs to
  another user is refused, not followed.
- There is one row for each agent and session id. **An agent's own files win.** A hook only replaces the
  state when they say `unknown`, or when they say `working` and a newer hook says `blocked`. An old
  hook must not hide what the agent itself says now. What herdr and T3 Code know is applied after
  that, as in [the design](../design.md#herdr-and-t3-code). T3 Code also knows when its question was answered,
  so its `working` ends a `blocked` from a hook.
- If the agent's own files say that a process runs one session, a hook that names another session for it is not
  shown. Some agents also run the hooks in the settings of Claude Code, and would appear twice.
- **No state lasts for ever.** A process is known by its id, start time, and boot, and its session goes
  with it. Without a process, a session is listed for an hour. With one, `working` becomes `unknown` after
  an hour and `blocked` after twelve, because an interrupted turn may have no hook. `unknown` is the
  truth then, and `idle` would be a guess. A hook can give its own time, for any state.
- Time is counted from the start of the computer, so setting the clock changes nothing. Of hooks that run side by
  side, the one that started last counts.
- From what an agent gives its hook, only the session id and the folder are kept. Pushed state is never
  exported, and never saved in the database.
- The command is silent on stdout and never ends with 2, because agents read both as a decision.
- stintd does not install hooks. It does not write to an agent's files, and that includes settings.

**Considered, not chosen:**

- *The [OTLP receiver](0016-loopback-otlp-receiver.md).* It is off by default, needs the service, and can be
  reached by other users, so a hook would need the token. It is about usage, which must not be lost,
  and this is about a moment.
- *Writing to the live socket.* Its clients only listen. It needs the service, and what was said before a
  restart would be lost.
- *A file format as the interface.* Every agent would need its own code for locks, order, and process
  start times.
- *The newest word wins.* Hooks run late, side by side, or not at all, and the agent's own files are right
  more often.

**Cost:** each hook starts Python, which took about 0.05 seconds on the computer where this was made. Two
tools at once are one state, so the end of one can hide that the other waits. A tool that runs longer
than an hour shows as `unknown`, unless `--ttl` says otherwise.
