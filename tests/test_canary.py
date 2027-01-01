"""The canary must test what docs/backends.md tells people to do. It is not run here."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import t3code

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "canary"))
import backends  # noqa: E402
import fake_model  # noqa: E402
import hooks  # noqa: E402
import recipes  # noqa: E402

TITLES = {"collector": "OpenTelemetry Collector", "jaeger": "Jaeger", "victoria": "VictoriaMetrics and VictoriaTraces"}
# The ports in the Compose example.
PORTS = {"tempo": 4318, "prometheus": 9090}


class Docs(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / "docs" / "backends.md").read_text(encoding="utf-8")
        self.sections = dict(re.findall(r"^## (.+?)\n(.*?)(?=^## |\Z)", self.text, re.M | re.S))

    def check(self, title, used):
        shown = dict(re.findall(r"^stintd config set (\S+) (\S+)$", self.sections[title], re.M))
        self.assertEqual(shown, used)
        self.assertIn("*Tested in canary", self.sections[title])

    def test_the_docs_show_the_settings_that_the_canary_uses(self):
        self.assertEqual(set(TITLES), set(recipes.RECIPES))
        for recipe, title in TITLES.items():
            with self.subTest(recipe=recipe):
                self.check(title, recipes.settings(
                    recipe, lambda service, path: f"http://localhost:{recipes.SERVICES[service][4][0]}{path}"))

    def test_the_docs_show_the_settings_for_tempo_and_prometheus(self):
        self.check("Tempo and Prometheus", backends.settings(lambda service, path: f"http://localhost:{PORTS[service]}{path}"))

    def test_the_table_agrees_with_each_section(self):
        table = dict(re.findall(r"^\| \[(.+?)\]\(#.*\| (.+?) \|$", self.text, re.M))
        labels = {}
        for title, section in self.sections.items():
            if label := re.match(r"\n\*(Tested in canary|From \[?documentation)", section):
                labels[title] = label.group(1).replace("[", "").lower()
        self.assertEqual(table, labels)
        self.assertEqual({title for title, label in table.items() if label == "tested in canary"},
                         {"Tempo and Prometheus", *TITLES.values()})


class Hooks(unittest.TestCase):
    def test_the_docs_show_what_the_canary_runs(self):
        text = (ROOT / "docs" / "hooks.md").read_text(encoding="utf-8")
        self.assertEqual(set(hooks.snippets()), set(hooks.AGENTS))
        for section in re.findall(r"^### .+?\n(.*?)(?=^##|\Z)", text, re.M | re.S):
            if not (name := re.search(r"^```json (\S+)$", section, re.M)):
                continue
            agent = hooks.AGENTS[name.group(1)]
            with self.subTest(agent=name.group(1)):
                tested = re.search(r"^\*Tested in canary with [^*]* (\d+\.\d+\.\d+)(.*)\.\*$", section, re.M)
                self.assertEqual(tested.group(1), agent.version)
                self.assertEqual(("interrupted" in tested.group(2), "failed" in tested.group(2)),
                                 ("interrupt" in agent.ways, "error" in agent.ways))
                self.assertIn(f"`~/{agent.file}`", section)

    def test_every_agent_is_run_on_github(self):
        workflow = (ROOT / ".github" / "workflows" / "canary.yml").read_text(encoding="utf-8")
        self.assertIn(f"agent: [{', '.join(hooks.AGENTS)}]", workflow)

    def test_no_agent_gets_out(self):
        for name in hooks.AGENTS:
            with self.subTest(agent=name), tempfile.TemporaryDirectory() as home:
                run = hooks.Run(name, "permission", "agent", Path(home))
                _, environment = run.prepare("http://127.0.0.1:1")
                for variable in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                    self.assertEqual(environment[variable], "http://127.0.0.1:1")
                self.assertEqual(environment["HOME"], home)
                ssh = shutil.which("ssh", path=environment["PATH"])
                self.assertEqual(Path(ssh).parent, Path(home) / "bin")
                self.assertEqual(subprocess.run([ssh, "git@agent.invalid"], timeout=10).returncode, 255)
                self.assertEqual((run.home / "ssh.log").read_text(), "ssh git@agent.invalid\n")

    def run_with(self, *states, way="permission", status=hooks.ASKS, **more):
        """What the canary says about made-up calls of the hooks of Codex."""
        with tempfile.TemporaryDirectory() as home:
            run = hooks.Run("codex", way, "codex", Path(home))
            run.work.mkdir()
            (run.work / hooks.MADE).touch()
            run.pid, run.status = 10, [status]
            calls = []
            for said in states:
                state, _, reason = said.partition(":")
                end = said == hooks.END
                live = {"state": state, "reason": reason or None, "session_id": "s1", "cwd": str(run.work), "pid": 10}
                calls.append({"arguments": ["--end"] if end else ["--state", state, *(["--reason", reason] if reason else [])],
                              "code": 0, "output": "", "event": "Made up", "session": "s1", "parents": [] if end else [10, 9],
                              "live": [] if end else [live], **more})
            return run.problems_with(calls)

    def test_what_the_canary_finds(self):
        self.assertEqual(self.run_with(*hooks.ALLOWED), [])
        self.assertEqual(self.run_with(*hooks.ALLOWED, hooks.END), [])
        self.assertIn("expected the hooks to say", self.run_with(*hooks.TURN)[0])
        self.assertIn("showed ['working']", self.run_with(*hooks.ALLOWED, status="working")[0])
        self.assertIn("is not the agent", self.run_with(*hooks.ALLOWED, parents=[11])[-1])
        self.assertIn("the live state is []", self.run_with(*hooks.ALLOWED, live=[])[0])
        self.assertIn("ended with 1", self.run_with(*hooks.ALLOWED, code=1)[0])


class FakeModel(unittest.TestCase):
    SHELL = {"name": "exec_command", "parameters": {"required": ["cmd"], "properties": {
        "cmd": {"type": "string"}, "sandbox_permissions": {"enum": ["use_default", "require_escalated"]}}}}

    def ask(self, url, path, **request):
        with urllib.request.urlopen(urllib.request.Request(url + path, json.dumps(request).encode()), timeout=10) as answer:
            return answer.headers["Content-Type"], answer.read().decode()

    def test_each_api_as_one_object(self):
        done = [{"type": "function_call_output", "role": "tool", "call_id": "call_1"}]
        with fake_model.running("touch it") as (url, _):
            for path, tool, call, text in (
                ("/v1/responses", {"type": "function", **self.SHELL}, lambda a: json.loads(a["output"][0]["arguments"]),
                 lambda a: a["output"][0]["content"][0]["text"]),
                ("/v1/chat/completions", {"type": "function", "function": self.SHELL},
                 lambda a: json.loads(a["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]),
                 lambda a: a["choices"][0]["message"]["content"]),
                ("/v1/messages", {"name": "Bash", "input_schema": self.SHELL["parameters"]}, lambda a: a["content"][0]["input"],
                 lambda a: a["content"][0]["text"]),
            ):
                with self.subTest(path=path):
                    about = "input" if path.endswith("responses") else "messages"
                    kind, answer = self.ask(url, path, model="m", tools=[tool], **{about: []})
                    self.assertEqual((kind, call(json.loads(answer))), ("application/json", {"cmd": "touch it"}))
                    _, answer = self.ask(url, path, model="m", tools=[tool], **{about: done})
                    self.assertEqual(text(json.loads(answer)), fake_model.REPLY)

    def test_responses_as_a_stream(self):
        with fake_model.running("touch it", asks=True) as (url, _):
            kind, answer = self.ask(url, "/v1/responses", model="m", stream=True, input="hello", tools=[self.SHELL])
        events = [json.loads(line[6:]) for line in answer.splitlines() if line.startswith("data: ")]
        self.assertEqual(kind, "text/event-stream")
        self.assertEqual([e["type"] for e in events], [
            "response.created", "response.output_item.added", "response.output_item.done", "response.completed"])
        self.assertEqual(json.loads(events[2]["item"]["arguments"]), {"cmd": "touch it", "sandbox_permissions": "require_escalated"})
        self.assertEqual(events[3]["response"]["usage"]["total_tokens"], fake_model.INPUT + fake_model.CACHED + fake_model.OUTPUT)

    def test_it_fails_when_told_to_and_refuses_other_servers(self):
        with fake_model.running(fails=True) as (url, requests):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.ask(url, "/v1/messages", model="m")
            self.assertEqual(caught.exception.code, 400)
            caught.exception.close()
            # Not the proxy of whoever runs the tests.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": url, "https": url}))
            for other in ("http://agent.invalid/", "https://agent.invalid/"):
                with self.subTest(other=other), self.assertRaises(urllib.error.URLError) as caught:
                    opener.open(other, timeout=10)
                if isinstance(caught.exception, urllib.error.HTTPError):
                    self.assertEqual(caught.exception.code, 403)
                    caught.exception.close()
            self.assertEqual(requests[1:], ["GET http://agent.invalid/", "CONNECT agent.invalid:443"])


class MadeUp(unittest.TestCase):
    def test_t3_code_ran_the_session(self):
        with tempfile.TemporaryDirectory() as home:
            backends.in_t3_code(Path(home))
            self.assertEqual(t3code.read(t3code.state_dir({"HOME": home})), ({("claude", backends.SESSION): 0}, []))

    def test_every_variable_is_filled_in(self):
        for path in (ROOT / "grafana" / "dashboards").glob("*.json"):
            for panel in json.loads(path.read_text(encoding="utf-8"))["panels"]:
                for target in panel["targets"]:
                    query = backends.fill_in(target.get("expr") or target["query"], "0")
                    # Grafana's own, such as $__range, are filled in by its server.
                    self.assertNotRegex(query, r"\$\{?[a-z]", f"{path.name}, {panel['title']}")


class ReadBack(unittest.TestCase):
    def test_jaeger_answers_in_one_or_more_chunks(self):
        chunk = lambda name: json.dumps({"result": {"resourceSpans": [{"scopeSpans": [{"spans": [
            {"attributes": [{"key": "name", "value": {"stringValue": name}}]}]}]}]}})
        stack = mock.Mock()
        for names in (["a"], ["a", "b"]):
            with self.subTest(chunks=len(names)):
                answer = "\n".join(map(chunk, names)) + "\n\n"
                with mock.patch.object(recipes, "fetch_text", return_value=answer):
                    self.assertEqual(recipes.jaeger_spans(stack), [{"name": name} for name in names])

    def test_a_content_attribute_is_a_problem(self):
        spans = [{"gen_ai.operation.name": name, "gen_ai.conversation.id": recipes.SESSION} for name in recipes.SPANS]
        spans[0]["gen_ai.usage.output_tokens"] = 2 * recipes.OUTPUT
        self.assertEqual(recipes.check_spans(spans), [])
        for name in recipes.CONTENT:
            with self.subTest(name=name):
                problems = recipes.check_spans([{**spans[0], name: ""}, *spans[1:]])
                self.assertEqual(problems, [f"traces: {name} was sent although content is off"])


if __name__ == "__main__":
    unittest.main()
