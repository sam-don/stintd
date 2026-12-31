import importlib.util
import json
import re
import unittest
from pathlib import Path

import isolated  # noqa: F401
from stintd.events import ORCHESTRATORS, ModelCall, Tokens, ToolCall, Turn
from stintd.otlp import span
from stintd.store import counts

GRAFANA = Path(__file__).parents[1] / "grafana"
spec = importlib.util.spec_from_file_location("build_dashboards", GRAFANA / "build.py")
build_dashboards = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_dashboards)
SENT = (Path(__file__).parents[1] / "src/stintd/otlp.py").read_text(encoding="utf-8")

TURN = Turn("claude", "s1", "t1", "human", 1, 2, "completed", client="cli", orchestrator="herdr")
CALL = ModelCall("claude", "s1", "t1", "m1", "made-up", 1, 2, True, False, None, Tokens(input=5), cost_nano_usd=7,
                 client="cli", orchestrator="herdr")
FILTER = "${orchestrator:pipe}"


class Dashboards(unittest.TestCase):
    def setUp(self):
        self.built = build_dashboards.build()

    def queries(self):
        for text in self.built.values():
            for panel in json.loads(text)["panels"]:
                for target in panel["targets"]:
                    yield target.get("expr") or target["query"]

    def test_files_are_up_to_date(self):
        found = {path.name: path.read_text(encoding="utf-8") for path in (GRAFANA / "dashboards").glob("*.json")}
        self.assertEqual(found, self.built, "run python3 grafana/build.py")

    def test_only_known_metrics(self):
        used = {name for query in self.queries() for name in re.findall(r"\bstintd_\w+", query)}
        self.assertEqual(used, {"stintd_tokens_total", "stintd_cost_usd_total", "stintd_turns_total"})

    def test_only_span_attributes_that_are_sent(self):
        used = {name for query in self.queries() for name in re.findall(r"\bspan\.([\w.]+)", query)}
        self.assertTrue(used)
        for name in used:
            self.assertIn(f'"{name}"', SENT)

    def test_only_labels_that_are_sent(self):
        sent = {}
        for name, labels, _ in counts(TURN) + counts(CALL):
            sent.setdefault(name.replace(".", "_") + "_total", {"host"}).update(labels)
        used = [(name, label) for query in self.queries() for name, labels in re.findall(r"\b(stintd_\w+){(.*?)}[\[ )]", query)
                for label in re.findall(r"(\w+)(?:=~|!=|=)", labels)]
        self.assertEqual({name for name, _ in used}, set(sent))
        for name, label in used:
            self.assertIn(label, sent[name])

    def test_every_variable_that_is_used_exists(self):
        for name, text in self.built.items():
            made = json.loads(text)
            known = {variable["name"] for variable in made["templating"]["list"]}
            used = set(re.findall(r"\$\{?([a-z]\w*)", " ".join(
                target.get("expr") or target["query"] for panel in made["panels"] for target in panel["targets"])))
            self.assertLessEqual(used, known, name)

    def test_orchestrators_to_choose(self):
        self.assertEqual(set(build_dashboards.ORCHESTRATORS), {*ORCHESTRATORS, "unknown"})
        found = {}
        for name, text in self.built.items():
            for variable in json.loads(text)["templating"]["list"]:
                if variable["name"] == "orchestrator":
                    found[name] = variable
        self.assertEqual(set(found), {"stintd-overview.json", "stintd-models.json"})
        for variable in found.values():
            self.assertTrue(variable["multi"] and variable["includeAll"])
            self.assertEqual(variable["current"]["value"], ["$__all"])
            # As Grafana reads the list.
            options = dict(choice.split(" : ") if " : " in choice else (choice, choice)
                           for choice in variable["query"].split(", "))
            matches = lambda *values: [label for label in ("", *ORCHESTRATORS) if re.fullmatch("|".join(values), label)]
            self.assertEqual(matches(variable["allValue"]), ["", *ORCHESTRATORS], "All keeps what has no orchestrator")
            self.assertEqual(matches(options.pop("unknown")), [""])
            self.assertEqual(options, {name: name for name in ORCHESTRATORS})
            for name in ORCHESTRATORS:
                self.assertEqual(matches(options[name]), [name])
                self.assertEqual(matches(options[name], "^$"), ["", name])

    def test_the_orchestrator_filter(self):
        for name in ("stintd-overview.json", "stintd-models.json"):
            for panel in json.loads(self.built[name])["panels"]:
                for target in panel["targets"]:
                    if query := target.get("expr"):
                        # Any other format would escape the ^$ of "unknown".
                        self.assertEqual(query.count(f'orchestrator=~"{FILTER}"'), len(re.findall(r"\bstintd_\w+{", query)))
                    else:
                        self.assertIn(f'(span.stintd.orchestrator =~ "{FILTER}"'
                                      f' || ("" =~ "{FILTER}" && span.stintd.orchestrator = nil))', target["query"])

    def test_no_orchestrator_is_shown_as_unknown(self):
        found = [query for query in self.queries() if "by (orchestrator)" in query]
        self.assertEqual({name for query in found for name in re.findall(r"\bstintd_\w+", query)},
                         {"stintd_tokens_total", "stintd_cost_usd_total", "stintd_turns_total"})
        for query in found:
            self.assertTrue(query.startswith("label_replace("))
            self.assertTrue(query.endswith(', "orchestrator", "unknown", "orchestrator", "")'))
        tables = [panel for text in self.built.values() for panel in json.loads(text)["panels"]
                  if panel["type"] == "table" and "invoke_agent" in panel["targets"][0].get("query", "")
                  or panel["title"] == "Turns" and panel["type"] == "table"]
        self.assertEqual([panel["title"] for panel in tables], ["Latest turns", "Turns"])
        for panel in tables:
            self.assertIn("span.stintd.orchestrator", panel["targets"][0]["query"].partition("select(")[2])
            override = next(o for o in panel["fieldConfig"]["overrides"] if o["matcher"]["options"] == "Orchestrator")
            value, null = override["properties"][0]["value"]
            self.assertEqual(value["options"]["nil"]["text"], "unknown")
            self.assertEqual(null["options"], {"match": "null", "result": {"text": "unknown"}})

    def test_tools_are_not_filtered_by_what_their_spans_do_not_say(self):
        call = ToolCall("claude", "s1", "t1", "c1", "m1", "Bash", 1, 2, False)
        sent = lambda event: {attribute["key"] for attribute in span(event)["attributes"]}
        self.assertIn("stintd.orchestrator", sent(TURN) & sent(CALL))
        self.assertNotIn("stintd.orchestrator", sent(call))
        self.assertNotIn("orchestrator", self.built["stintd-tools.json"])

    def test_spans_without_the_attribute_are_left_out_of_sums(self):
        sums = [(query, name) for query in self.queries() for name in re.findall(r"sum_over_time\((span\.[\w.]+)\)", query)]
        self.assertTrue(sums)
        for query, name in sums:
            self.assertIn(f"{name} != nil", query)

    def test_no_fixed_data_sources(self):
        for text in self.built.values():
            for panel in json.loads(text)["panels"]:
                for part in (panel, *panel["targets"]):
                    self.assertIn(part["datasource"]["uid"], ("${metrics}", "${traces}"))

    def test_panels_do_not_overlap(self):
        for name, text in self.built.items():
            taken = set()
            for panel in json.loads(text)["panels"]:
                at = panel["gridPos"]
                cells = {(x, y) for x in range(at["x"], at["x"] + at["w"]) for y in range(at["y"], at["y"] + at["h"])}
                self.assertFalse(cells & taken, f"{name}: {panel['title']}")
                self.assertLessEqual(at["x"] + at["w"], 24)
                taken |= cells


if __name__ == "__main__":
    unittest.main()
