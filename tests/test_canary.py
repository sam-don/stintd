"""The canary must test what docs/backends.md tells people to do. It is not run here."""

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import t3code

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "canary"))
import backends  # noqa: E402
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
