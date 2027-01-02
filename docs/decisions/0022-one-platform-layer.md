# 22. One platform layer, and `proc` is opaque

2027-01-02. Accepted.

stintd runs on Linux only. What it asks of Linux was spread over several modules: `/proc` for processes and locks, and
the clock that goes on while the computer sleeps. macOS has none of these files, and is next
([issue 20](https://github.com/Sam-Don/stintd/issues/20)).

**Decision:**

- **`stintd.platforms` is the only place that asks the operating system about processes, locks, and the boot.** It has one
  interface, and one module for each system. The module of this system is the only one that is loaded, because
  `stintd hook` runs before and after every tool of an agent.
- **`proc` is opaque.** `Source.live(proc=PROC)` and the functions of `stintd.processes` keep their form, so a
  [source of another package](0015-source-plugins.md) works as before. A source passes `proc` on and does not look into it.
  On Linux it is still `/proc`, and a path still means a folder like it, which the tests use on every system.
- **A lock can be held by nobody knows whom.** `Held(pid=None)` means that a file is locked, and that the system does not say
  by which process. macOS can answer like that. Such a session is open, so it is shown, without a process id. Whether its
  turn was cut off is then unknown too.
- **The start of a process has two forms.** `start` gives a text that is only compared with another answer of `start`.
  `same_start` compares the process with what Claude Code wrote down, in the form it uses on that system. On Linux both are
  clock ticks. On macOS Claude Code writes a date. `same_start` is `None` when that text cannot be read, which is not the
  same as another process.
- A system without a module fails when something is asked of it, with `Unsupported`. That is an `OSError`, so one agent does
  not hide the others.
- What a system hides is unknown, not empty. `environment` is `None` then.

Nothing changes on Linux. Watching files, the folders, the socket, and the service come into the same layer next
([issue 19](https://github.com/Sam-Don/stintd/issues/19)). What macOS answers gets its own decision.

**Considered, not chosen:**

- *`if sys.platform` where it is needed.* Each agent would have to get it right, and so would each source of another package.
- *`psutil`.* It is a dependency ([decision 2](0002-python-first.md)), and does not say who holds a lock.
- *Giving sources an object in place of a path.* It is cleaner, and breaks sources that look into `/proc` themselves. On
  Linux those still work.

**Cost:** one more step between a source and the system. A source that looks into `proc` itself works on Linux only, and
nothing warns about it. The kernel can leave out a lock while others come and go, which this does not change
([issue 69](https://github.com/Sam-Don/stintd/issues/69)).
