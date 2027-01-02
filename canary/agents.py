"""Run the real agents against a fake model, and check that stintd understands them.

    python3 canary/agents.py [claude] [opencode] [grok] [antigravity] [codex] [copilot-cli] [gemini-cli]

Each agent gets an empty home folder, so your own sessions, settings and passwords are
neither read nor changed. No account is needed. An agent that is not installed fails,
unless none were named.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SOURCE = Path(__file__).parents[1] / "src"
sys.path[:0] = [str(Path(__file__).parent), str(SOURCE)]
import fake_model  # noqa: E402
from stintd import platforms  # noqa: E402
from stintd.herdr import OPEN_FILES  # noqa: E402
from stintd.processes import command, environment, named, parents  # noqa: E402

PROMPT = "Run the canary command, then say how it went."
# Where Gemini CLI writes its telemetry, in its home folder.
TELEMETRY = ".gemini/stintd-telemetry.log"
TIMEOUT_SECONDS = 60


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def only_nearby(url):
    """The fake model is also a proxy that refuses every other server."""
    nearby = "127.0.0.1,localhost"
    proxies = {name: url for proxy in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY") for name in (proxy, proxy.lower())}
    return {**proxies, "NO_PROXY": nearby, "no_proxy": nearby}


def claude(home, url):
    return ["-p", PROMPT, "--model", "claude-haiku-4-5-20251001", "--allowedTools", "Bash"], {
        "ANTHROPIC_BASE_URL": url, "ANTHROPIC_API_KEY": "canary", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}


def opencode(home, url):
    write(home / ".config/opencode/opencode.json", {"provider": {"canary": {
        "npm": "@ai-sdk/openai-compatible", "name": "Canary", "options": {"baseURL": f"{url}/v1", "apiKey": "canary"},
        "models": {"canary-model": {"name": "Canary"}}}}})
    return ["run", "--standalone", "--auto", "-m", "canary/canary-model", PROMPT], {}


def grok(home, url):
    write(home / ".grok/config.toml", f"""
[models]
default = "canary-model"
[model.canary-model]
model = "canary-model"
base_url = "{url}/v1"
api_key = "canary"
api_backend = "chat_completions"
context_window = 128000
""")
    return ["-p", PROMPT, "-m", "canary-model", "--always-approve"], {}


def antigravity(home, url):
    write(home / ".gemini/antigravity-cli/settings.json", {"modelProvider": "gemini"})
    return ["-p", PROMPT, "--dangerously-skip-permissions"], {"GEMINI_API_KEY": "canary", "GOOGLE_GEMINI_BASE_URL": url}


def codex(home, url):
    # A model that gets its tools one by one. Newer ones get a single tool that runs code, which the fake model cannot use.
    write(home / ".codex/config.toml", f"""
