"""No test may read the real agents, settings, or history of whoever runs it."""

import ast
import unittest
from pathlib import Path

import isolated
from stintd import claude_state, feed, hook, orchestrator, settings, sources, sync, systemd
from stintd import herdr, t3code

# Runs alone in CI, without this folder on the path. It only converts made-up events.
ALONE = {"test_otlp_official.py"}


class Isolated(unittest.TestCase):
    def test_every_folder_is_temporary(self):
        found = [claude_state.config_dir(), feed.socket_path(), herdr.state_dir(), hook.live_dir(), settings.settings_dir(),
                 sync.state_dir(), systemd.unit_path(), t3code.state_dir(), Path.home(),
                 *(source.directory for source in sources.default_sources())]
        for path in found:
            self.assertTrue(path.is_relative_to(isolated.ROOT), path)
        self.assertEqual(orchestrator.folders(), [])

    def test_every_module_is_isolated(self):
        for path in Path(__file__).parent.glob("test_*.py"):
            names = set()
            # Parsed, because some tests hold code in a string.
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names |= {alias.name.partition(".")[0] for alias in node.names}
                elif isinstance(node, ast.ImportFrom):
                    names.add(node.module.partition(".")[0])
            if path.name not in ALONE and "stintd" in names:
                self.assertIn("isolated", names, path.name)


if __name__ == "__main__":
    unittest.main()
