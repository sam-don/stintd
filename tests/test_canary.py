"""The canary must test what docs/backends.md tells people to do. It is not run here."""

import contextlib
import ctypes
import errno
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import t3code

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "canary"))
import agents  # noqa: E402
import backends  # noqa: E402
import fake_model  # noqa: E402
import hooks  # noqa: E402
import macos_probe  # noqa: E402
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


LINUX = unittest.skipUnless(sys.platform == "linux", "canary/hooks.py reads /proc and starts setsid")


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

    def test_every_package_is_pinned(self):
        for name, agent in hooks.AGENTS.items():
            with self.subTest(agent=name):
                about, lock = (json.loads((hooks.PINNED / agent.command / file).read_text())
                               for file in ("package.json", "package-lock.json"))
                self.assertEqual(lock["packages"][""]["dependencies"], about["dependencies"])
                [(package, version)] = about["dependencies"].items()
                self.assertRegex(version, r"^\d+\.\d+\.\d+$")
                self.assertEqual(lock["packages"][f"node_modules/{package}"]["version"], version)
                for path, needed in lock["packages"].items():
                    if path:
                        self.assertTrue(needed["resolved"].startswith("https://registry.npmjs.org/"), path)
                        self.assertTrue(needed["integrity"].startswith("sha512-"), path)

    def test_installing_uses_nothing_of_yours(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(hooks.subprocess, "run") as run, \
                mock.patch.dict("os.environ", {"NPM_TOKEN": "made-up"}):
            hooks.install(hooks.AGENTS, Path(folder))
            self.assertTrue((Path(folder) / "codex" / "package-lock.json").exists())
        npm = [call for call in run.call_args_list if call.args[0][0] == "npm"]
        self.assertEqual(len(npm), len(hooks.AGENTS))
        for call in npm:
            self.assertEqual(call.args[0][:3], ["npm", "ci", "--ignore-scripts"])
        for call in run.call_args_list:
            self.assertEqual(set(call.kwargs["env"]), {"PATH", "HOME", "TERM", "LANG", "NPM_CONFIG_GLOBALCONFIG"})
            self.assertNotEqual(call.kwargs["env"]["HOME"], os.environ["HOME"])

    def test_no_agent_gets_out(self):
        url = "http://127.0.0.1:1"
        for name in hooks.AGENTS:
            with self.subTest(agent=name), tempfile.TemporaryDirectory() as folder:
                # A quote in the name must not break the scripts.
                home = Path(folder).resolve() / "it's"
                home.mkdir()
                run = hooks.Run(name, "permission", "agent", home)
                _, environment = run.prepare(url)
                for variable in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                    self.assertEqual(environment[variable], url)
                self.assertEqual((environment["HOME"], environment["NODE_USE_ENV_PROXY"]), (str(home), "1"))
                ssh = shutil.which("ssh", path=environment["PATH"])
                self.assertEqual(Path(ssh).parent, home / "bin")
                self.assertEqual(subprocess.run([ssh, "git@agent.invalid"], timeout=10).returncode, 255)
                git = subprocess.run(["git", "ls-remote", "git@agent.invalid:a/b"], env=environment, cwd=run.work,
                                     capture_output=True, timeout=10)
                self.assertNotEqual(git.returncode, 0)
                refused = (home / "ssh.log").read_text().splitlines()
                self.assertEqual((refused[0], len(refused)), ("ssh git@agent.invalid", 2))
                # The work folder is a repository, and nothing around it is.
                top = lambda folder: subprocess.run(["git", "rev-parse", "--show-toplevel"], env=environment, cwd=folder,
                                                    capture_output=True, text=True, timeout=10).stdout.strip()
                self.assertEqual((top(run.work), top(home / "bin")), (str(run.work), ""))

    def test_asking_for_the_version_is_isolated_too(self):
        with tempfile.TemporaryDirectory() as folder:
            agent, seen = Path(folder) / "agent", Path(folder) / "seen"
            agent.write_text(f"#!/bin/sh\nenv > '{seen}'\nsleep 60 > /dev/null 2>&1 &\necho v1.2.3\n")
            agent.chmod(0o755)
            self.assertEqual(hooks.version_of(agent), "1.2.3")
            environment = dict(line.split("=", 1) for line in seen.read_text().splitlines())
        self.assertIn("HTTPS_PROXY", environment)
        self.assertEqual(environment["NODE_USE_ENV_PROXY"], "1")
        # What it left behind was stopped.
        self.assertEqual(hooks.running_in(environment["HOME"]), [])

    @LINUX
    def test_a_connection_to_another_computer_is_seen(self):
        # Connecting a UDP socket sends nothing. The address is one that is only for documentation.
        code = ("import socket, sys; s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect((sys.argv[1], 9));"
                "import sys; print(flush=True); sys.stdin.read()")
        for address, found in (("192.0.2.1", 1), ("127.0.0.1", 0)):
            with self.subTest(address=address), tempfile.TemporaryDirectory() as home, hooks.Watch(home) as watch:
                process = subprocess.Popen([sys.executable, "-c", code, address], env={"HOME": home}, stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                with process:
                    if not process.stdout.readline():
                        self.skipTest("this computer has no network")
                    deadline = time.monotonic() + (10 if found else 0.3)
                    while not watch.found and time.monotonic() < deadline:
                        time.sleep(0.01)
                    process.stdin.write(b"\n")
                self.assertEqual(len(watch.found), found)
                self.assertEqual([one for one in watch.found if not one.endswith(" to 192.0.2.1:9")], [])

    @LINUX
    def test_the_stand_in(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            run = hooks.Run("codex", "headless", "agent", home)
            _, environment = run.prepare("http://127.0.0.1:1")
            def say(given, *arguments, **more):
                return subprocess.Popen([home / "bin" / "stintd", "hook", "--agent", "codex", *arguments],
                                        env={**environment, **more}, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL), given
            def wait(*started):
                for process, given in started:
                    process.communicate(given, timeout=30)
                return [process.returncode for process, _ in started]
            given = json.dumps({"session_id": "s1", "cwd": str(run.work), "hook_event_name": "Stop"}).encode()
            me = str(os.getpid())
            self.assertEqual(wait(say(given, "--state", "idle", "--stdin", "--pid", me)), [0])
            [call] = run.calls()
            self.assertEqual((call["code"], call["event"], call["lost"], call["parents"][0]), (0, "Stop", [], os.getpid()))
            self.assertEqual([(s["state"], s["pid"]) for s in call["live"]], [("idle", os.getpid())])
            self.assertLess(call["began"], call["ended"])
            # Every call is noted, also when something is wrong with it, or when several come at once.
            wrong = [(b"[]", me), (b"no json", me), (given, "4194305"), (given, "none")]
            self.assertEqual(wait(*(say(text, "--state", "idle", "--stdin", "--pid", pid) for text, pid in wrong)), [1] * 4)
            self.assertEqual([call["code"] for call in run.calls()], [0, 1, 1, 1, 1])
            # Nothing is said when the agent hides where to save it, because that could be your own folder.
            self.assertEqual(wait(say(given, "--end", "--stdin", HOME="/nonexistent")), [1])
            self.assertEqual((run.calls()[-1]["lost"], run.calls()[-1]["code"]), (["HOME"], None))
            self.assertEqual([state for state, _ in run.look()], ["idle"])

    @LINUX
    def test_a_question_that_comes_in_pieces(self):
        with tempfile.TemporaryDirectory() as folder:
            terminal = hooks.Terminal(["true"], folder, {"PATH": os.environ["PATH"]})
            self.addCleanup(terminal.close)
            terminal.process.wait(10)
            with mock.patch.object(terminal, "press") as press:
                for piece in (b"text\x1b", b"[6", b"n\x1b[c", b"more", b"\x1b]11;", b"?\x07"):
                    terminal.take(piece)
            self.assertEqual([call.args[0][:4] for call in press.call_args_list], [b"\x1b[1;", b"\x1b[?6", b"\x1b]11"])

    def test_a_program_that_cannot_start_leaves_nothing_open(self):
        before = len(os.listdir("/dev/fd"))
        with self.assertRaises(OSError):
            hooks.Terminal(["true"], "/nonexistent", {})
        self.assertEqual(len(os.listdir("/dev/fd")), before)

    def test_an_unknown_way_is_a_mistake(self):
        for arguments, code in ((["--way", "nonsense"], 2), (["--way", "error", "codex"], None)):
            with self.subTest(arguments=arguments), contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.redirect_stdout(io.StringIO()) as shown, mock.patch.object(hooks, "find", return_value="codex"), \
                    mock.patch.object(hooks, "version_of", return_value="1.2.3"):
                if code:
                    with self.assertRaises(SystemExit) as caught:
                        hooks.main(arguments)
                    self.assertEqual(caught.exception.code, code)
                else:
                    self.assertEqual(hooks.main(arguments), 1)
                    self.assertIn("nothing was run", shown.getvalue())

    def calls(self, work, *states, **more):
        """Made-up calls of hooks that run one after the other."""
        for number, said in enumerate(states):
            state, _, reason = said.partition(":")
            end = said == hooks.END
            live = {"state": state, "reason": reason or None, "session_id": "s1", "cwd": str(work), "pid": 10}
            arguments = ["--end"] if end else ["--state", state, *(["--reason", reason] if reason else []), "--pid", "10"]
            yield {"began": 10 * number, "ended": 10 * number + 5, "arguments": arguments, "code": 0, "output": "", "lost": [],
                   "event": "Made up", "session": "s1", "parents": [] if end else [10, 9], "live": [] if end else [live], **more}

    def run_with(self, *states, name="codex", status=(hooks.ASKS, "hook"), change=lambda calls: None, **more):
        """What the canary says about made-up calls."""
        with tempfile.TemporaryDirectory() as home:
            run = hooks.Run(name, "permission", "agent", Path(home))
            run.work.mkdir()
            (run.work / hooks.MADE).touch()
            run.pid, run.status = 10, [status]
            calls = list(self.calls(run.work, *states, **more))
            change(calls)
            return run.problems_with(calls)

    def test_what_the_canary_finds(self):
        self.assertEqual(self.run_with(*hooks.ALLOWED), [])
        self.assertIn("expected the hooks to say", self.run_with(*hooks.TURN)[0])
        self.assertIn("showed [('working', 'hook')]", self.run_with(*hooks.ALLOWED, status=("working", "hook"))[0])
        self.assertIn("showed [('blocked:permission', 'native')]", self.run_with(*hooks.ALLOWED, status=(hooks.ASKS, "native"))[0])
        self.assertIn("is not the agent", self.run_with(*hooks.ALLOWED, parents=[11])[-1])
        self.assertIn("is not the agent", self.run_with(*hooks.ALLOWED, parents=[])[-1])
        self.assertIn("the live state is []", self.run_with(*hooks.ALLOWED, live=[])[0])
        self.assertIn("ended with 1", self.run_with(*hooks.ALLOWED, code=1)[0])
        self.assertIn("does not give its hooks HOME", self.run_with(*hooks.ALLOWED, lost=["HOME"])[0])

    def test_only_gemini_may_say_the_end_again(self):
        twice = [*hooks.ALLOWED, hooks.END]
        self.assertIn("expected the hooks to say", self.run_with(*twice)[0])
        self.assertEqual(self.run_with(*twice, name="gemini-cli"), [])
        self.assertEqual(self.run_with(*twice, hooks.END, name="gemini-cli"), [])
        self.assertIn("expected the hooks to say", self.run_with(*twice, hooks.END, hooks.END, name="gemini-cli")[0])
        # Each of them is checked too.
        [problem] = self.run_with(*twice, name="gemini-cli", change=lambda calls: calls[-1].update(code=1, output="late"))
        self.assertIn("ended with 1: late", problem)

    def test_hooks_side_by_side(self):
        def overlap(calls):
            calls[0].update(ended=15, live=calls[1]["live"])
        self.assertEqual(self.run_with(*hooks.ALLOWED, change=overlap), [])
        # Not when the other one began after it ended, or when the later one is hidden.
        def apart(calls):
            calls[0].update(live=calls[1]["live"])
        self.assertIn("the live state is", self.run_with(*hooks.ALLOWED, change=apart)[0])
        def hidden(calls):
            calls[0].update(ended=15)
            calls[1].update(live=calls[0]["live"])
        self.assertIn("the live state is", self.run_with(*hooks.ALLOWED, change=hidden)[0])


class Agents(unittest.TestCase):
    def test_only_what_runs_in_this_home_is_stopped(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as other:
            programs = [subprocess.Popen([sys.executable, "-c", "import sys; print(flush=True); sys.stdin.read()"], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, env={**os.environ, "HOME": folder}) for folder in (home, other)]
            try:
                for program in programs:
                    program.stdout.readline()
                self.assertEqual(agents.running_in(home), [programs[0].pid])
                # One that has ended counts as gone, also before its parent has asked for it.
                agents.stop_leftovers(home)
                self.assertEqual(agents.running_in(home), [])
                self.assertIsNone(programs[1].poll())
            finally:
                for program in programs:
                    program.communicate()

    def test_what_an_agent_is_called(self):
        sessions = [{"pid": os.getpid()}, {"pid": None}, {"pid": 2 ** 22 + 1}]
        self.assertEqual(list(agents.names_of("claude", sessions).values()), [False])
        with mock.patch.object(agents, "named", lambda pid, names: names == ("claude",)):
            self.assertEqual(list(agents.names_of("claude", sessions).values()), [True])
        self.assertEqual(agents.names_of("grok", sessions), {}, "stintd knows it by its locks")


class GeminiTelemetry(unittest.TestCase):
    """The canary notices when a call that is in the files could count again from the telemetry."""

    CALL = {"type": "model_call", "id": "a1", "session_id": "s1", "model": "made-up", "tokens": {"input": 5}}

    def problems(self, *records, read=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / agents.TELEMETRY
            path.parent.mkdir()
            path.write_text("\n".join(json.dumps(r, indent=2) for r in records) + "\n", encoding="utf-8")
            read = [{**self.CALL, "id": "otlp:helper-1"}] * 2 if read is None else read
            with mock.patch.object(agents, "read_events", return_value=[{"type": "turn"}, self.CALL, self.CALL, *read]):
                found = agents.gemini_problems([{"type": "turn"}, self.CALL, self.CALL], Path(folder))
            self.assertEqual('"role": "main"' in path.read_text(), bool(found and "to have the calls" in found[0] and "main" in str(records)))
            return found

    def test_each_call_of_the_file_is_a_main_one(self):
        def response(role, session="s1"):
            return {"attributes": {"event.name": "gemini_cli.api_response", "role": role, "session.id": session}}

        other = {"resource": {}}
        self.assertEqual(self.problems(other, response("main"), {"attributes": {"event.name": "x"}}, response("main"), other), [])
        for changed in ((response("main"),), (response("main"), response("utility_tool")), (response("main"), response(None)),
                        (response("main"), response("main", "s2")), ()):
            self.assertEqual(len(self.problems(*changed)), 1)
        # What stintd itself makes of these records.
        for read in ([], [{**self.CALL, "id": "otlp:helper-1"}], [{**self.CALL, "id": "otlp:helper-1", "tokens": None}] * 2):
            self.assertIn("from the telemetry", self.problems(response("main"), response("main"), read=read)[0])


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

    def test_a_request_in_chunks_and_the_next_one(self):
        request = json.dumps({"model": "m", "input": ["hello"]}).encode()
        with fake_model.running() as (url, _):
            connection = http.client.HTTPConnection(url.removeprefix("http://"), timeout=10)
            self.addCleanup(connection.close)
            # The second one only arrives if the first was read to its end.
            for _ in range(2):
                connection.request("POST", "/v1/responses", iter([request[:9], request[9:]]), encode_chunked=True,
                                   headers={"Transfer-Encoding": "chunked"})
                answer = json.loads(connection.getresponse().read())
                self.assertEqual(answer["output"][0]["content"][0]["text"], fake_model.REPLY)

    def test_only_known_paths_are_a_model(self):
        with fake_model.running() as (url, _):
            _, answer = self.ask(url, "/v1/completions", model="m")
        self.assertNotIn("choices", json.loads(answer))

    def test_a_tool_runs_in_the_folder_that_was_given(self):
        schema = {"properties": {"Cwd": {"type": "string"}, "CommandLine": {"type": "string"}}, "required": ["Cwd", "CommandLine"]}
        with fake_model.running("touch it", cwd="/work/demo") as (url, _):
            _, answer = self.ask(url, "/v1/responses", model="m", input=[], tools=[{"name": "run_command", "parameters": schema}])
        self.assertEqual(json.loads(json.loads(answer)["output"][0]["arguments"]), {"Cwd": "/work/demo", "CommandLine": "touch it"})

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



class MacosProbe(unittest.TestCase):
    """What needs no Mac."""

    def test_the_sizes_are_those_of_the_headers(self):
        self.assertEqual([macos_probe.BSD_INFO.size, macos_probe.FD_INFO.size, macos_probe.FILE_INFO.size, macos_probe.FLOCK.size],
                         [136, 8, 1200, 24])

    def test_arguments_and_what_follows_them(self):
        start = (2).to_bytes(4, sys.byteorder) + b"/bin/made-up\0\0\0\0"
        self.assertEqual(macos_probe.split_arguments(start + b"made-up\0\0A=1\0B=2\0"), (b"/bin/made-up", [b"made-up", b""], b"A=1\0B=2\0"))
        # The system cuts it off here when it hides the variables.
        self.assertEqual(macos_probe.split_arguments(start + b"made-up\0-x\0"), (b"/bin/made-up", [b"made-up", b"-x"], b""))

    def test_what_the_system_adds_after_the_variables(self):
        self.assertEqual(macos_probe.added(b"\0\0a=1\0b=\0\0"), (2, ["a", "b"]))
        self.assertEqual(macos_probe.added(b"a=1\0"), (0, ["a"]))
        self.assertEqual(macos_probe.added(b""), (0, []))

    def test_what_hidden_variables_mean(self):
        for restricted, off, result in (
            ({"a": "hidden"}, False, "PASS"), ({"a": "hidden"}, None, "PASS"), ({"a": "hidden", "b": "visible"}, None, "FAIL"),
            ({"a": "visible"}, False, "FAIL"), ({"a": "visible"}, True, "NOT SHOWN"), ({"a": "visible"}, None, "NOT SHOWN"),
            ({"a": "hidden", "b": "unclear"}, True, "FAIL"), ({}, False, "NOT SHOWN"),
        ):
            with self.subTest(restricted=restricted, off=off):
                self.assertEqual(macos_probe.judge(restricted, off)[0], result)

    def test_a_failure_is_not_an_empty_answer(self):
        def answers(answer, number=0):
            def made_up():
                if number:
                    ctypes.set_errno(number)
                return answer
            return made_up

        # Left by something else.
        ctypes.set_errno(errno.EPERM)
        self.assertEqual(macos_probe.call(answers(0)), 0)
        self.assertEqual(macos_probe.call(answers(5, errno.EPERM)), 5)
        for answer in (0, -1):
            with self.assertRaises(ProcessLookupError):
                macos_probe.call(answers(answer, errno.ESRCH))

    def test_an_answer_that_grows_is_asked_again(self):
        def has(many):
            def ask(buffer, size):
                sizes.append(size)
                buffer[:min(many, size)] = b"x" * min(many, size)
                return min(many, size)
            return ask

        for many, expected in ((0, [4]), (3, [4]), (4, [4, 8]), (20, [4, 8, 16, 32])):
            sizes = []
            self.assertEqual(macos_probe.fetch(has(many), 4), b"x" * many)
            self.assertEqual(sizes, expected)
        with self.assertRaisesRegex(OSError, "does not fit in 32 bytes"):
            macos_probe.fetch(has(32), 4)

    def test_what_makes_it_fail(self):
        def stops(report):
            raise OSError("made up")

        for probe, code in ((lambda report: report.check("a", True), 0), (lambda report: report.say(macos_probe.NOT_SHOWN, "a"), 0),
                            (lambda report: report.check("a", False), 1), (lambda report: None, 1), (stops, 1)):
            report, printed = macos_probe.Report(), io.StringIO()
            with contextlib.redirect_stdout(printed):
                report.run("made up", probe)
                self.assertEqual(report.summary(), code, printed.getvalue())


if __name__ == "__main__":
    unittest.main()
