"""Run the real agents with the snippets of docs/hooks.md, and check what their hooks say.

    python3 canary/hooks.py [codex] [gemini-cli] [copilot-cli] [claude] [qwen-code]
    python3 canary/hooks.py --install FOLDER [agent ...]   # the pinned versions, with npm
    python3 canary/hooks.py --bin FOLDER [agent ...]       # run what --install put there

Each run gets an empty home folder, a made-up key, and a fake model on this computer. The fake
model is also the proxy, and refuses every other server. `ssh` is refused too. An agent can still go
around both, so a run fails when one of its processes has a connection to another computer. Your own
sessions, settings and passwords are neither read nor changed. An agent that is not installed fails,
unless none were named.

The `stintd` on the agent's PATH notes each call, and then runs the real command.
"""

import argparse
import fcntl
import ipaddress
import json
import os
import pty
import re
import select
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import fake_model  # noqa: E402
from agents import PROMPT, SOURCE, clean_environment, running_in, stop_leftovers, write  # noqa: E402

DOCS = Path(__file__).parents[1] / "docs" / "hooks.md"
# For each agent, the version to test and the hash of every package that it needs.
PINNED = Path(__file__).parent / "pinned"
# It changes something, so that agents ask first. The file shows that it really ran.
MADE = "tweet.txt"
COMMAND = f"touch {MADE}"
TIMEOUT_SECONDS = 30
# An agent can draw a question a moment before it listens to the keys.
KEY_SECONDS = 2
DRAW_SECONDS = 0.3
# An agent can write its own files just after its hook.
SETTLE_SECONDS = 5
ENTER, ESCAPE, CLEAR_LINE = "\r", "\x1b", "\x15"

IDLE, WORKING, ASKS, FAILED, END = "idle", "working", "blocked:permission", "error", "end"
# What happens in each way to run an agent.
TURN = [IDLE, WORKING, WORKING, IDLE, END]
ALLOWED = [IDLE, WORKING, ASKS, WORKING, IDLE, END]


def codex(home, url, way):
    write(home / ".codex/config.toml", f"""
model = "gpt-5.5"
model_provider = "canary"
approval_policy = "{'on-request' if way in INTERACTIVE else 'never'}"
sandbox_mode = "{'read-only' if way in INTERACTIVE else 'danger-full-access'}"
check_for_update_on_startup = false
[model_providers.canary]
name = "Canary"
base_url = "{url}/v1"
env_key = "CANARY_KEY"
wire_api = "responses"
[projects."{home / 'work'}"]
trust_level = "trusted"
# Or it first asks whether to use a newer model.
[notice.model_migrations]
"gpt-5.5" = "gpt-6-sol"
[analytics]
enabled = false
""")
    trust = [] if way == "untrusted" else ["--dangerously-bypass-hook-trust"]
    start = ["exec", "--skip-git-repo-check"] if way in ("headless", "untrusted") else []
    return [*start, *trust, PROMPT], {"CANARY_KEY": "canary"}


def gemini(home, url, way):
    how = ["--approval-mode", "yolo", "-p"] if way == "headless" else ["--approval-mode", "default", "-i"]
    # The fake model ignores this name. It is pinned only so that Gemini CLI does not pick one itself.
    return ["-m", "gemini-3.5-flash-lite", *how, PROMPT], {"GEMINI_API_KEY": "canary", "GOOGLE_GEMINI_BASE_URL": url}


def copilot(home, url, way):
    write(home / ".copilot/config.json", {"trusted_folders": [str(home / "work")]})
    how = ["--allow-all-tools", "-p"] if way == "headless" else ["-i"]
    return [*how, PROMPT], {"COPILOT_PROVIDER_BASE_URL": f"{url}/v1", "COPILOT_PROVIDER_API_KEY": "canary",
                            "COPILOT_MODEL": "gpt-5.5", "COPILOT_OFFLINE": "true"}


