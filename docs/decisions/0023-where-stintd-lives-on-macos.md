# 23. Where stintd lives on macOS

2027-01-02. Accepted. Supersedes the parts of [decision 5](0005-omarchy-first.md) that say that the service runs on any Linux
with systemd, and that macOS comes later. The rest of that decision stays, also that other desktops come later.

macOS is the second system that stintd runs on, through the layer of [decision 22](0022-one-platform-layer.md). It has no
usual place for most of what Linux has in the XDG folders, and no `XDG_RUNTIME_DIR`. People's settings and history will be
where this says, and other programs will look for the socket there, so moving any of it later means moving their data.

**Decision:**

| | On macOS |
|---|---|
| Settings | `$XDG_CONFIG_HOME/stintd` if set, otherwise `~/Library/Application Support/stintd` |
| State | `$XDG_STATE_HOME/stintd` if set, otherwise `~/Library/Application Support/stintd/state` |
| Socket of the live view | `$XDG_RUNTIME_DIR/stintd.sock` if set, otherwise `<state>/run/stintd.sock` |
| Log of the service | `~/Library/Logs/stintd/stintd.log` |
| Name of the service for launchd | `dev.stintd.agent` |
| Its file | `~/Library/LaunchAgents/dev.stintd.agent.plist` |

- **The XDG variables win when they are set,** so someone who uses them on both systems has one rule. An empty one counts as
  not set, as on Linux. A relative one is used as it is, also as on Linux, so it means another folder for each folder that
  stintd is started in. The XDG specification says to ignore such a value. Both systems would have to change that together.
- **State has a folder of its own.** The service watches the settings folder, and would wake up for its own database.
- **stintd makes `run/`, with mode 0700.** It refuses one that is a link, or that belongs to another user. It does not make a
  folder that `XDG_RUNTIME_DIR` names.
- **A socket path can have at most 103 bytes on macOS.** With a longer one there is no live view, and the log says so, with
  the path and what to do. Collecting goes on. stintd does not choose another place by itself, because a client could not know it.
  The usual path fits for a home folder of up to 46 bytes, such as `/Users/` and a name of 39.
- The log, the name, and its file are fixed here, and used once the service can be installed. Until then `stintd run` works in the
  foreground, and `stintd service`, `init`, and `doctor` say that they do not work on macOS yet
  ([issue 20](https://github.com/Sam-Don/stintd/issues/20)).

Nothing changes on Linux.

**Considered, not chosen:**

- *`~/.config` and `~/.local/state`, as on Linux.* Command-line programs often do this. But Application Support is where a
  Mac keeps the data of programs, and the XDG variables are there for whoever wants the other.
- *The socket in `$TMPDIR`.* It is private to the user and short enough. But every client would have to get the same value, and
  macOS cleans temporary folders.
- *`~/Library/Caches` for the state.* The history cannot be made again once an agent has removed its files.

**Cost:** two systems with two places to explain. The path of the socket is long, so a long home folder needs
`XDG_RUNTIME_DIR`, for the service and for each client.