model = "gpt-5.5"
model_provider = "canary"
approval_policy = "never"
sandbox_mode = "danger-full-access"
check_for_update_on_startup = false
[model_providers.canary]
name = "Canary"
base_url = "{url}/v1"
env_key = "CANARY_KEY"
wire_api = "responses"
[analytics]
enabled = false
""")
    # It looks for plugins on GitHub with git.
    return ["exec", "--skip-git-repo-check", PROMPT], {
        "CANARY_KEY": "canary", **only_nearby(url),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"}


def copilot(home, url):
    write(home / ".copilot/config.json", {"trusted_folders": [str(home / "work")]})
    # Offline, it only talks to the model that it is given.
    return ["--allow-all-tools", "-p", PROMPT], {
        "COPILOT_PROVIDER_BASE_URL": f"{url}/v1", "COPILOT_PROVIDER_API_KEY": "canary", "COPILOT_MODEL": "gpt-5.5", "COPILOT_OFFLINE": "true"}


def gemini_problems(events, home):
    """Whether Gemini CLI still marks the calls that are in its files as such, in the log records of its telemetry.

    stintd adds other calls from there, so these would count twice. See docs/decisions/0020-gemini-cli-from-its-files.md.
    The simple turn has no other calls. So the same records are then read with another mark, as if it had.
    """
    text, decoder, place, found = (home / TELEMETRY).read_text(encoding="utf-8"), json.JSONDecoder(), 0, []
    while place < len(text.rstrip()):
        record, place = decoder.raw_decode(text, place + len(text[place:]) - len(text[place:].lstrip()))
        about = record.get("attributes") or {}
        if about.get("event.name") == "gemini_cli.api_response":
            found.append((about.get("role"), about.get("session.id")))
    expected = [("main", e["session_id"]) for e in events if e["type"] == "model_call"]
    if found != expected:
        return [f"expected the telemetry to have the calls {expected}, found {found}"]
    write(home / TELEMETRY, text.replace('"role": "main"', '"role": "utility_tool"'))
    used = [[(e["session_id"], e["model"], e["tokens"]) for e in some if e["type"] == "model_call" and e["id"].startswith(start)]
            for some, start in ((events, ""), (read_events("gemini-cli", home), "otlp:helper-"))]
    return [] if used[0] == used[1] else [f"expected to read the calls {used[0]} from the telemetry, found {used[1]}"]


def gemini(home, url):
    import hooks
    # Its files do not say what it does, so the hooks in the docs do.
    write(home / ".gemini/settings.json", {
        **hooks.AGENTS["gemini-cli"].settings, **hooks.snippets()["gemini-cli"],
        "telemetry": {"enabled": True, "target": "local", "outfile": f"$HOME/{TELEMETRY}", "logPrompts": False}})
    command = home / "bin" / "stintd"
    write(command, f'#!/bin/sh\nPYTHONPATH="{SOURCE}" exec "{sys.executable}" -m stintd "$@"\n')
    command.chmod(0o755)
    # The fake model ignores this name. It is pinned only so that Gemini CLI does not pick one itself.
    return ["-m", "gemini-3.5-flash-lite", "--approval-mode", "yolo", "-p", PROMPT], {
        "GEMINI_API_KEY": "canary", "GOOGLE_GEMINI_BASE_URL": url, **only_nearby(url), "PATH": f"{command.parent}:{os.environ['PATH']}"}


# {agent: (command, how to run it)}
AGENTS = {"claude": ("claude", claude), "opencode": ("opencode", opencode), "grok": ("grok", grok),
          "antigravity": ("agy", antigravity), "codex": ("codex", codex),
          "copilot-cli": ("copilot", copilot), "gemini-cli": ("gemini", gemini)}
# What to check of one agent only.
MORE = {"gemini-cli": gemini_problems}


def clean_environment(home, more=()):
    """Nothing from the caller but PATH, so no real account can be used by accident."""
    return {"PATH": os.environ["PATH"], "HOME": str(home), "TERM": "dumb", "LANG": "C.UTF-8", **dict(more)}


def stintd(home, *args):
    done = subprocess.run([sys.executable, "-m", "stintd", *args], env=clean_environment(home, {"PYTHONPATH": str(SOURCE)}),
                          capture_output=True, text=True, timeout=60)
    return done.stdout, done.stderr


def running_in(home):
    """The processes that have this home folder."""
    return [pid for pid in parents() if (environment(pid) or {}).get("HOME") == str(home)]


def stop_leftovers(home, seconds=5):
    """Agents can leave a server behind. Stop those that run in this home folder only, and wait until they are gone."""
    deadline = time.monotonic() + seconds
    while (found := running_in(home)) and time.monotonic() < deadline:
        for pid in found:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                continue
        time.sleep(0.05)


def problems_with(events, statuses):
    """What stintd got wrong, in words."""
    found = []
    turns = [e for e in events if e["type"] == "turn"]
    calls = [e for e in events if e["type"] == "model_call"]
    tools = [e for e in events if e["type"] == "tool_call"]
    if [t["outcome"] for t in turns] != ["completed"]:
        found.append(f"expected one completed turn, found {[t['outcome'] for t in turns]}")
    # Grok records one sum for each turn, so count what is inside the events.
    count = sum(c["calls"] for c in calls)
    if count != 2:
        found.append(f"expected 2 model calls, found {count}")
    expected = {"input": 2 * fake_model.INPUT, "cache_read": 2 * fake_model.CACHED, "output": 2 * fake_model.OUTPUT}
    for name, amount in expected.items():
        total = sum((c["tokens"] or {}).get(name) or 0 for c in calls)
        if total != amount:
            found.append(f"expected {amount} {name} tokens, found {total}")
    if any(not c["model"] or c["error"] or not c["complete"] for c in calls):
        found.append("a model call has no model, failed, or did not end")
    if len(tools) != 1:
        found.append(f"expected 1 tool call, found {len(tools)}")
    for tool in tools:
        if tool["name"] == "unknown" or tool["error"] or tool["end_ns"] is None:
            found.append(f"the tool call has no name, failed, or did not end: {tool['name']}")
        elif tool["end_ns"] - tool["start_ns"] < 3_000_000_000:
            found.append("the tool call is shorter than the command it ran")
    if any(e["start_ns"] < 1_600_000_000_000_000_000 or (e["end_ns"] or e["start_ns"]) < e["start_ns"] for e in events):
        found.append("an event has a wrong time")
    text = json.dumps([e for e in events if e["type"] != "tool_call"])
    if PROMPT not in text or fake_model.REPLY not in text:
        found.append("the prompt or the reply is missing from the content")
    if "working" not in statuses:
        found.append(f"`stintd status` never showed it working, only {sorted(statuses) or 'nothing'}")
    return found


def doctor_problems(agent, home):
    """What `stintd doctor` says is wrong with an agent."""
    try:
        platforms.service_manager()
    except platforms.Unsupported:
        # It does not work here yet.
        return []
    out, _ = stintd(home, "doctor", "--json")
    report = [c for c in json.loads(out)["checks"] if c["area"] == "agents" and c["name"] == agent]
    return [f"doctor says: {c['message']}" for c in report if c["status"] != "ok"]


def names_of(agent, sessions):
    """{the name that the system gives the process of a session: whether stintd takes it for this agent}.

    Empty for an agent that stintd knows in another way. On macOS an installer decides about the name.
    """
    names, found = tuple(name for of, _, some, _ in OPEN_FILES if of == agent for name in some or ()), {}
    for pid in {s["pid"] for s in sessions if s["pid"]} if names else ():
        known, name = named(pid, names), command(pid)
        # One that has ended has no name.
        if name:
            found[name] = known
    return found


def check(agent, home):
    """Run one agent. Return (its version, problems, what helps to find the cause)."""
    command, prepare = AGENTS[agent]
    binary = shutil.which(command)
    if not binary:
        return "not installed", [f"{command} is not on PATH"], ""
    work = home / "work"
    work.mkdir()
    with fake_model.running() as (url, requests):
        args, more = prepare(home, url)
        environment = clean_environment(home, more)
        try:
            version = subprocess.run([binary, "--version"], env=environment, capture_output=True, text=True,
                                     timeout=60, stdin=subprocess.DEVNULL).stdout.strip()
            log, statuses, called = home / "output.log", set(), {}
            with log.open("w") as output:
                process = subprocess.Popen([binary, *args], cwd=work, env=environment, stdin=subprocess.DEVNULL,
                                           stdout=output, stderr=subprocess.STDOUT)
                deadline = time.monotonic() + TIMEOUT_SECONDS
                while process.poll() is None and time.monotonic() < deadline:
                    out, _ = stintd(home, "status", "--json")
                    try:
                        sessions = [s for s in json.loads(out)["sessions"] if s["agent"] == agent]
                        statuses |= {s["state"] for s in sessions}
                        called |= names_of(agent, sessions)
                    except (ValueError, KeyError):
                        pass
                    time.sleep(0.3)
        finally:
            stop_leftovers(home)
        details = f"--- {command}\n{log.read_text(errors='replace')[-3000:]}\n--- requests\n" + "\n".join(requests)
        if process.poll() is None:
            process.kill()
            process.wait()
            return version, [f"did not end within {TIMEOUT_SECONDS} seconds"], details
        if process.returncode:
            return version, [f"ended with code {process.returncode}"], details
    problems = doctor_problems(agent, home)
    problems += [f"stintd does not know a process called {name}" for name, known in called.items() if not known]
    version += f", its process is called {', '.join(sorted(called))}" if called else ""
    events = read_events(agent, home)
    details += "\n--- events\n" + "\n".join(map(json.dumps, events))
    problems += problems_with(events, statuses) + project_problems(events, work)
    if agent in MORE:
        problems += MORE[agent](events, home)
    return version, problems, details


def project_problems(events, work):
    """Each CLI should record the folder it ran in. This is a local check, not an export."""
    expected = str(work.resolve())
    found = []
    for event in events:
        if event.get("type") not in ("turn", "model_call"):
            continue
        project = event.get("project")
        recorded = str(Path(project).resolve()) if project else None
        if recorded != expected:
            found.append(f"{event['type']} project is {project!r}, not the work folder")
            break
    return found


def read_events(agent, home):
    """Every event of an agent, with content, found the way the service finds them."""
    code = ("import sys; from stintd.sources import all_sources; from stintd.events import to_json\n"
            "for s in all_sources():\n"
            "  if s.name == sys.argv[1]:\n"
            "    for _, t in s.originals([s.read(p) for p in s.find()]):\n"
            "      for e in t.events(): print(to_json(e))")
    done = subprocess.run([sys.executable, "-c", code, agent], env=clean_environment(home, {"PYTHONPATH": str(SOURCE)}),
                          capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise RuntimeError(done.stderr)
    return [json.loads(line) for line in done.stdout.splitlines()]


def main(names):
    unknown = set(names) - set(AGENTS)
    if unknown:
        sys.exit(f"unknown agent: {', '.join(sorted(unknown))}")
    def one(agent):
        with tempfile.TemporaryDirectory(prefix="stintd-canary-", ignore_cleanup_errors=True) as folder:
            return check(agent, Path(folder))

    names = names or [agent for agent, (command, _) in AGENTS.items() if shutil.which(command)]
    failed = not names
    with ThreadPoolExecutor() as pool:
        for agent, (version, problems, details) in zip(names, pool.map(one, names)):
            print(f"{'FAIL' if problems else 'ok  '}  {agent}  {version}")
            for problem in problems:
                print(f"      {problem}")
            if problems:
                failed = True
                print(details)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
