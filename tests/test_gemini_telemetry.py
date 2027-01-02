"""Gemini CLI's own settings, and how `stintd init` turns its telemetry on and off. Everything here is made up."""

import contextlib
import io
import json
import os
import re
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
from stintd import cli, gemini_telemetry, init, settings, systemd
from stintd.gemini_telemetry import BACKUP, COST, FILE, GeminiSettings
from stintd.settings import Settings
from test_init import InitCase

UNDO = "stintd init --non-interactive --mode local --gemini-telemetry off"


class Changing(unittest.TestCase):
    """The file itself."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path, self.backup = self.folder / FILE, self.folder / BACKUP

    def open(self, port=4319):
        return GeminiSettings(self.folder, port)

    def write(self, text, mode=0o644):
        self.path.write_text(text, encoding="utf-8")
        self.path.chmod(mode)

    def on(self, port=4319, token=None):
        found = self.open(port)
        found.turn_on(port, token)
        found.save()
        return json.loads(self.path.read_text("utf-8"))

    def off(self, port=4319):
        found = self.open(port)
        found.turn_off(port)
        found.save()

    def mode(self, path):
        return stat.S_IMODE(path.stat().st_mode)

    def test_on_and_off_again(self):
        text = '{"ui": {"theme": "Größe ✓"},\n\n   "telemetry": {"traces": true}, "x": [1, 2.50]}'
        self.write(text)
        data = self.on()
        self.assertEqual(list(data), ["ui", "telemetry", "x"])
        self.assertEqual(data, {"ui": {"theme": "Größe ✓"}, "x": [1, 2.5], "telemetry": {
            "traces": True, "enabled": True, "target": "local", "otlpEndpoint": "http://127.0.0.1:4319", "otlpProtocol": "http",
            "logPrompts": False}})
        self.assertTrue(self.path.read_text("utf-8").startswith('{\n  "ui": {\n    "theme": "Größe ✓"\n'))
        self.assertEqual((self.backup.read_text("utf-8"), self.mode(self.path), self.mode(self.backup)), (text, 0o644, 0o644))
        found = self.open()
        self.assertTrue(found.is_on and found.sends_to(4319))
        self.assertFalse(found.sends_to(4320))
        found.turn_on(4319)
        self.assertFalse(found.changed)
        self.off()
        self.assertEqual((self.path.read_text("utf-8"), self.mode(self.path), list(self.folder.iterdir())), (text, 0o644, [self.path]))

    def test_without_a_file(self):
        self.assertFalse(self.open().is_on)
        self.assertEqual(list(self.on()), ["telemetry"])
        self.assertEqual(self.mode(self.path), 0o600)
        self.off()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_what_changed_in_the_meantime_stays(self):
        self.write('{"a": 1, "telemetry": {"logPrompts": true, "outfile": "/made/up", "otlpHeaders": {"x": "y"}}}')
        self.on()
        data = json.loads(self.path.read_text("utf-8"))
        data["b"] = 2
        data["telemetry"] |= {"traces": True, "target": "gcp", "useCliAuth": True}
        self.write(json.dumps(data))
        found = self.open()
        self.assertFalse(found.is_on)
        found.turn_off(4319)
        found.save()
        self.assertEqual(json.loads(self.path.read_text("utf-8")), {"a": 1, "b": 2, "telemetry": {
            "traces": True, "target": "gcp", "useCliAuth": True, "logPrompts": True, "outfile": "/made/up", "otlpHeaders": {"x": "y"}}})
        self.assertFalse(self.backup.exists())

    def test_telemetry_that_goes_somewhere_else(self):
        for block, where in (
            ({"enabled": True}, "http://localhost:4317"), ({"enabled": True, "otlpEndpoint": "https://u:key@a.example:1/x?key=1"}, "https://a.example:1"),
            ({"enabled": True, "target": "gcp", "useCliAuth": True}, "Google Cloud"), ({"enabled": True, "outfile": "/made/up"}, "the file /made/up"),
            ({"enabled": True, "otlpEndpoint": "http://127.0.0.1:4318"}, "http://127.0.0.1:4318"), ({"enabled": True, "otlpEndpoint": "http://["}, "another address"),
            ({"enabled": False, "otlpEndpoint": "http://a.example"}, None), ({}, None), ({"enabled": True, "otlpEndpoint": "http://127.0.0.1:4319"}, None),
        ):
            with self.subTest(block=block):
                text = json.dumps({"telemetry": block})
                self.write(text)
                self.assertEqual(self.open().elsewhere(), where)
                if where:
                    after = self.on()["telemetry"]
                    self.assertFalse({"outfile", "useCliAuth"} & after.keys())
                    self.assertIsNone(self.open().elsewhere())
                    self.off()
                    self.assertEqual(self.path.read_text("utf-8"), text)

    def test_telemetry_that_was_set_up_by_hand(self):
        text = '{"telemetry": {"enabled": true, "otlpEndpoint": "http://localhost:4319/", "otlpProtocol": "http", "logPrompts": true}}'
        self.write(text)
        self.assertTrue(self.open().is_on)
        # Its choice about prompts stays.
        self.assertIs(self.on()["telemetry"]["logPrompts"], True)
        self.off()
        after = json.loads(self.path.read_text("utf-8"))
        self.assertNotIn("enabled", after.get("telemetry", {}))
        self.assertNotIn("otlpEndpoint", after.get("telemetry", {}))
        self.write(text)
        self.off()
        self.assertFalse(self.open().is_on)

    def test_another_port_keeps_the_first_backup(self):
        self.write('{"a": 1}')
        self.on()
        self.assertEqual(self.on(5000)["telemetry"]["otlpEndpoint"], "http://127.0.0.1:5000")
        self.assertEqual(self.backup.read_text("utf-8"), '{"a": 1}')
        # Whatever port it has now.
        self.assertTrue(self.open(6000).is_on)
        self.off(6000)
        self.assertEqual(self.path.read_text("utf-8"), '{"a": 1}')

    def test_an_old_backup_is_replaced_when_the_telemetry_is_off(self):
        self.write('{"a": 1}')
        self.on()
        self.write('{"b": 2}')
        self.on()
        self.assertEqual(self.backup.read_text("utf-8"), '{"b": 2}')

    def test_a_token(self):
        self.write("{}")
        self.assertEqual(self.on(token="made-up-token")["telemetry"]["otlpHeaders"], {"Authorization": "Bearer made-up-token"})
        self.assertEqual((self.mode(self.path), self.open().token()), (0o600, "made-up-token"))
        self.assertNotIn("otlpHeaders", self.on()["telemetry"])
        self.assertIsNone(self.open().token())
        self.on(token="made-up-token")
        self.off()
        self.assertEqual((self.path.read_text("utf-8"), self.mode(self.path)), ("{}", 0o644))
        self.write("{}", 0o755)
        self.on(token="made-up-token")
        self.assertEqual(self.mode(self.path), 0o700)

    def test_headers_that_are_not_a_token(self):
        for headers in ({"Authorization": "Basic made-up"}, {"x-other": "Bearer made-up"}, {"Authorization": 5}, "Bearer made-up", None):
            with self.subTest(headers=headers):
                self.write(json.dumps({"telemetry": {
                    "enabled": True, "otlpEndpoint": "http://127.0.0.1:4319", "otlpHeaders": headers}}))
                self.assertTrue(self.open().is_on)
                self.assertIsNone(self.open().token())

    def test_an_empty_block_stays_only_if_it_was_there(self):
        for text, after in (('{"telemetry": {}}', {"telemetry": {}, "b": 2}), ("{}", {"b": 2})):
            with self.subTest(text):
                self.write(text)
                self.write(json.dumps({**self.on(), "b": 2}))
                self.off()
                self.assertEqual(json.loads(self.path.read_text("utf-8")), after)

    def test_a_link_stays_a_link(self):
        real = self.folder / "elsewhere" / "gemini.json"
        real.parent.mkdir()
        real.write_text("{}")
        self.path.symlink_to(real)
        self.on()
        self.assertTrue(self.path.is_symlink())
        self.assertIn("telemetry", json.loads(real.read_text()))
        self.off()
        self.assertEqual((self.path.is_symlink(), real.read_text(), self.backup.exists()), (True, "{}", False))

    def test_files_that_it_cannot_write_back_are_refused(self):
        for text in ('{"a": 1, // why\n"b": 2}', '{"a": 1, "a": 2}', "[]", '{"telemetry": true}', "{", '{"a": NaN}'):
            with self.subTest(text):
                self.write(text)
                with self.assertRaisesRegex(ValueError, "stintd does not change it"):
                    self.open()
        self.path.write_bytes(b'{"a": "\xff"}')
        with self.assertRaisesRegex(ValueError, "stintd does not change it"):
            self.open()

    def test_a_damaged_backup_still_lets_it_be_turned_off(self):
        self.write('{"a": 1}')
        self.on()
        self.backup.write_text("{")
        self.off()
        self.assertEqual((json.loads(self.path.read_text()), self.backup.exists()), ({"a": 1}, False))

    def test_a_file_that_changed_during_the_setup(self):
        self.write("{}")
        found = self.open()
        found.turn_on(4319)
        self.write('{"new": 1}')
        with self.assertRaisesRegex(ValueError, "run it again"):
            found.save()
        self.assertEqual((self.path.read_text(), self.backup.exists()), ('{"new": 1}', False))

    def test_revert(self):
        for text in (None, '{"a": 1}'):
            with self.subTest(text=text):
                if text:
                    self.write(text)
                found = self.open()
                found.turn_on(4319, "made-up-token")
                found.save()
                found.revert()
                self.assertEqual([p.name for p in self.folder.iterdir()], [FILE] if text else [])
        self.on()
        before = self.path.read_bytes()
        found = self.open()
        found.turn_off(4319)
        found.save()
        found.revert()
        self.assertEqual((self.path.read_bytes(), self.backup.read_text()), (before, text))

    def test_variables(self):
        self.assertEqual(gemini_telemetry.variables({
            "GEMINI_TELEMETRY_ENABLED": "1", "OTEL_EXPORTER_OTLP_ENDPOINT": "x", "GEMINI_API_KEY": "x", "OTEL_SERVICE_NAME": "x"}),
            ["GEMINI_TELEMETRY_ENABLED", "OTEL_EXPORTER_OTLP_ENDPOINT"])


class Asking(InitCase):
    """`stintd init`. The answers are: sources, mode, content, project, then Gemini CLI."""
    BEFORE = '{"ui": {"theme": "made up"}}'
    WARNING = f"Gemini CLI sends its telemetry to stintd. {COST}\nTo undo that, run: {UNDO}"

    def setUp(self):
        super().setUp()
        self.gemini = self.home / ".gemini"
        self.gemini.mkdir()
        self.path, self.backup = self.gemini / FILE, self.gemini / BACKUP
        self.path.write_text(self.BEFORE)

    def block(self):
        return json.loads(self.path.read_text("utf-8")).get("telemetry")

    def turn_on(self, *flags):
        self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "on", *flags), 0, self.err)

    def assertUntouched(self, text=BEFORE):
        self.assertEqual((self.path.read_text(), sorted(p.name for p in self.gemini.iterdir())), (text, [FILE]))

    def test_enter_turns_it_on_with_a_token(self):
        self.assertEqual(self.answer("", "", "", "", "", "", "y", "n"), 0, self.err)
        self.assertRegex(self.out, r"Turn on the telemetry of Gemini CLI to stintd\? \[Y/n\]")
        # It says what it will do before it asks.
        question = self.out.index("Turn on the telemetry of Gemini")
        for text in (
            # Why.
            "session files leave out its helper calls: web search and fetch, routing, compression, and summaries",
            "the tokens and costs of those calls are missing", "stintd adds only those calls, so nothing is counted twice",
            # What changes.
            f"{self.path} is edited", "enabled true, target local, otlpEndpoint http://127.0.0.1:4319, otlpProtocol http",
            "logPrompts false, so prompts are not logged", "otlpHeaders, only if the receiver has a token",
            f"{self.backup} keeps the file as it was",
            "stintd's receiver at http://127.0.0.1:4319, for programs on this computer only, is turned on",
            # What it costs, and the way back.
            COST, f"Undo: {UNDO}\n",
        ):
            self.assertLess(self.out.index(text), question, text)
        self.assertNotIn("removed:", self.out)
        self.assertNotIn("Turn on the receiver?", self.out)
        self.assertRegex(self.out, r"gemini-cli +telemetry to stintd on")
        config, block = Settings().load(), self.block()
        token = block.pop("otlpHeaders")["Authorization"].removeprefix("Bearer ")
        self.assertEqual((config.otlp_receiver, config.otlp_receiver_token), (True, settings.receiver_hash(token)))
        self.assertEqual(block, {"enabled": True, "target": "local", "otlpEndpoint": "http://127.0.0.1:4319", "otlpProtocol": "http",
                                 "logPrompts": False})
        self.assertEqual((stat.S_IMODE(self.path.stat().st_mode), self.backup.read_text()), (0o600, self.BEFORE))
        # The service was not installed.
        self.assertEqual(self.out.count(COST), 2)
        # Enter keeps everything, and the token is known from the file.
        before = self.path.read_bytes()
        with self.unchanged():
            self.assertEqual(self.answer("", "", "", "", "", "n"), 0, self.err)
        self.assertRegex(self.out, r"Keep the telemetry of Gemini CLI to stintd on\? \[Y/n\]")
        self.assertIn("Nothing to change", self.out)
        self.assertEqual(self.path.read_bytes(), before)

    def test_no(self):
        # Then the receiver has its own question, as before.
        self.assertEqual(self.answer("", "", "", "", "n", "", "n"), 0, self.err)
        self.assertLess(self.out.index("\nReceiver\n"), self.out.index("Turn on the receiver?"))
        self.assertNotIn("still sends", self.out)
        self.assertUntouched()
        self.assertEqual(self.files(), {})

    def test_a_folder_that_only_antigravity_uses_is_not_gemini_cli(self):
        self.path.unlink()
        for name in ("antigravity-cli", "antigravity"):
            (self.gemini / name).mkdir()
        names = lambda: sorted(path.name for path in self.gemini.iterdir())
        # No question about Gemini CLI, so Enter answers the one about the receiver, which is no.
        self.assertEqual(self.answer("", "", "", "", "", "n"), 0, self.err)
        self.assertIn("Turn on the receiver?", self.out)
        self.assertNotIn("Gemini CLI", self.out)
        self.assertEqual((names(), Settings().load().otlp_receiver), (["antigravity", "antigravity-cli"], False))
        # The user can still say that it is there.
        self.turn_on()
        self.assertTrue(self.block()["enabled"])
        self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "off"), 0, self.err)
        self.assertEqual(names(), ["antigravity", "antigravity-cli"])

    def test_what_shows_that_gemini_cli_uses_a_folder(self):
        self.path.unlink()
        for name, make in ((FILE, Path.touch), (BACKUP, Path.touch), ("tmp", Path.mkdir)):
            with self.subTest(name):
                make(self.gemini / name)
                self.assertEqual(self.answer("", "", "", "", "n", "", "n"), 0, self.err)
                self.assertIn("Turn on the telemetry of Gemini CLI to stintd?", self.out)
                self.assertEqual([path.name for path in self.gemini.iterdir()], [name])
                (self.gemini / name).rmdir() if name == "tmp" else (self.gemini / name).unlink()

    def test_a_receiver_that_a_flag_leaves_as_it_is_needs_no_words(self):
        for now in ("off", "on"):
            with self.subTest(now):
                Settings().set_receiver(now == "on")
                self.assertEqual(self.answer("", "", "", "", *["n"] * (now == "on"), "n", flags=("--otlp-receiver", now)), 0, self.err)
                self.assertNotIn("\nReceiver\n", self.out)

    def test_a_later_no_undoes_it(self):
        self.turn_on()
        self.assertEqual(self.answer("", "", "", "", "n", "n", "y", "n"), 0, self.err)
        self.assertRegex(self.out, r"gemini-cli +telemetry to stintd off")
        self.assertUntouched()
        self.assertFalse(Settings().load().otlp_receiver)

    def test_nothing_is_written_without_the_last_yes(self):
        with self.unchanged():
            self.assertEqual(self.answer("", "", "", "", "y", "y", "n"), 1)
        self.assertUntouched()
        self.assertEqual(self.token_shown(), [])

    def token_shown(self):
        return re.findall(r"stintd_otlp_[\w-]{43}", self.out + self.err)

    def test_without_questions_only_the_flag_changes_it(self):
        self.assertEqual(self.quiet("--mode", "local", "--otlp-receiver", "on"), 0, self.err)
        self.assertUntouched()
        self.turn_on()
        self.assertEqual((Settings().load().otlp_receiver, self.block()["logPrompts"], self.token_shown()), (True, False, []))
        self.assertIn(self.WARNING, self.out)
        self.assertEqual(self.quiet("--mode", "local"), 0, self.err)
        self.assertTrue(self.block()["enabled"])
        self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "off"), 0, self.err)
        self.assertUntouched()
        # The receiver has a flag of its own.
        self.assertTrue(Settings().load().otlp_receiver)
        self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "off"), 0, self.err)
        self.assertIn("Nothing to change", self.out)

    def test_it_is_never_left_without_its_receiver_silently(self):
        self.turn_on()
        for flags in (("--otlp-receiver", "off"), ("--otlp-receiver", "on", "--otlp-receiver-port", "5000")):
            with self.subTest(flags=flags):
                self.assertEqual(self.quiet("--mode", "local", *flags), 0, self.err)
                self.assertIn("still sends its telemetry to a port where stintd does not listen", self.out)
        self.turn_on()
        self.assertEqual(self.block()["otlpEndpoint"], "http://127.0.0.1:5000")
        self.assertNotIn("still sends", self.out)
        # With questions, it asks.
        self.assertEqual(self.answer("", "", "", "", "", "y", "n", flags=("--otlp-receiver", "off")), 0, self.err)
        self.assertIn("Turn that off too? [Y/n]", self.out)
        self.assertUntouched()

    def test_the_flags_do_not_contradict_each_other(self):
        self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "on", "--otlp-receiver", "off"), 1)
        self.assertIn("needs the receiver", self.err)
        self.assertUntouched()

    def test_a_token_that_only_its_hash_is_saved_of(self):
        Settings().set_receiver(True)
        Settings().set_receiver_token("made-up-token-of-mine")
        with self.unchanged():
            self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "on"), 1)
        self.assertIn("without --non-interactive", self.err)
        self.assertUntouched()
        self.assertEqual(self.answer("", "", "", "", "y", "saved", "y", "n", secrets=("made-up-other-token", "made-up-token-of-mine")), 0, self.err)
        self.assertIn("that is not the saved token", self.out)
        self.assertEqual(self.block()["otlpHeaders"], {"Authorization": "Bearer made-up-token-of-mine"})
        # Now the file has it, so nothing has to be typed.
        self.turn_on()
        self.assertIn("otlpHeaders", self.block())

    def test_a_new_token_or_none(self):
        Settings().set_receiver_token("made-up-token-of-mine")
        with self.unchanged():
            self.assertEqual(self.answer("", "", "", "", "y", "skip", "n"), 0, self.err)
        self.assertIn("stays as it is", self.out)
        self.assertUntouched()
        self.assertEqual(self.answer("", "", "", "", "y", "new", "y", "n"), 0, self.err)
        token, = self.token_shown()
        self.assertEqual(self.block()["otlpHeaders"], {"Authorization": f"Bearer {token}"})
        self.assertEqual(Settings().load().otlp_receiver_token, settings.receiver_hash(token))

    def test_telemetry_that_goes_elsewhere_needs_a_clear_yes(self):
        text = '{"telemetry": {"enabled": true, "otlpEndpoint": "http://collector.example.invalid:4317"}}'
        self.path.write_text(text)
        self.assertEqual(self.answer("", "", "", "", "", "", "n"), 0, self.err)
        self.assertIn("now sends its telemetry to http://collector.example.invalid:4317. That would stop.", self.out)
        self.assertRegex(self.out, r"Turn on the telemetry of Gemini CLI to stintd\? \[y/N\]")
        self.assertUntouched(text)

    def test_the_words_are_true_for_what_is_there_now(self):
        self.path.write_text('{"telemetry": {"enabled": true, "otlpEndpoint": "http://127.0.0.1:4319", "logPrompts": true, "useCollector": true}}')
        Settings().set_receiver(True)
        self.assertEqual(self.answer("", "", "", "", "", "n", "n"), 1)
        self.assertIn("logPrompts stays on, as you set it, so Gemini CLI sends prompts to stintd", self.out)
        self.assertIn("removed: useCollector", self.out)
        self.assertIn("for programs on this computer only, stays on", self.out)
        self.assertNotIn("prompts are not logged", self.out)
        self.assertNotIn(BACKUP, self.out)

    def run_undo(self, text):
        """Run the command exactly as it was shown."""
        command, = re.findall(r"^(?:stintd: )?(?:Undo|To undo that, run): (stintd init .*)$", text, re.MULTILINE)
        self.assertEqual(self.run_init(*command.split()[2:]), 0, self.err)
        self.assertRegex(self.out, r"gemini-cli +telemetry to stintd off")

    def test_the_undo_command_works_as_it_is_shown(self):
        # With a backend, --mode local would be refused.
        for urls in ({}, {"metrics_url": "https://metrics.example.invalid/v1/metrics"}):
            with self.subTest(urls):
                self.write(**urls)
                before = Settings().load().backends
                self.assertEqual(self.answer("", "", *[""] * bool(urls), "", "", "", "n", "y", "n"), 0, self.err)
                self.assertTrue(self.block()["enabled"])
                self.run_undo(self.out.partition("Turn on the telemetry")[0])
                self.assertUntouched()
                self.assertEqual(Settings().load().backends, before)

    def command(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(list(arguments)), 0, err.getvalue())
        return err.getvalue()

    def remove_service(self):
        systemd.unit_path().parent.mkdir(parents=True, exist_ok=True)
        systemd.unit_path().write_text("")
        with mock.patch.object(systemd, "_systemctl"):
            return self.command("service", "remove")

    def stops(self):
        """Every way to stop receiving. Each gives what it says about Gemini CLI."""
        return (lambda: self.command("config", "set", "otlp-receiver", "off"), lambda: self.command("config", "unset", "otlp-receiver"),
                self.remove_service)

    def test_a_warning_when_stintd_stops_receiving(self):
        for stop in self.stops():
            self.turn_on()
            said = stop()
            self.assertEqual(said, f"stintd: Gemini CLI still sends its telemetry to stintd, as set in {self.path}.\n"
                                   f"stintd: {COST}\nstintd: To undo that, run: {UNDO}\n")
            self.run_undo(said)
            self.assertUntouched()
            self.assertEqual(stop(), "")

    def test_no_warning_when_the_telemetry_does_not_go_to_stintd(self):
        for text in (self.BEFORE, '{"telemetry": {"enabled": true, "otlpEndpoint": "http://127.0.0.1:4318"}}',
                     '{"telemetry": {"enabled": false, "otlpEndpoint": "http://127.0.0.1:4319"}}',
                     '{"telemetry": {"enabled": true, "outfile": "x", "otlpEndpoint": "http://127.0.0.1:4319"}}', "{} // mine"):
            self.path.write_text(text)
            for stop in self.stops():
                self.assertEqual(stop(), "", text)
            self.assertUntouched(text)
        # It was stintd's once, and the user has sent it to another program since.
        self.path.write_text("{}")
        self.turn_on()
        self.path.write_text(self.path.read_text().replace(":4319", ":4318"))
        for stop in self.stops():
            self.assertEqual(stop(), "")
        self.path.unlink()
        for stop in self.stops():
            self.assertEqual(stop(), "")

    def test_no_warning_while_stintd_goes_on_receiving(self):
        self.turn_on()
        self.assertEqual(self.command("config", "set", "otlp-receiver", "on"), "")
        # There was no service to remove.
        self.assertEqual(self.command("service", "remove"), "")

    def test_broken_settings_do_not_keep_the_service(self):
        self.turn_on()
        (self.directory / "config.json").write_text("not JSON")
        self.assertEqual(self.remove_service(), "")
        self.assertFalse(systemd.unit_path().exists())

    def test_setup_that_turns_the_receiver_off_warns_while_the_service_runs(self):
        self.turn_on()
        with mock.patch.object(init.doctor, "is_running", return_value=True):
            self.assertEqual(self.quiet("--mode", "local", "--otlp-receiver", "off"), 0, self.err)
        self.assertIn(self.WARNING, self.out)

    def test_settings_that_stintd_cannot_change(self):
        text = '{"a": 1} // mine'
        self.path.write_text(text)
        self.assertEqual(self.answer("", "", "", "", "", "n"), 0, self.err)
        self.assertIn("has comments or is not valid JSON", self.out)
        self.assertNotIn("Turn on the telemetry", self.out)
        self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "on"), 1)
        self.assertIn("nothing was changed", self.err)
        self.assertEqual(self.quiet("--mode", "local"), 0, self.err)
        self.assertUntouched(text)

    def test_without_gemini_cli(self):
        self.path.unlink()
        self.gemini.rmdir()
        self.assertEqual(self.answer("", "", "", "", "", "n"), 0, self.err)
        self.assertNotIn("Gemini CLI", self.out)
        self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "on"), 1)
        self.assertIn("its folder was not found", self.err)
        self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "off"), 0, self.err)

    def test_a_source_that_is_off(self):
        Settings().set_source_enabled("gemini-cli", False)
        self.assertEqual(self.answer("", "", "", "", "", "n"), 0, self.err)
        self.assertNotIn("Turn on the telemetry", self.out)
        self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "on"), 1)
        self.assertIn("disabled", self.err)
        self.assertUntouched()

    def test_another_folder(self):
        other = self.home / "moved"
        (other / ".gemini").mkdir(parents=True)
        with mock.patch.dict(os.environ, GEMINI_CLI_HOME=str(other)):
            self.turn_on()
        self.assertUntouched()
        self.assertIn("telemetry", json.loads((other / ".gemini" / FILE).read_text()))

    def test_a_receiver_that_cannot_be_used(self):
        self.write(traces_url="http://127.0.0.1:4319/v1/traces")
        with self.unchanged():
            # One more question is about the backend.
            self.assertEqual(self.answer("", "", "", "", "", "y", "n"), 0, self.err)
            self.assertIn("The receiver stays off", self.out)
            self.assertEqual(self.quiet("--mode", "otlp", "--gemini-telemetry", "on"), 1)
        self.assertUntouched()

    def test_all_files_or_none(self):
        for broken, what in ((mock.patch.object(init, "_save", side_effect=OSError(28, "No space left on device")), "stintd"),
                             (mock.patch.object(gemini_telemetry, "_replace", side_effect=self.only_once()), "gemini")):
            with self.subTest(what), broken, self.unchanged():
                self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "on"), 1)
                self.assertIn("No space left", self.err)
                self.assertIn("nothing was changed", self.err)
            self.assertUntouched()

    def test_a_change_by_something_else_during_the_setup_is_kept(self):
        real = init.Wizard.summary

        def summary(wizard):
            real(wizard)
            self.path.write_text('{"new": 1}')

        with mock.patch.object(init.Wizard, "summary", summary), self.unchanged():
            self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "on"), 1)
        self.assertIn("run it again", self.err)
        self.assertUntouched('{"new": 1}')

    def test_a_failure_without_a_file_leaves_none(self):
        self.path.unlink()
        with mock.patch.object(gemini_telemetry, "_replace", side_effect=self.only_once()), self.unchanged():
            self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "on"), 1)
        self.assertIn("nothing was changed", self.err)
        self.assertEqual(list(self.gemini.iterdir()), [])

    @staticmethod
    def only_once():
        """The backup is written, and the file is not."""
        real, calls = gemini_telemetry._replace, []

        def replace(path, data, mode):
            calls.append(path)
            if len(calls) == 2:
                raise OSError(28, "No space left on device")
            real(path, data, mode)

        return replace

    def test_variables_that_win_over_the_settings(self):
        with mock.patch.dict(os.environ, GEMINI_TELEMETRY_ENABLED="false"):
            self.turn_on()
        self.assertIn("prefers them to its settings: GEMINI_TELEMETRY_ENABLED", self.out)

    def test_with_the_service_there_is_no_warning(self):
        self.turn_on("--install-service")
        self.install.assert_called_once()
        self.assertNotIn(self.WARNING, self.out)
        # It could not be started.
        self.install.side_effect = RuntimeError("made-up failure")
        self.turn_on("--install-service")
        self.assertIn("The service was not started: made-up failure", self.out)
        self.assertIn(self.WARNING, self.out)
        # It was installed before, and does not run.
        systemd.unit_path().parent.mkdir(parents=True, exist_ok=True)
        systemd.unit_path().write_text("")
        self.turn_on()
        self.assertIn("already installed, but it is not running", self.out)
        self.assertIn(self.WARNING, self.out)
        with mock.patch.object(init.doctor, "is_running", return_value=True):
            self.turn_on()
        self.assertNotIn(self.WARNING, self.out)


if __name__ == "__main__":
    unittest.main()
