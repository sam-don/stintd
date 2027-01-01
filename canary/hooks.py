"""Run the real agents with the snippets of docs/hooks.md, and check what their hooks say.

    python3 canary/hooks.py [codex] [gemini-cli] [copilot-cli] [claude] [qwen-code]
    python3 canary/hooks.py --install FOLDER [agent ...]   # the pinned versions, with npm
    python3 canary/hooks.py --bin FOLDER [agent ...]       # run what --install put there

Each run gets an empty home folder, a made-up key, and a fake model on this computer. The fake
model is also the proxy, and refuses every other server. `ssh` is refused too. Your own sessions,
settings and passwords are neither read nor changed. An agent that is not installed fails, unless none were named.

The `stintd` on the agent's PATH notes each call, and then runs the real command.
"""

import argparse
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import fake_model  # noqa: E402
from agents import PROMPT, SOURCE, clean_environment, stop_leftovers, write  # noqa: E402

DOCS = Path(__file__).parents[1] / "docs" / "hooks.md"
# It changes something, so that agents ask first. The file shows that it really ran.
MADE = "tweet.txt"
COMMAND = f"touch {MADE}"
TIMEOUT_SECONDS = 30
# An agent can draw a question a moment before it listens to the keys.
KEY_SECONDS = 2
ENTER, ESCAPE = "\r", "\x1b"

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
    return ["-m", "gemini-2.5-flash", *how, PROMPT], {"GEMINI_API_KEY": "canary", "GOOGLE_GEMINI_BASE_URL": url}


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
    package: str
    version: str
    # Where the docs say that the snippet goes, and what else must be in that file.
    file: str
    prepare: object
    # {way to run it: what its hooks must say, in this order}
    ways: dict
    leave: str = "/quit"
    settings: dict = None
    # {way: what `stintd status` shows}, when it is not what the hooks say.
    shown: dict = None


AGENTS = {
    "codex": Agent("codex", "@openai/codex", "0.180.0", ".codex/hooks.json", codex, {
        "headless": TURN, "permission": ALLOWED, "interrupt": [IDLE, WORKING, ASKS, IDLE, END], "untrusted": []}),
    "gemini-cli": Agent("gemini", "@google/gemini-cli", "0.74.1", ".gemini/settings.json", gemini, {
        "headless": TURN, "permission": ALLOWED}, settings={
            "security": {"auth": {"selectedType": "gemini-api-key"}, "folderTrust": {"enabled": False}},
            "privacy": {"usageStatisticsEnabled": False}, "general": {"enableAutoUpdate": False}}),
    # It has no hook that runs before the first prompt.
    "copilot-cli": Agent("copilot", "@github/copilot", "1.0.129", ".copilot/hooks/stintd.json", copilot, {
        "headless": TURN[1:], "permission": ALLOWED[1:]}, leave="/exit"),
    "claude": Agent("claude", "@anthropic-ai/claude-code", "2.1.358", ".claude/settings.json", claude, {
        "headless": TURN, "permission": ALLOWED, "interrupt": [IDLE, WORKING, ASKS, IDLE, END],
        # An agent's own files win, and those of Claude Code say idle after an error.
        "error": [IDLE, WORKING, FAILED, END]}, leave="/exit", shown={"error": IDLE}),
    "qwen-code": Agent("qwen", "@qwen-code/qwen-code", "0.36.0", ".qwen/settings.json", qwen, {
        # Without a terminal it says nothing at the end. The session is gone with its process.
        "headless": TURN[:-1], "permission": ALLOWED, "error": [IDLE, WORKING, FAILED, END]}, settings={
            "security": {"auth": {"selectedType": "openai"}}, "privacy": {"usageStatisticsEnabled": False},
            "general": {"enableAutoUpdate": False}}),
}
# These need a terminal. Without one, agents refuse or hide a tool that needs a permission, and Claude Code
# says nothing when a turn fails.
INTERACTIVE = ("permission", "interrupt", "error")

