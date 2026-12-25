import importlib.util
import json
import re
import unittest
from pathlib import Path

GRAFANA = Path(__file__).parents[1] / "grafana"
spec = importlib.util.spec_from_file_location("build_dashboards", GRAFANA / "build.py")
build_dashboards = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_dashboards)
SENT = (Path(__file__).parents[1] / "src/stintd/otlp.py").read_text(encoding="utf-8")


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
