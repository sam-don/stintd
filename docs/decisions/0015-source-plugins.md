# 15. One contract for sources, and other packages can add one

2026-12-31. Accepted.

Each built-in agent was named in several lists: its class, its usual folder, the folders inside it,
its live reader, and its variables. Adding an agent meant changing all of them, and nobody could add
one without changing stintd.

**Decision:**

- A source is a class based on `stintd.source.Source`. It covers finding sessions, reading them as
  they grow, live state, which folders to watch, and what `doctor` and the settings need to know.
  Methods that most agents do not need have a default.
- `registry.py` has the only list of built-in sources, written as entry points. Other packages add
  theirs to the entry point group `stintd.sources`, found with `importlib.metadata`. Both are loaded
  the same way, and [decision 2](0002-python-first.md) stays: no dependencies.
- The name of the entry point is the id of the source. So the settings know every id without running
  the code of a package, and a source of a package that is turned off is never loaded, also not to
  change its folders.
- An installed package is used without another question, like a built-in source. Installing it next
  to stintd is the choice.
- A source from a package is wrapped. Whatever it raises becomes an error that stintd already
  handles, and whatever it returns is checked before it is saved, shown, or sent. If anything in a
  session is wrong, that session is not read, and nothing is repaired or guessed.
- The events of a transcript must have its session id, unless the class says that one file holds many
  sessions (`many_sessions`), like a database. An event that two transcripts share belongs to the one
  that the collector reads first: not a helper, not a fork, then by session id. That is not an error,
  because a copied profile has the same session twice.
- `doctor` reports packages that cannot be loaded or that fail, and the service logs them. A command
  that reads sessions names a package that cannot be used, and ends with an error if its answer can be
  incomplete. `stintd events` then only reads files that belong to a source that works, and does not try
  another one. For an error of a package only its type and line are shown, also while it is loaded,
  because the message can quote a prompt. The exceptions are a `SourceError`, whose text is meant for
  the user, and the system's own text for an error number.
- Everything that a package raises is caught, also what is not an `Exception`. Only
  `KeyboardInterrupt` and `GeneratorExit` go on.
- The privacy mode is applied to what a package returns, whether or not the package did so
  ([decision 3](0003-content-off-by-default.md)).
- A package cannot use the id, agent, or name of a built-in source, and its folder cannot overlap one
  that another source reads. An event is recorded once per agent, type, and id, and a file belongs to
  the deepest folder ([decision 7](0007-several-directories-and-one-identity.md)), so either could
  hide what a built-in source reads. When two packages have an entry point with the same name, the one
  whose value (`module:class`) sorts first is used.
- New methods get a default, so older packages keep working. A change that would break them gets a new
  group name, so that they are left out instead of failing.

Considered and not chosen:

- A separate process for each package: it would also survive code that hangs or crashes Python, but it
  needs a protocol for transcripts that grow, and a process that is always there.
- A setting that lists the allowed packages: a second step that adds no safety, because a package
  that is installed there can already run code.
- Wrapping the built-in sources too: they would be checked on every read, and their errors are ours
  to fix. The tests do wrap each of them, on its test data, and expect no difference.

**Cost:** the class, the events, and the helpers named in the guide are now used by others, and are
hard to change. A package runs inside stintd with its rights: the wrapper protects against mistakes,
not against bad intentions, code that never returns, or a crash of Python itself. A new or updated
package needs a restart of the service. Reading a session of a package takes a little longer, because
each value is checked.
