"""Send made-up activity to real Tempo, Prometheus and Grafana, and read it back.

    python3 canary/backends.py             the versions in the Compose example
    python3 canary/backends.py --latest    the newest releases
    python3 canary/backends.py --protobuf  protobuf and gzip, not plain JSON

It starts a copy of examples/compose with a name, ports and volumes of its own, and
removes it afterwards. Every query of every dashboard must find the activity, and every
dashboard is opened in a browser without a screen, if there is one.
"""

import argparse
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).parent))
import browser  # noqa: E402

ROOT = Path(__file__).parents[1]
COMPOSE = ROOT / "examples" / "compose" / "compose.yaml"
# {service: (image, where its releases are, start of a release's name that is not in the image's)}
IMAGES = {"tempo": ("grafana/tempo", "grafana/tempo", "v"), "prometheus": ("prom/prometheus", "prometheus/prometheus", ""),
          "grafana": ("grafana/grafana", "grafana/grafana", "v")}
START_SECONDS, ARRIVE_SECONDS, PAGE_SECONDS = 90, 45, 20
SESSION, PRICED, UNPRICED = "canary-session", "claude-haiku-4-5-20251001", "canary-model"
OUTPUT = 7
# What some panels must show exactly, by dashboard and title. The rest must show something.
EXACT = {("stintd-overview", "Turns"): 1, ("stintd-overview", "Output tokens"): 2 * OUTPUT,
         ("stintd-session", "Output tokens"): 2 * OUTPUT}
BROKEN = ("Panel plugin not found", "Error loading", "An unexpected error happened", "Dashboard not found", "No data")


def free_port():
    with socket.socket() as found:
        found.bind(("127.0.0.1", 0))
        return found.getsockname()[1]


def newest(repository):
    request = urllib.request.Request(f"https://api.github.com/repos/{repository}/releases/latest")
    if token := os.environ.get("GITHUB_TOKEN"):
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)["tag_name"]


def fetch_text(url, body=None):
    request = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.read().decode()
    except urllib.error.HTTPError as error:
        with error:
            raise ValueError(f"HTTP {error.code}: {error.read(300).decode(errors='replace')}") from None


def fetch(url, body=None):
    return json.loads(fetch_text(url, body))


def transcript():
    """One turn that just ended: two models, one tool that works and one that fails."""
    now = time.time()
    stamp = lambda ago: datetime.fromtimestamp(now - ago, timezone.utc).isoformat().replace("+00:00", "Z")
    row = lambda ago, kind, message, **more: json.dumps(
        {"type": kind, "timestamp": stamp(ago), "sessionId": SESSION, "entrypoint": "cli", "message": message, **more})
    reply = lambda number, model, stop, *content: {
        "id": f"msg_canary_{number}", "role": "assistant", "model": model, "stop_reason": stop, "content": list(content),
        "usage": {"input_tokens": 100, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 30, "output_tokens": OUTPUT}}
    use = lambda number, name: {"type": "tool_use", "id": f"toolu_canary_{number}", "name": name, "input": {}}
    result = lambda number, error: {"type": "tool_result", "tool_use_id": f"toolu_canary_{number}", "content": "x", "is_error": error}
    return "\n".join([
        json.dumps({"type": "custom-title", "customTitle": "Canary title", "sessionId": SESSION}),
        row(2.0, "user", {"role": "user", "content": "Canary prompt"}, turnOrigin="human", promptId="canary-turn", uuid="canary-1"),
        row(1.5, "assistant", reply(1, PRICED, "tool_use", use(1, "Read"), use(2, "Bash"))),
        row(1.0, "user", {"role": "user", "content": [result(1, False), result(2, True)]}, promptId="canary-turn"),
        row(0.5, "assistant", reply(2, UNPRICED, "end_turn", {"type": "text", "text": "Canary reply"})),
    ]) + "\n"