# Stands in for `stintd`. An agent may clean the environment of its hooks, so everything is filled in.
STAND_IN = """#!{python}
import json, os, subprocess, sys, time
began, given = time.time(), sys.stdin.buffer.read()
seen = os.environ.get("XDG_STATE_HOME")
environment = {{**os.environ, "PYTHONPATH": {source!r}, "XDG_STATE_HOME": {state!r}}}
done = subprocess.run([sys.executable, "-m", "stintd", *sys.argv[1:]], input=given, capture_output=True, env=environment)
arguments = sys.argv[1:]
pid = int(arguments[arguments.index("--pid") + 1]) if "--pid" in arguments else None
sys.path.insert(0, {source!r})
from pathlib import Path
from stintd import hook
try:
    about = json.loads(given)
except ValueError:
    about = {{}}
def parents(one):
    found = []
    while one > 1:
        found.append(one)
        one = int(Path(f"/proc/{{one}}/stat").read_text().rpartition(")")[2].split()[1])
    return found
line = {{"began": began, "arguments": arguments, "code": done.returncode, "output": (done.stdout + done.stderr).decode(),
        "event": about.get("hook_event_name"), "session": about.get("session_id") or about.get("sessionId"), "cwd": about.get("cwd"),
        "parents": parents(pid) if pid else [], "kept_state_home": seen == {state!r},
        "live": [vars(p.session) for p in hook.read(Path({state!r}) / "stintd" / hook.FOLDER)]}}
with open({log!r}, "a") as log:
    log.write(json.dumps(line) + "\\n")
sys.stdout.buffer.write(done.stdout)
sys.stderr.buffer.write(done.stderr)
sys.exit(done.returncode)
"""