def claude(home, url, way):
    write(home / ".claude.json", {"hasCompletedOnboarding": True, "projects": {
        str(home / "work"): {"hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True}}})
    how = ["--allowedTools", "Bash", "-p"] if way == "headless" else ["--permission-mode", "default"]
    return ["--model", "claude-haiku-4-5-20251001", *how, PROMPT], {
        "ANTHROPIC_BASE_URL": url, "ANTHROPIC_AUTH_TOKEN": "canary", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}


def qwen(home, url, way):
    how = ["--approval-mode", "yolo", "-p"] if way == "headless" else ["--approval-mode", "default", "-i"]
    return [*how, PROMPT], {"OPENAI_BASE_URL": f"{url}/v1", "OPENAI_API_KEY": "canary", "OPENAI_MODEL": "canary-model"}


@dataclass(frozen=True)
class Agent:
    command: str
    # Where the docs say that the snippet goes, and what else must be in that file.
    file: str
    prepare: object
    # {way to run it: what its hooks must say, in this order}
    ways: dict
    leave: str = "/quit"
    settings: dict = None
    # {way: what `stintd status` shows}, when it is not what the hooks say.
    shown: dict = None
    # Where `stintd status` has the state from.
    source: str = "hook"
    # {way: how many more times it can say the end}
    more_ends: dict = None
    # The only script of a package that --install runs.
    script: str = None

    @property
    def version(self):
        [version] = json.loads((PINNED / self.command / "package.json").read_text(encoding="utf-8"))["dependencies"].values()
        return version


AGENTS = {
    "codex": Agent("codex", ".codex/hooks.json", codex, {
        "headless": TURN, "permission": ALLOWED, "interrupt": [IDLE, WORKING, ASKS, IDLE, END], "untrusted": []}),
    "gemini-cli": Agent("gemini", ".gemini/settings.json", gemini, {
        "headless": TURN, "permission": ALLOWED}, settings={
            "security": {"auth": {"selectedType": "gemini-api-key"}, "folderTrust": {"enabled": False}},
            "privacy": {"usageStatisticsEnabled": False}, "general": {"enableAutoUpdate": False}},
        # It has one cleanup for the program and one for the screen, which can run again when the screen closes.
        more_ends={"permission": 2}),
    # It has no hook that runs before the first prompt.
    "copilot-cli": Agent("copilot", ".copilot/hooks/stintd.json", copilot, {
        "headless": TURN[1:], "permission": ALLOWED[1:]}, leave="/exit", source="native"),
    "claude": Agent("claude", ".claude/settings.json", claude, {
        "headless": TURN, "permission": ALLOWED, "interrupt": [IDLE, WORKING, ASKS, IDLE, END],
        # An agent's own files win, and those of Claude Code say idle after an error.
        "error": [IDLE, WORKING, FAILED, END]}, leave="/exit", shown={"error": IDLE}, source="native",
        # It only puts the program, which is a package of its own, in the place where npm expects it.
        script="@anthropic-ai/claude-code/install.cjs"),
    "qwen-code": Agent("qwen", ".qwen/settings.json", qwen, {
        # Without a terminal it says nothing at the end. The session is gone with its process.
        "headless": TURN[:-1], "permission": ALLOWED, "error": [IDLE, WORKING, FAILED, END]}, settings={
            "security": {"auth": {"selectedType": "openai"}}, "privacy": {"usageStatisticsEnabled": False},
            "general": {"enableAutoUpdate": False}}),
}
# These need a terminal. Without one, agents refuse or hide a tool that needs a permission, and Claude Code
# says nothing when a turn fails.
INTERACTIVE = ("permission", "interrupt", "error")

# Stands in for `stintd`. It changes nothing in the environment but the way to find stintd, so an agent that hides
# HOME or XDG_STATE_HOME from its hooks is found out. The real command does not run then, or it could write to
# your own folder.
STAND_IN = """#!{python}
import fcntl, json, os, subprocess, sys, time
def now():
    # The clock that `stintd hook` uses too.
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)
began, given, arguments = now(), sys.stdin.buffer.read(), sys.argv[1:]
lost = [name for name, value in {expected!r}.items() if os.environ.get(name) != value]
code, output, live = None, b"", []
if not lost:
    done = subprocess.run([sys.executable, "-m", "stintd", *arguments], input=given, capture_output=True,
                          env={{**os.environ, "PYTHONPATH": {source!r}}})
    code, output = done.returncode, done.stdout + done.stderr
    sys.path.insert(0, {source!r})
    from stintd import hook
    live = [vars(push.session) for push in hook.read()]
ended = now()
def parents(one):
    found = []
    try:
        while one > 1:
            found.append(one)
            with open(f"/proc/{{one}}/stat") as about:
                one = int(about.read().rpartition(")")[2].split()[1])
    except OSError:
        # It has just ended.
        pass
    return found
pid = arguments[arguments.index("--pid") + 1] if "--pid" in arguments[:-1] else ""
try:
    about = json.loads(given)
except ValueError:
    about = None
about = about if isinstance(about, dict) else {{}}
line = {{"began": began, "ended": ended, "arguments": arguments, "code": code, "output": output.decode(errors="replace"),
        "lost": lost, "event": about.get("hook_event_name"), "session": about.get("session_id") or about.get("sessionId"),
        "parents": parents(int(pid)) if pid.isdecimal() else [], "live": live}}
with open({log!r}, "a") as log:
    fcntl.flock(log, fcntl.LOCK_EX)
    log.write(json.dumps(line) + "\\n")
sys.stdout.buffer.write(output)
sys.exit(1 if code is None else code)
"""

# Claude Code looks for its plugins with ssh, which knows no proxy, and finds your real keys without HOME.
NO_SSH = """#!/bin/sh
echo "ssh $*" >> {log}
exit 255
"""


def isolated(home, url):
    """An environment in which an agent finds nothing of yours, and no way out but the fake model."""
    no_ssh, runtime = home / "bin" / "ssh", home / "run"
    write(no_ssh, NO_SSH.format(log=shlex.quote(str(home / "ssh.log"))))
    no_ssh.chmod(0o755)
    runtime.mkdir(mode=0o700)
    nearby = "127.0.0.1,localhost"
    return {**clean_environment(home), "PATH": f"{no_ssh.parent}:{os.environ['PATH']}",
            "XDG_STATE_HOME": str(home / "state"), "XDG_RUNTIME_DIR": str(runtime),
            # Node only looks at the proxy when it is told to.
            "NODE_USE_ENV_PROXY": "1", "NO_PROXY": nearby, "no_proxy": nearby,
            **{name: url for proxy in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY") for name in (proxy, proxy.lower())},
            # Without this, libraries look for the keyring of this user in /run.
            "DBUS_SESSION_BUS_ADDRESS": "disabled:",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
            "GIT_SSH_COMMAND": shlex.quote(str(no_ssh)), "GIT_CEILING_DIRECTORIES": str(home)}


def _away(line):
    """(inode, address) of a line in /proc/net, or None if it does not lead to another computer."""
    parts = line.split()
    address, port = parts[2].split(":")
    raw = bytes.fromhex(address)
    # Each group of four bytes is in the order of the processor.
    there = ipaddress.ip_address(b"".join(int.from_bytes(raw[n:n + 4], sys.byteorder).to_bytes(4, "big") for n in range(0, len(raw), 4)))
    there = getattr(there, "ipv4_mapped", None) or there
    return None if there.is_loopback or there.is_unspecified else (parts[9], f"{there}:{int(port, 16)}")


class Watch(threading.Thread):
    """Notes the connections to other computers of the processes in a home folder. It can miss a very short one."""

    def __init__(self, home):
        super().__init__(daemon=True)
        self.home, self.found, self.over = home, set(), threading.Event()

    def look(self, seen):
        away = {}
        for kind in ("tcp", "tcp6", "udp", "udp6"):
            try:
                lines = Path("/proc/net", kind).read_text().splitlines()[1:]
            except OSError:
                continue
            away |= dict(filter(None, map(_away, lines)))
        # Looking through all processes takes longer, so only when there is something new.
        if away.keys() <= seen:
            return
        for pid in running_in(self.home):
            try:
                name = Path(f"/proc/{pid}/comm").read_text().strip()
                for link in Path(f"/proc/{pid}/fd").iterdir():
                    inode = os.readlink(link).removeprefix("socket:[").removesuffix("]")
                    if inode in away:
                        self.found.add(f"{name} to {away[inode]}")
            except OSError:
                continue
        seen |= away.keys()

    def run(self):
        seen = set()
        while not self.over.wait(0.02):
            self.look(seen)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.over.set()
        self.join()


def snippets():
    """{agent: the JSON that the docs say to paste}"""
    found = re.findall(r"^```json (\S+)\n(.*?)^```$", DOCS.read_text(encoding="utf-8"), re.M | re.S)
    return {agent: json.loads(text) for agent, text in found}


def said(call):
    """What one call of `stintd hook` says, such as `blocked:permission`."""
    arguments = call["arguments"]
    if "--end" in arguments:
        return END
    value = lambda name: arguments[arguments.index(name) + 1] if name in arguments else None
    return ":".join(filter(None, (value("--state"), value("--reason"))))


class Terminal:
    """A program in a terminal of its own, which answers what programs ask a terminal."""

    ANSWERS = {b"\x1b[6n": b"\x1b[1;1R", b"\x1b[c": b"\x1b[?62;22c", b"\x1b[0c": b"\x1b[?62;22c",
               b"\x1b]10;?": b"\x1b]10;rgb:ffff/ffff/ffff\x1b\\", b"\x1b]11;?": b"\x1b]11;rgb:0000/0000/0000\x1b\\"}

    QUESTION = re.compile(b"|".join(map(re.escape, ANSWERS)))
    LONGEST = max(map(len, ANSWERS))

    def __init__(self, command, cwd, environment):
        self.shown, self.pending = b"", b""
        self.master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
            # It becomes the command, so the process id stays the same.
            self.process = subprocess.Popen(["setsid", "--ctty", *command], cwd=cwd, env=environment,
                                            stdin=slave, stdout=slave, stderr=slave)
        except BaseException:
            self.close()
            raise
        finally:
            os.close(slave)

    def read(self, seconds=0.1):
        """Take what it shows for a while, and answer its questions."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if not select.select([self.master], [], [], left)[0]:
                return
            try:
                piece = os.read(self.master, 1 << 16)
            except OSError:
                piece = b""
            if not piece:
                # The program has ended.
                time.sleep(left)
                return
            self.take(piece)

    def take(self, piece):
        self.shown += piece
        self.pending += piece
        answered = 0
        for question in self.QUESTION.finditer(self.pending):
            self.press(self.ANSWERS[question.group()])
            answered = question.end()
        # The rest can be the beginning of a question.
        self.pending = self.pending[answered:][1 - self.LONGEST:]

    def press(self, keys):
        try:
            os.write(self.master, keys if isinstance(keys, bytes) else keys.encode())
        except OSError:
            pass

    def text(self):
        text = re.sub(rb"\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b[\[?0-9;<>=]*[A-Za-z]|\x1b.", b" ", self.shown)
        return re.sub(r"\s{2,}", "\n", text.decode(errors="replace"))

    def close(self):
        os.close(self.master)


class Run:
    """One agent, run in one way in a home folder of its own."""

    def __init__(self, name, way, binary, home):
        self.name, self.way, self.binary, self.home = name, way, binary, home
        self.agent = AGENTS[name]
        self.log, self.work = home / "calls.jsonl", home / "work"
        self.found, self.status, self.requests = [], None, []
        self.pid, self.details = None, ""

    def calls(self):
        """What the hooks did so far, in the order in which they began."""
        try:
            with self.log.open(encoding="utf-8") as log:
                fcntl.flock(log, fcntl.LOCK_SH)
                lines = log.readlines()
        except FileNotFoundError:
            return []
        return sorted(map(json.loads, lines), key=lambda call: call["began"])

    def prepare(self, url):
        environment = isolated(self.home, url)
        self.work.mkdir()
        # Some agents treat a folder that is no repository as a mistake.
        subprocess.run(["git", "init", "--quiet"], cwd=self.work, env=environment, check=True)
        write(self.home / self.agent.file, {**(self.agent.settings or {}), **snippets()[self.name]})
        stand_in = self.home / "bin" / "stintd"
        write(stand_in, STAND_IN.format(python=sys.executable, source=str(SOURCE), log=str(self.log),
                                        expected={name: environment[name] for name in ("HOME", "XDG_STATE_HOME")}))
        stand_in.chmod(0o755)
        arguments, more = self.agent.prepare(self.home, url, self.way)
        environment |= more
        if self.way in INTERACTIVE:
            environment["TERM"] = "xterm-256color"
        return [self.binary, *arguments], environment

    def look(self):
        """(state, where it is from) of each session of this agent in the real `stintd status`."""
        environment = clean_environment(self.home, {"PYTHONPATH": str(SOURCE), "XDG_STATE_HOME": str(self.home / "state")})
        done = subprocess.run([sys.executable, "-m", "stintd", "status", "--json"], env=environment, capture_output=True,
                              text=True, timeout=30)
        if done.returncode:
            return [(f"`stintd status` ended with {done.returncode}", done.stderr)]
        return [(s["state"] + (f":{s['reason']}" if s["reason"] else ""), s["state_source"])
                for s in json.loads(done.stdout)["sessions"] if s["agent"] == self.name]

    def wanted_status(self):
        """What `stintd status` must show while the agent waits, or after its turn failed."""
        usual = FAILED if self.way == "error" else ASKS
        return [((self.agent.shown or {}).get(self.way, usual), self.agent.source)]

    def until(self, terminal, what, ready, keys=None):
        """Wait for something, and press keys again until it happens."""
        deadline, again = time.monotonic() + TIMEOUT_SECONDS, time.monotonic() + DRAW_SECONDS
        while not ready():
            if time.monotonic() > deadline or (terminal.process.poll() is not None and not ready()):
                self.found.append(f"{what} did not happen")
                return False
            if keys and time.monotonic() > again:
                for key in keys:
                    terminal.press(key)
                    # Keys that come at once look like pasted text.
                    terminal.read(0.5)
                again = time.monotonic() + KEY_SECONDS
            terminal.read()
        return True

    def interact(self, command, environment):
        terminal = Terminal(command, self.work, environment)
        self.pid = terminal.process.pid
        states = lambda: [said(call) for call in self.calls()]
        try:
            wait = FAILED if self.way == "error" else ASKS
            if not self.until(terminal, wait, lambda: wait in states()):
                return
            settled = time.monotonic() + SETTLE_SECONDS
            while (status := self.look()) != self.wanted_status() and time.monotonic() < settled:
                terminal.read()
            self.status = status
            if wait == ASKS:
                if (self.work / MADE).exists():
                    self.found.append("the command ran before it was allowed")
                after = len(states())
                if not self.until(terminal, "the end of the turn", lambda: IDLE in states()[after:],
                                  [ENTER if self.way == "permission" else ESCAPE]):
                    return
            self.until(terminal, "the end of the session", lambda: END in states() and terminal.process.poll() is not None,
                       [CLEAR_LINE, self.agent.leave, ENTER])
        finally:
            if terminal.process.poll() is None:
                self.found.append("did not end by itself")
                terminal.process.kill()
            terminal.process.wait()
            self.details += f"--- {self.agent.command}\n{terminal.text()[-3000:]}\n"
            terminal.close()

    def headless(self, command, environment):
        output = self.home / "output.log"
        with output.open("w") as log:
            process = subprocess.Popen(command, cwd=self.work, env=environment, stdin=subprocess.DEVNULL, stdout=log,
                                       stderr=subprocess.STDOUT)
            self.pid = process.pid
            try:
                process.wait(TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                self.found.append(f"did not end within {TIMEOUT_SECONDS} seconds")
                process.kill()
                process.wait()
        if process.returncode:
            self.found.append(f"ended with code {process.returncode}")
        self.details += f"--- {self.agent.command}\n{output.read_text(errors='replace')[-3000:]}\n"

    def run(self):
        """Return the problems, in words."""
        with fake_model.running(COMMAND, fails=self.way == "error", asks=self.way in INTERACTIVE,
                                cwd=str(self.work)) as (url, self.requests):
            command, environment = self.prepare(url)
            with Watch(self.home) as watch:
                try:
                    (self.interact if self.way in INTERACTIVE else self.headless)(command, environment)
                finally:
                    stop_leftovers(self.home)
            self.found += [f"a connection to another computer: {one}" for one in sorted(watch.found)]
            if left := self.look():
                self.found.append(f"`stintd status` still showed {left} after the end")
        calls, refused = self.calls(), self.home / "ssh.log"
        if refused.exists():
            self.requests += refused.read_text(encoding="utf-8").splitlines()
        self.found += self.problems_with(calls)
        self.details += "--- requests\n" + "\n".join(self.requests) + "\n--- hooks\n" + "\n".join(map(json.dumps, calls))
        return self.found

    def problems_with(self, calls):
        found, wanted = [], self.agent.ways[self.way]
        states = [said(call) for call in calls]
        more = (self.agent.more_ends or {}).get(self.way, 0)
        if states not in [wanted + [END] * number for number in range(more + 1)]:
            found.append(f"expected the hooks to say {wanted}, they said {states}")
        if (self.work / MADE).exists() != (self.way not in ("interrupt", "error")):
            found.append("the command did not run" if self.way not in ("interrupt", "error") else "the command ran")
        if self.way in INTERACTIVE and self.status != self.wanted_status():
            found.append(f"`stintd status` showed {self.status}, not {self.wanted_status()}")
        if len({call["session"] for call in calls}) > 1:
            found.append("the hooks name more than one session")
        # What a hook does not say stays as it was, so the first one gives the process for all.
        pid = next((call["parents"][0] for call in calls if call["parents"]), None)

        def shown(call):
            state, _, reason = said(call).partition(":")
            return [] if state == END else [(state, reason or None, call["session"], str(self.work), pid)]

        for number, call in enumerate(calls):
            where = f"{call['event'] or 'a hook'}, {said(call)}"
            if call["lost"]:
                found.append(f"{where}: the agent does not give its hooks {' and '.join(call['lost'])}")
                continue
            if call["code"] or call["output"]:
                found.append(f"{where}: `stintd hook` ended with {call['code']}: {call['output']}")
            live = [(s["state"], s["reason"], s["session_id"], s["cwd"], s["pid"]) for s in call["live"]]
            # Of hooks that run side by side, the one that started last counts.
            later = [other for other in calls[number + 1:] if other["began"] < call["ended"]]
            if live not in map(shown, [call, *later]):
                found.append(f"{where}: the live state is {live}, not {shown(call)}")
            if "--pid" in call["arguments"] and self.pid not in call["parents"]:
                found.append(f"{where}: $PPID is not the agent or one of its own processes")
        if len({call["parents"][0] for call in calls if call["parents"]}) > 1:
            found.append("$PPID is not the same in every hook")
        return found


def find(agent, folder):
    if folder:
        return shutil.which(agent.command, path=folder / agent.command / "node_modules" / ".bin")
    return shutil.which(agent.command)


def install(names, folder):
    """Exactly the packages in canary/pinned, without your npm settings, and without running their scripts."""
    for name in names:
        agent = AGENTS[name]
        place = folder / agent.command
        place.mkdir(parents=True, exist_ok=True)
        for file in ("package.json", "package-lock.json"):
            shutil.copyfile(PINNED / agent.command / file, place / file)
        with tempfile.TemporaryDirectory(prefix="stintd-hooks-", ignore_cleanup_errors=True) as home:
            # The user's settings are looked for in HOME. npm refuses the same file for both.
            environment = clean_environment(home, {"NPM_CONFIG_GLOBALCONFIG": f"{home}/none"})
            subprocess.run(["npm", "ci", "--ignore-scripts", "--no-fund", "--no-audit"], cwd=place, env=environment, check=True)
            if agent.script:
                subprocess.run(["node", place / "node_modules" / agent.script], cwd=place, env=environment, check=True)


def version_of(binary):
    with tempfile.TemporaryDirectory(prefix="stintd-hooks-", ignore_cleanup_errors=True) as folder:
        home = Path(folder).resolve()
        with fake_model.running() as (url, _):
            try:
                done = subprocess.run([binary, "--version"], env=isolated(home, url), cwd=home, capture_output=True, text=True,
                                      timeout=60, stdin=subprocess.DEVNULL)
            finally:
                stop_leftovers(home)
    return match.group() if (match := re.search(r"\d+\.\d+\.\d+", done.stdout)) else "unknown"


def main(arguments):
    parser = argparse.ArgumentParser(description="Run the snippets of docs/hooks.md in the real agents.")
    parser.add_argument("names", nargs="*", metavar="agent", help=", ".join(AGENTS))
    parser.add_argument("--install", type=Path, metavar="FOLDER", help="only install the pinned versions there")
    parser.add_argument("--bin", type=Path, metavar="FOLDER", help="run the agents that --install put there")
    ways = sorted({way for agent in AGENTS.values() for way in agent.ways})
    parser.add_argument("--way", choices=ways, help="only run them in this way")
    parser.add_argument("--jobs", type=int, default=2, help="how many to run side by side")
    parser.add_argument("-v", "--verbose", action="store_true", help="show the details of those that pass too")
    options = parser.parse_args(arguments)
    if unknown := set(options.names) - set(AGENTS):
        parser.error(f"unknown agent: {', '.join(sorted(unknown))}")
    if options.install:
        install(options.names or AGENTS, options.install.resolve())
        return 0
    folder = options.bin and options.bin.resolve()
    binaries = {name: find(AGENTS[name], folder) for name in options.names or AGENTS}
    if not options.names:
        binaries = {name: binary for name, binary in binaries.items() if binary}
    failed = not binaries
    for name in [name for name, binary in binaries.items() if not binary]:
        print(f"FAIL  {name}  not installed")
        failed = True
        del binaries[name]
    versions = {name: version_of(binary) for name, binary in binaries.items()}

    def one(name, way):
        began = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="stintd-hooks-", ignore_cleanup_errors=True) as home:
            run = Run(name, way, binaries[name], Path(home).resolve())
            return run, run.run(), time.monotonic() - began

    runs = [(name, way) for name in binaries for way in AGENTS[name].ways if options.way in (None, way)]
    if not runs:
        print("FAIL  nothing was run")
        failed = True
    with ThreadPoolExecutor(options.jobs) as pool:
        for run, problems, seconds in pool.map(lambda both: one(*both), runs):
            version = versions[run.name]
            pinned = "" if version == run.agent.version else f", not the pinned {run.agent.version}"
            print(f"{'FAIL' if problems else 'ok  '}  {run.name} {version}{pinned}  {run.way}  {seconds:.0f}s", flush=True)
            for problem in problems:
                print(f"      {problem}")
            if problems or options.verbose:
                print(run.details)
            failed = failed or bool(problems)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
