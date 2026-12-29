"""The canary must test what docs/backends.md tells people to do. It is not run here."""

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "canary"))
import recipes  # noqa: E402

TITLES = {"collector": "OpenTelemetry Collector", "jaeger": "Jaeger", "victoria": "VictoriaMetrics and VictoriaTraces"}


class Recipes(unittest.TestCase):
    def test_the_docs_show_the_settings_that_the_canary_uses(self):
        text = (ROOT / "docs" / "backends.md").read_text(encoding="utf-8")
        sections = dict(re.findall(r"^## (.+?)\n(.*?)(?=^## |\Z)", text, re.M | re.S))
        self.assertEqual(set(TITLES), set(recipes.RECIPES))
        for recipe, title in TITLES.items():
            with self.subTest(recipe=recipe):
                shown = dict(re.findall(r"^stintd config set (\S+) (\S+)$", sections[title], re.M))
                used = recipes.settings(recipe, lambda service, path: f"http://localhost:{recipes.SERVICES[service][4][0]}{path}")
                self.assertEqual(shown, used)
                self.assertIn("*Tested in canary", sections[title])


if __name__ == "__main__":
    unittest.main()