def in_t3_code(home):
    """Make it look like T3 Code ran the session, so that there is an orchestrator to show."""
    folder = home / ".t3" / "userdata"
    folder.mkdir(parents=True)
    thread = {"driver": "claudeAgent", "nativeThreadRef": {"nativeId": SESSION, "strength": "strong"}}
    with closing(sqlite3.connect(folder / "statev2.sqlite")) as db, db:
        db.execute("CREATE TABLE orchestration_v2_projection_provider_threads"
                   " (provider_thread_id TEXT, thread_id TEXT, provider_session_id TEXT, updated_at TEXT, payload_json TEXT)")
        db.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('canary', 'canary', 'canary', '', ?)",
                   (json.dumps(thread),))


class Stack:
    def __init__(self, latest, folder):
        self.ports = {name: free_port() for name in ("tempo", "prometheus", "grafana")}
        self.versions, images = {}, {}
        for service, (image, repository, extra) in IMAGES.items():
            if latest:
                self.versions[service] = newest(repository).removeprefix(extra)
                images[service] = {"image": f"{image}:{self.versions[service]}", "restart": "no"}
            else:
                self.versions[service] = re.search(rf"image: {image}:(\S+)", COMPOSE.read_text()).group(1)
                images[service] = {"restart": "no"}
        # Kept in memory, because making its database on a disk takes a minute.
        images["grafana"]["volumes"] = [{"type": "tmpfs", "target": "/var/lib/grafana"}]
        override = folder / "override.json"
        override.write_text(json.dumps({"services": images}))
        self.environment = os.environ | {f"{name.upper()}_PORT": str(port) for name, port in self.ports.items()}
        self.command = ["docker", "compose", "-p", f"stintd-canary-{os.getpid()}", "-f", str(COMPOSE), "-f", str(override)]

    def compose(self, *args, check=True):
        return subprocess.run([*self.command, *args], env=self.environment, check=check, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout

    def url(self, service, path=""):
        return f"http://127.0.0.1:{self.ports[service]}{path}"


def wait_for(what, ready, seconds, every=1):
    """Call ready() until it returns no problems. Return the last ones."""
    began = time.monotonic()
    deadline = began + seconds
    while True:
        try:
            problems = ready()
        except (OSError, ValueError, KeyError) as error:
            problems = [f"{type(error).__name__}: {error}"]
        if not problems or time.monotonic() > deadline:
            print(f"      {what}: {time.monotonic() - began:.0f}s", flush=True)
            return problems
        time.sleep(every)


class Stintd:
    def __init__(self, home, settings):
        self.home = home
        self.environment = {"PATH": os.environ["PATH"], "HOME": str(home), "PYTHONPATH": str(ROOT / "src")}
        for name, value in settings.items():
            code, output = self("config", "set", name, value)
            if code:
                raise ValueError(f"config set {name}: {output.strip()}")

    def __call__(self, *args):
        done = subprocess.run([sys.executable, "-m", "stintd", *args], env=self.environment, capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout + done.stderr


def fill_in(text, turn):
    """Do what Grafana does in the browser before it sends a query."""
    for name in ("agent", "client", "host", "orchestrator"):
        text = text.replace(f"${{{name}:pipe}}", ".*").replace(f"${name}", ".*")
    return text.replace("$session", SESSION).replace("$turn", turn)


def rows(answer):
    """Every row of every table in Grafana's answer, without empty ones."""
    found = []
    for result in answer["results"].values():
        if result.get("error"):
            raise ValueError(result["error"])
        for frame in result.get("frames") or []:
            for field in frame["schema"]["fields"]:
                # Tempo groups what lacks an attribute under this name.
                if missing := [k for k, v in (field.get("labels") or {}).items() if v.strip('"<>') in ("nil", "")]:
                    raise ValueError(f"no value for {', '.join(missing)}")
            found += [row for row in zip(*frame["data"]["values"]) if row[-1] is not None]
    return found


def ask(stack, target, turn):
    """Run one query of a dashboard through Grafana, as someone who is not signed in."""
    uid = "prometheus" if target["datasource"]["type"] == "prometheus" else "tempo"
    now = int(time.time())
    query = fill_in(target.get("expr") or target["query"], turn)
    proxy = stack.url("grafana", f"/api/datasources/proxy/uid/{uid}")
    if query == turn:
        trace = fetch(f"{proxy}/api/v2/traces/{turn}")["trace"]
        return [s for r in trace["resourceSpans"] for scope in r["scopeSpans"] for s in scope["spans"]]
    if uid == "tempo" and "_over_time(" not in query:
        found = fetch(f"{proxy}/api/search?" + urlencode({"q": query, "limit": 100, "start": now - 3600, "end": now + 60})).get("traces") or []
        # The columns of the table.
        columns = re.findall(r"(?:span|resource)\.([\w.]+)", query.partition("select(")[2])
        if missing := [name for name in columns if found and f'"{name}"' not in json.dumps(found)]:
            raise ValueError(f"no value for {', '.join(missing)}")
        return found
    field = "expr" if uid == "prometheus" else "query"
    return rows(fetch(stack.url("grafana", "/api/ds/query"), {
        # Charts are drawn in whole steps, so what just happened is in one that ends soon.
        "from": str((now - 3600) * 1000), "to": str((now + 60) * 1000),
        "queries": [{**target, field: query, "datasource": {"type": uid, "uid": uid}, "intervalMs": 60_000, "maxDataPoints": 500}]}))


def check_queries(stack, turn):
    """Every query of every dashboard that Grafana loaded."""
    def one(job):
        uid, panel, target = job
        where = f"{uid}, {panel['title']}"
        try:
            found = ask(stack, target, turn)
        except (OSError, ValueError, KeyError) as error:
            return f"{where}: {error}"
        if not found:
            return f"{where}: found nothing"
        wanted = EXACT.get((uid, panel["title"]))
        # The overview has two panels called Turns. Only the number is exact.
        if wanted is not None and panel["type"] == "stat" and found[-1][-1] != wanted:
            return f"{where}: shows {found[-1][-1]}, not {wanted}"
        return None

    jobs = []
    for path in sorted((ROOT / "grafana" / "dashboards").glob("*.json")):
        loaded = fetch(stack.url("grafana", f"/api/dashboards/uid/{path.stem}"))["dashboard"]
        jobs += [(path.stem, panel, target) for panel in loaded["panels"] for target in panel["targets"]]
    with ThreadPoolExecutor(4) as pool:
        problems = [p for p in pool.map(one, jobs) if p]
    for label in ("agent", "client", "host", "orchestrator"):
        path = f"/api/datasources/uid/prometheus/resources/api/v1/label/{label}/values?" + urlencode({"match[]": "stintd_turns_total"})
        if not fetch(stack.url("grafana", path)).get("data"):
            problems.append(f"the list of {label}s is empty")
    return problems


def look(browser, url, folder):
    """The page a person would see, as HTML."""
    done = subprocess.run(
        [browser, "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage", "--no-first-run",
         f"--user-data-dir={folder}", "--window-size=1600,2400", "--timeout=20000", "--virtual-time-budget=20000", "--dump-dom", url],
        capture_output=True, text=True, timeout=40)
    return done.stdout


def check_pages(stack, turn, folder):
    """Open every dashboard. This also runs the timeline panel inside this Grafana."""
    binary = browser.find()
    if binary is None:
        if os.environ.get("CI"):
            return ["there is no browser to open the dashboards with"]
        print("      skipped opening the dashboards, because no Chrome or Chromium was found")
        return []
    files = sorted((ROOT / "grafana" / "dashboards").glob("*.json"))
    titles = {path.stem: [p["title"] for p in json.loads(path.read_text())["panels"]] for path in files}
    # Charts are drawn in whole steps of five minutes, so look a little ahead.
    query = f"?kiosk&from=now-1h&to=now%2B10m&var-session={SESSION}&var-turn={turn}"

    def wrong(uid, text):
        problems = [f"{uid} in the browser: {bad!r}" for bad in BROKEN if bad in text]
        problems += [f"{uid} in the browser: no panel {title!r}" for title in titles[uid] if title not in text]
        if uid == "stintd-timeline" and "Canary prompt" not in text:
            problems.append(f"{uid} in the browser: the timeline does not show the turn")
        return problems

    pages = {uid: stack.url("grafana", f"/d/{uid}{query}") for uid in titles}
    return browser.wait_until_right(pages, wrong, folder / "browser", PAGE_SECONDS, binary)


def send(folder, settings, signals=("traces", "metrics")):
    """Send the made-up turn with the real commands. Return what went wrong."""
    home = folder / "home"
    projects = home / ".claude" / "projects" / "canary"
    projects.mkdir(parents=True)
    in_t3_code(home)
    stintd = Stintd(home, settings)

    def doctor():
        """Every backend must accept what `stintd doctor` sends."""
        checks = json.loads(stintd("doctor", "--json")[1])["checks"]
        return [f"doctor, {c['name']}: {c['message']}" for c in checks if c["name"] in signals and c["status"] != "ok"]

    if problems := wait_for("backends accept data", doctor, START_SECONDS):
        return problems
    # Metrics only count what happens after the first run, and the activity takes two seconds.
    stintd("sync")
    time.sleep(2.5)
    (projects / f"{SESSION}.jsonl").write_text(transcript(), encoding="utf-8")

    def sent():
        code, output = stintd("sync")
        found = [] if code == 0 else [f"sync: {output.strip()}"]
        state = json.loads(stintd("doctor", "--json")[1])["checks"]
        saved = next(c["message"] for c in state if c["name"] == "saved")
        # One turn, two model calls and two tools.
        return found or ([] if saved.startswith("5 events, 0 spans waiting") else [f"sync: {saved}"])

    return wait_for("stintd sends everything", sent, 60)


def settings(url, protobuf=False):
    """The settings in docs/backends.md, with addresses made by url(service, path)."""
    found = {"traces-url": url("tempo", "/v1/traces"), "metrics-url": url("prometheus", "/api/v1/otlp/v1/metrics")}
    if protobuf:
        for signal in ("traces", "metrics"):
            found |= {f"{signal}-encoding": "protobuf", f"{signal}-compression": "gzip"}
    return found


def check(stack, folder, protobuf=False):
    # The timeline shows the prompt, so this also turns content on.
    if problems := send(folder, settings(stack.url, protobuf) | {"content": "no_tool_content"}):
        return problems

    def started():
        return [] if fetch(stack.url("grafana", "/api/health"))["database"] == "ok" else ["not ready"]

    if problems := wait_for("Grafana starts", started, START_SECONDS):
        return [f"Grafana did not start: {problems[0]}"]
    turn = ""

    def arrived():
        nonlocal turn
        query = urlencode({"q": f'{{ span.gen_ai.conversation.id = "{SESSION}" }}'})
        traces = fetch(stack.url("grafana", f"/api/datasources/proxy/uid/tempo/api/search?{query}")).get("traces")
        if not traces:
            return ["the turn did not arrive in Tempo"]
        turn = traces[0]["traceID"].zfill(32)
        return check_queries(stack, turn)

    if problems := wait_for("every query finds it", arrived, ARRIVE_SECONDS, every=3):
        return problems
    return wait_for("every dashboard opens", lambda: check_pages(stack, turn, folder), 0)


def run(stack, folder, check):
    """Start the containers, check them, and remove them. Return the exit code."""
    try:
        started = stack.compose("up", "-d", "--quiet-pull", check=False)
        problems = check(stack, folder)
        logs = started + stack.compose("logs", "--no-color", "--tail=40", check=False) if problems else ""
    finally:
        stack.compose("down", "-v", "--timeout", "0", check=False)
    print(f"{'FAIL' if problems else 'ok  '}  " + "  ".join(f"{k} {v}" for k, v in stack.versions.items()))
    for problem in problems:
        print(f"      {problem}")
    print(logs, end="")
    return 1 if problems else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--latest", action="store_true", help="use the newest releases, not those in the Compose example")
    parser.add_argument("--protobuf", action="store_true", help="send protobuf with gzip, not plain JSON")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="stintd-canary-", ignore_cleanup_errors=True) as name:
        folder = Path(name)
        return run(Stack(args.latest, folder), folder, lambda *a: check(*a, protobuf=args.protobuf))


if __name__ == "__main__":
    sys.exit(main())