# Claude Code looks for its plugins with ssh, which knows no proxy, and finds your real keys without HOME.
NO_SSH = """#!/bin/sh
echo "ssh $*" >> '{log}'
exit 255
"""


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

    def __init__(self, command, cwd, environment):
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        # It becomes the command, so the process id stays the same.
        self.process = subprocess.Popen(["setsid", "--ctty", *command], cwd=cwd, env=environment,
                                        stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        self.shown = b""

    def read(self, seconds=0.1):
        """Take what it shows for a while, and answer its questions."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if not select.select([self.master], [], [], left)[0]:
                return
            try:
                piece = os.read(self.master, 1 << 16)
            except OSError:
                # The program has ended.
                time.sleep(left)
                return
            self.shown += piece
            for question, answer in self.ANSWERS.items():
                for _ in range(piece.count(question)):
                    self.press(answer)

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
        self.log, self.state, self.work = home / "calls.jsonl", home / "state", home / "work"
        self.found, self.status, self.requests = [], None, []
        self.pid, self.details = None, ""

    def calls(self):
        """What the hooks did so far, in the order in which they began."""
        try:
            lines = self.log.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        return sorted(map(json.loads, lines), key=lambda call: call["began"])

    def prepare(self, url):
        self.work.mkdir()
        # Some agents treat a folder without this as a mistake.
        (self.work / ".git").mkdir()
        write(self.home / self.agent.file, {**(self.agent.settings or {}), **snippets()[self.name]})
        stand_in = self.home / "bin" / "stintd"
        write(stand_in, STAND_IN.format(python=sys.executable, source=str(SOURCE), state=str(self.state), log=str(self.log)))
        stand_in.chmod(0o755)
        no_ssh = stand_in.with_name("ssh")
        write(no_ssh, NO_SSH.format(log=self.home / "ssh.log"))
        no_ssh.chmod(0o755)
        arguments, more = self.agent.prepare(self.home, url, self.way)
        environment = clean_environment(self.home, {
            "XDG_STATE_HOME": str(self.state), "HTTP_PROXY": url, "HTTPS_PROXY": url, "http_proxy": url, "https_proxy": url,
            "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost", **more})
        environment["PATH"] = f"{stand_in.parent}:{environment['PATH']}"
        if self.way in INTERACTIVE:
            environment["TERM"] = "xterm-256color"
        return [self.binary, *arguments], environment

    def look(self):
        """The states of this agent in the real `stintd status`."""
        environment = clean_environment(self.home, {"PYTHONPATH": str(SOURCE), "XDG_STATE_HOME": str(self.state)})
        done = subprocess.run([sys.executable, "-m", "stintd", "status", "--json"], env=environment, capture_output=True,
                              text=True, timeout=30)
        return [s["state"] + (f":{s['reason']}" if s["reason"] else "")
                for s in json.loads(done.stdout)["sessions"] if s["agent"] == self.name]

    def until(self, terminal, what, ready, keys=None):
        """Wait for something, and press keys again until it happens."""
        deadline, again = time.monotonic() + TIMEOUT_SECONDS, 0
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
            self.status = self.look()
            if wait == ASKS:
                if (self.work / MADE).exists():
                    self.found.append("the command ran before it was allowed")
                after = len(states())
                if not self.until(terminal, "the end of the turn", lambda: IDLE in states()[after:],
                                  [ENTER if self.way == "permission" else ESCAPE]):
                    return
            self.until(terminal, "the end of the session", lambda: END in states() and terminal.process.poll() is not None,
                       [self.agent.leave, ENTER])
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
        with fake_model.running(COMMAND, fails=self.way == "error", asks=self.way in INTERACTIVE) as (url, self.requests):
            command, environment = self.prepare(url)
            try:
                (self.interact if self.way in INTERACTIVE else self.headless)(command, environment)
            finally:
                stop_leftovers(self.home)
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
        # Gemini CLI says it twice when it leaves the terminal.
        while states[-2:] == [END, END]:
            states.pop()
        if states != wanted:
            found.append(f"expected the hooks to say {wanted}, they said {states}")
        if (self.work / MADE).exists() != (self.way not in ("interrupt", "error")):
            found.append("the command did not run" if self.way not in ("interrupt", "error") else "the command ran")
        if self.way in INTERACTIVE:
            wait = (self.agent.shown or {}).get(self.way, FAILED if self.way == "error" else ASKS)
            if self.status != [wait]:
                found.append(f"`stintd status` showed {self.status}, not {wait}")
        if len({call["session"] for call in calls}) > 1:
            found.append("the hooks name more than one session")
        # What a hook does not say stays as it was, so the first one gives the process for all.
        pid = next((call["parents"][0] for call in calls if call["parents"]), None)
        for call, state in zip(calls, states):
            where = f"{call['event'] or 'a hook'}, {state}"
            if call["code"] or call["output"]:
                found.append(f"{where}: `stintd hook` ended with {call['code']}: {call['output']}")
            live = [(s["state"], s["reason"], s["session_id"], s["cwd"], s["pid"]) for s in call["live"]]
            state, _, reason = state.partition(":")
            expected = [] if state == END else [(state, reason or None, call["session"], str(self.work), pid)]
            if live != expected:
                found.append(f"{where}: the live state is {live}, not {expected}")
            if call["parents"] and self.pid not in call["parents"]:
                found.append(f"{where}: $PPID is not the agent or one of its own processes")
        if len({call["parents"][0] for call in calls if call["parents"]}) > 1:
            found.append("$PPID is not the same in every hook")
        return found


def find(agent, folder):
    if folder:
        return shutil.which(agent.command, path=folder / agent.command / "node_modules" / ".bin")
    return shutil.which(agent.command)


def install(names, folder):
    for name in names:
        agent = AGENTS[name]
        subprocess.run(["npm", "install", "--no-fund", "--no-audit", "--prefix", folder / agent.command,
                        f"{agent.package}@{agent.version}"], check=True)


def version_of(binary):
    with tempfile.TemporaryDirectory(prefix="stintd-hooks-", ignore_cleanup_errors=True) as home:
        done = subprocess.run([binary, "--version"], env=clean_environment(home), capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL)
    return match.group() if (match := re.search(r"\d+\.\d+\.\d+", done.stdout)) else "unknown"


def main(arguments):
    parser = argparse.ArgumentParser(description="Run the snippets of docs/hooks.md in the real agents.")
    parser.add_argument("names", nargs="*", metavar="agent", help=", ".join(AGENTS))
    parser.add_argument("--install", type=Path, metavar="FOLDER", help="only install the pinned versions there")
    parser.add_argument("--bin", type=Path, metavar="FOLDER", help="run the agents that --install put there")
    parser.add_argument("--way", help="only run them in this way, such as permission")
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
