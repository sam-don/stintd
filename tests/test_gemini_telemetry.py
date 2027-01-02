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
from stintd import cli, gemini_telemetry, init
from stintd.gemini_outfile import NAME
from stintd.gemini_telemetry import BACKUP, FILE, GeminiSettings
from stintd.settings import Settings
from test_gemini_outfile import needs_a_lease
from test_init import InitCase

UNDO = "stintd init --non-interactive --mode local --gemini-telemetry off"


class Changing(unittest.TestCase):
    """The file itself."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path, self.backup, self.telemetry = (self.folder / name for name in (FILE, BACKUP, NAME))

    def open(self):
        return GeminiSettings(self.folder)

    def write(self, text, mode=0o644):
        self.path.write_text(text, encoding="utf-8")
        self.path.chmod(mode)

    def on(self):
        found = self.open()
        found.turn_on()
        found.save()
        return json.loads(self.path.read_text("utf-8"))

    def off(self):
        found = self.open()
        found.turn_off()
        found.save()

    def mode(self, path):
        return stat.S_IMODE(path.stat().st_mode)

    @needs_a_lease
    def test_on_and_off_again(self):
        text = '{"ui": {"theme": "Größe ✓"},\n\n   "telemetry": {"traces": true}, "x": [1, 2.50]}'
        self.write(text)
        data = self.on()
        self.assertEqual(list(data), ["ui", "telemetry", "x"])
        self.assertEqual(data, {"ui": {"theme": "Größe ✓"}, "x": [1, 2.5], "telemetry": {
            "traces": True, "enabled": True, "target": "local", "outfile": str(self.telemetry), "logPrompts": False}})
        self.assertTrue(self.path.read_text("utf-8").startswith('{\n  "ui": {\n    "theme": "Größe ✓"\n'))
        self.assertEqual((self.backup.read_text("utf-8"), self.mode(self.path), self.mode(self.backup)), (text, 0o644, 0o644))
        # The file is there before Gemini CLI looks for it, and only this user can read it.
        self.assertEqual((self.telemetry.read_bytes(), self.mode(self.telemetry)), (b"", 0o600))
        found = self.open()
        self.assertTrue(found.is_on and found.will_be_on)
        found.turn_on()
        self.assertFalse(found.changed)
        self.off()
        self.assertEqual((self.path.read_text("utf-8"), self.mode(self.path), list(self.folder.iterdir())), (text, 0o644, [self.path]))

    @needs_a_lease
    def test_without_a_file(self):
        self.assertFalse(self.open().is_on)
        self.assertEqual(list(self.on()), ["telemetry"])
        self.assertEqual(self.mode(self.path), 0o600)
        self.off()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_what_changed_in_the_meantime_stays(self):
        self.write('{"a": 1, "telemetry": {"logPrompts": true, "outfile": "/made/up", "useCliAuth": true}}')
        self.on()
        data = json.loads(self.path.read_text("utf-8"))
        data["b"] = 2
        data["telemetry"] |= {"traces": True, "target": "gcp"}
        self.write(json.dumps(data))
        self.assertFalse(self.open().is_on)
        self.off()
        self.assertEqual(json.loads(self.path.read_text("utf-8")), {"a": 1, "b": 2, "telemetry": {
            "traces": True, "target": "gcp", "useCliAuth": True, "logPrompts": True, "outfile": "/made/up"}})
        self.assertFalse(self.backup.exists())

    def test_telemetry_that_goes_somewhere_else(self):
        for block, where in (
            ({"enabled": True}, "http://localhost:4317"), ({"enabled": True, "otlpEndpoint": "https://u:key@a.example:1/x?key=1"}, "https://a.example:1"),
            ({"enabled": True, "target": "gcp", "useCliAuth": True}, "Google Cloud"), ({"enabled": True, "outfile": "/made/up"}, "the file /made/up"),
            ({"enabled": True, "target": "gcp", "outfile": f"/made/up/{NAME}"}, "Google Cloud"),
            ({"enabled": True, "otlpEndpoint": "http://127.0.0.1:4318"}, "http://127.0.0.1:4318"), ({"enabled": True, "otlpEndpoint": "http://["}, "another address"),
            ({"enabled": False, "otlpEndpoint": "http://a.example"}, None), ({}, None), ({"enabled": True, "outfile": f"/made/up/{NAME}"}, None),
        ):
            with self.subTest(block=block):
                text = json.dumps({"telemetry": block})
                self.write(text)
                self.assertEqual(self.open().elsewhere(), where)
                if where:
                    after = self.on()["telemetry"]
                    # It would hold the telemetry back. The address is not used beside a file, and stays.
                    self.assertNotIn("useCliAuth", after)
                    self.assertEqual((after["target"], after["outfile"], after.get("otlpEndpoint")),
                                     ("local", str(self.telemetry), block.get("otlpEndpoint")))
                    self.assertIsNone(self.open().elsewhere())
                    self.off()
                    self.assertEqual(self.path.read_text("utf-8"), text)

    def test_telemetry_that_goes_to_the_receiver(self):
        for block, port in (
            ({"enabled": True, "otlpEndpoint": "http://localhost:4319/"}, 4319), ({"enabled": True, "otlpEndpoint": "http://127.0.0.1:5000"}, 5000),
            ({"enabled": True, "otlpEndpoint": "http://[::1]:4319", "target": "local"}, 4319), ({"enabled": True}, None), ({}, None),
            ({"enabled": True, "otlpEndpoint": "http://a.example:4319"}, None), ({"enabled": False, "otlpEndpoint": "http://127.0.0.1:4319"}, None),
            ({"enabled": True, "otlpEndpoint": "http://127.0.0.1:4319", "target": "gcp"}, None),
            ({"enabled": True, "otlpEndpoint": "http://127.0.0.1:4319", "outfile": "x"}, None),
        ):
            with self.subTest(block=block):
                self.write(json.dumps({"telemetry": block}))
                self.assertEqual([p for p in (4318, 4319, 5000) if self.open().sends_to(p)], [port] if port else [])

    def test_telemetry_that_was_set_up_by_hand(self):
        text = json.dumps({"telemetry": {"enabled": True, "outfile": f"/old/home/.gemini/{NAME}", "logPrompts": True, "traces": True}})
        self.write(text)
        self.assertTrue(self.open().is_on)
        # Its choice about prompts stays, and the folder is the right one.
        after = self.on()["telemetry"]
        self.assertEqual((after["logPrompts"], after["outfile"]), (True, str(self.telemetry)))
        for _ in range(2):
            self.off()
            self.assertEqual(json.loads(self.path.read_text("utf-8")), {"telemetry": {"logPrompts": True, "traces": True}})
            self.write(text)

    def test_the_name_says_where_the_home_folder_is_only_if_it_has_to(self):
        """In a container, or on another computer with the same settings, Gemini CLI would stop at once."""
        home = self.folder / "home"
        (home / ".gemini").mkdir(parents=True)
        (self.folder / "link").symlink_to(home / ".gemini")
        environ = {"HOME": str(home)}
        for folder, name in ((home / ".gemini", f"$HOME/.gemini/{NAME}"), (self.folder / "link", f"$HOME/.gemini/{NAME}"),
                             (home / "other" / ".gemini", f"{home}/other/.gemini/{NAME}"), (self.folder, f"{self.folder}/{NAME}")):
            self.assertEqual(gemini_telemetry.outfile(folder, environ), name)
        with mock.patch.dict(os.environ, environ):
            self.folder = home / ".gemini"
            self.path = self.folder / FILE
            self.assertEqual(self.on()["telemetry"]["outfile"], f"$HOME/.gemini/{NAME}")
            self.assertTrue(self.open().is_on)

    def test_an_old_backup_is_replaced_when_the_telemetry_is_off(self):
        self.write('{"a": 1}')
        self.on()
        self.write('{"b": 2}')
        self.on()
        self.assertEqual(self.backup.read_text("utf-8"), '{"b": 2}')
        # While it is on, the first one is kept.
        data = json.loads(self.path.read_text("utf-8"))
        data["telemetry"]["outfile"] = f"/old/home/{NAME}"
        self.write(json.dumps(data))
        self.on()
        self.assertEqual(self.backup.read_text("utf-8"), '{"b": 2}')

    def test_what_stintd_has_not_read_yet_stays(self):
        self.write("{}")
        self.on()
        self.telemetry.write_text("made up")
        self.on()
        self.assertEqual(self.telemetry.read_text(), "made up")
        self.off()
        self.assertEqual((self.path.read_text(), self.telemetry.read_text()), ("{}", "made up"))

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
        found.turn_on()
        self.write('{"new": 1}')
        with self.assertRaisesRegex(ValueError, "run it again"):
            found.save()
        self.assertEqual((self.path.read_text(), self.backup.exists()), ('{"new": 1}', False))

    @needs_a_lease
    def test_revert(self):
        for text in (None, '{"a": 1}'):
            with self.subTest(text=text):
                if text:
                    self.write(text)
                found = self.open()
                found.turn_on()
                found.save()
                found.revert()
                self.assertEqual([p.name for p in self.folder.iterdir()], [FILE] if text else [])
        self.on()
        before = self.path.read_bytes()
        found = self.open()
        found.turn_off()
        found.save()
        found.revert()
        self.assertEqual((self.path.read_bytes(), self.backup.read_text()), (before, text))
        self.assertTrue(self.telemetry.exists())

    def test_variables(self):
        self.assertEqual(gemini_telemetry.variables({
            "GEMINI_TELEMETRY_OUTFILE": "x", "GEMINI_TELEMETRY_ENABLED": "1", "GEMINI_API_KEY": "x",
            # These say nothing when there is a file.
            "GEMINI_TELEMETRY_OTLP_ENDPOINT": "x", "OTEL_EXPORTER_OTLP_ENDPOINT": "x"}),
            ["GEMINI_TELEMETRY_ENABLED", "GEMINI_TELEMETRY_OUTFILE"])


class Asking(InitCase):
    """`stintd init`. The answers are: sources, mode, content, project, receiver, then Gemini CLI."""
    BEFORE = '{"ui": {"theme": "made up"}}'
    ON = {"enabled": True, "target": "local", "outfile": f"$HOME/.gemini/{NAME}", "logPrompts": False}

    def setUp(self):
        super().setUp()
        self.gemini = self.home / ".gemini"
        self.gemini.mkdir()
        self.path, self.backup, self.telemetry = (self.gemini / name for name in (FILE, BACKUP, NAME))
        self.path.write_text(self.BEFORE)

    def block(self):
        return json.loads(self.path.read_text("utf-8")).get("telemetry")

    def turn_on(self, *flags):
        self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "on", *flags), 0, self.err)

    def assertUntouched(self, text=BEFORE):
        self.assertEqual((self.path.read_text(), sorted(p.name for p in self.gemini.iterdir())), (text, [FILE]))

    def test_enter_turns_it_on(self):
        self.assertEqual(self.answer("", "", "", "", "", "", "y", "n"), 0, self.err)
        self.assertRegex(self.out, r"Turn on the telemetry of Gemini CLI for stintd\? \[Y/n\]")
        # It says what it will do before it asks.
        question = self.out.index("Turn on the telemetry of Gemini")
        for text in (
            # Why.
            "session files leave out its helper calls: web search and fetch, routing, compression, and summaries",
            "the tokens and costs of those calls are missing", "stintd adds only those calls, so nothing is counted twice",
            # What changes.
            f"{self.path} is edited", f"enabled true, target local, outfile $HOME/.gemini/{NAME}",
            "logPrompts false, so prompts are not logged", f"{self.backup} keeps the file as it was",
            f"Gemini CLI writes its telemetry to {self.telemetry}, and sends it nowhere",
            # What is in the file all the same.
            "Only you can read it. It also has Gemini CLI's command line, with the prompt of `gemini -p`, and its system instructions",
            "stintd empties it after reading it. While stintd does not run, the file grows, and Gemini CLI works as usual",
            # The way back.
            f"Undo: {UNDO}\n",
        ):
            self.assertLess(self.out.index(text), question, text)
        self.assertNotIn("removed:", self.out)
        self.assertRegex(self.out, r"gemini-cli +telemetry for stintd on, in ")
        self.assertEqual((self.block(), self.backup.read_text()), (self.ON, self.BEFORE))
        self.assertEqual((self.telemetry.read_bytes(), stat.S_IMODE(self.telemetry.stat().st_mode)), (b"", 0o600))
        # It needs no receiver, and so no token.
        self.assertEqual(self.files(), {})
        # Enter keeps everything.
        before = self.path.read_bytes()
        with self.unchanged():
            self.assertEqual(self.answer("", "", "", "", "", "", "n"), 0, self.err)
        self.assertRegex(self.out, r"Keep the telemetry of Gemini CLI for stintd on\? \[Y/n\]")
        self.assertIn("Nothing to change", self.out)
        self.assertEqual(self.path.read_bytes(), before)

    def test_no(self):
        self.assertEqual(self.answer("", "", "", "", "", "n", "n"), 0, self.err)
        self.assertLess(self.out.index("Turn on the receiver?"), self.out.index("Turn on the telemetry"))
        self.assertUntouched()
        self.assertEqual(self.files(), {})

    def test_the_receiver_is_a_question_of_its_own(self):
        self.assertEqual(self.answer("", "", "", "", "y", "n", "y", "y", "n"), 0, self.err)
        self.assertEqual((Settings().load().otlp_receiver, self.block()), (True, self.ON))
        self.assertEqual(self.quiet("--mode", "local", "--otlp-receiver", "off"), 0, self.err)
        self.assertEqual((Settings().load().otlp_receiver, self.block()), (False, self.ON))

    def test_a_receiver_that_a_flag_leaves_as_it_is_needs_no_words(self):
        for now in ("off", "on"):
            for wanted, shown in ((None, True), (now, False)):
                with self.subTest(now=now, wanted=wanted):
                    Settings().set_receiver(now == "on")
                    flags = ("--otlp-receiver", wanted) if wanted else ()
                    self.assertEqual(self.answer("", "", "", "", *[""] * shown, "n", "n", flags=flags), 0, self.err)
                    self.assertEqual("\nReceiver\n" in self.out, shown)

    @needs_a_lease
    def test_a_folder_that_only_antigravity_uses_is_not_gemini_cli(self):
        self.path.unlink()
        for name in ("antigravity-cli", "antigravity"):
            (self.gemini / name).mkdir()
        names = lambda: sorted(path.name for path in self.gemini.iterdir())
        self.assertEqual(self.answer("", "", "", "", "", "n"), 0, self.err)
        self.assertNotIn("Gemini CLI", self.out)
        self.assertEqual(names(), ["antigravity", "antigravity-cli"])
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
                self.assertEqual(self.answer("", "", "", "", "", "n", "n"), 0, self.err)
                self.assertIn("Turn on the telemetry of Gemini CLI for stintd?", self.out)
                self.assertEqual([path.name for path in self.gemini.iterdir()], [name])
                (self.gemini / name).rmdir() if name == "tmp" else (self.gemini / name).unlink()

    @needs_a_lease
    def test_a_later_no_undoes_it(self):
        self.turn_on()
        self.assertEqual(self.answer("", "", "", "", "", "n", "y", "n"), 0, self.err)
        self.assertRegex(self.out, r"gemini-cli +telemetry for stintd off, in ")
        self.assertUntouched()

    def test_nothing_is_written_without_the_last_yes(self):
        with self.unchanged():
            self.assertEqual(self.answer("", "", "", "", "", "y", "n"), 1)
        self.assertUntouched()

    @needs_a_lease
    def test_without_questions_only_the_flag_changes_it(self):
        self.assertEqual(self.quiet("--mode", "local", "--otlp-receiver", "on"), 0, self.err)
        self.assertUntouched()
        self.turn_on()
        self.assertEqual(self.block(), self.ON)
        # It is said without a question too.
        self.assertIn("What changes:", self.out)
        self.assertEqual(self.quiet("--mode", "local"), 0, self.err)
        self.assertNotIn("What changes:", self.out)
        self.assertEqual(self.block(), self.ON)
        self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "off"), 0, self.err)
        self.assertUntouched()
        # The receiver has a flag of its own.
        self.assertTrue(Settings().load().otlp_receiver)
        self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "off"), 0, self.err)
        self.assertIn("Nothing to change", self.out)

    def test_telemetry_that_goes_elsewhere_needs_a_clear_yes(self):
        text = '{"telemetry": {"enabled": true, "otlpEndpoint": "http://collector.example.invalid:4317"}}'
        self.path.write_text(text)
        self.assertEqual(self.answer("", "", "", "", "", "", "n"), 0, self.err)
        self.assertIn("now sends its telemetry to http://collector.example.invalid:4317. That would stop.", self.out)
        self.assertRegex(self.out, r"Turn on the telemetry of Gemini CLI for stintd\? \[y/N\]")
        self.assertUntouched(text)

    @needs_a_lease
    def test_telemetry_that_goes_to_the_receiver_can_go_to_the_file(self):
        text = '{"telemetry": {"enabled": true, "otlpEndpoint": "http://127.0.0.1:5000", "otlpProtocol": "http"}}'
        self.path.write_text(text)
        Settings().set_receiver_port(5000)
        self.assertEqual(self.answer("", "", "", "", "", "", "y", "n"), 0, self.err)
        self.assertIn("now sends its telemetry to stintd's receiver. The file takes its place.", self.out)
        self.assertNotIn("That would stop", self.out)
        self.assertEqual(self.block(), {**self.ON, "otlpEndpoint": "http://127.0.0.1:5000", "otlpProtocol": "http"})
        self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "off"), 0, self.err)
        self.assertUntouched(text)

    def test_the_words_are_true_for_what_is_there_now(self):
        self.path.write_text(json.dumps({"telemetry": {**self.ON, "logPrompts": True, "useCliAuth": True}}))
        self.assertEqual(self.answer("", "", "", "", "", "", "n"), 1)
        self.assertIn("logPrompts stays on, as you set it, so the file will have your prompts", self.out)
        self.assertIn("removed: useCliAuth", self.out)
        self.assertNotIn("prompts are not logged", self.out)
        self.assertNotIn(BACKUP, self.out)

    def run_undo(self, text):
        """Run the command exactly as it was shown."""
        command, = re.findall(r"^Undo: (stintd init .*)$", text, re.MULTILINE)
        self.assertEqual(self.run_init(*command.split()[2:]), 0, self.err)
        self.assertRegex(self.out, r"gemini-cli +telemetry for stintd off")

    @needs_a_lease
    def test_the_undo_command_works_as_it_is_shown(self):
        # With a backend, --mode local would be refused.
        for urls in ({}, {"metrics_url": "https://metrics.example.invalid/v1/metrics"}):
            with self.subTest(urls):
                self.write(**urls)
                before = Settings().load().backends
                self.assertEqual(self.answer("", "", *[""] * bool(urls), "", "", "", "", "y", "n"), 0, self.err)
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
        self.manager.there = True
        return self.command("service", "remove")

    def ways_to_stop(self):
        """Every way to make stintd stop reading the file, and how to go on."""
        source = lambda *arguments: lambda: self.command("config", "source", *arguments)
        other = self.home / "other"
        other.mkdir(exist_ok=True)
        return {
            "the service": (self.remove_service, lambda: ""),
            "the source": (source("disable", "gemini-cli"), source("enable", "gemini-cli")),
            "its folder": (source("set-dirs", "gemini-cli", str(other)), source("reset", "gemini-cli")),
            "the input": (lambda: self.command("config", "input", "set", "gemini-cli", "logs"),
                          lambda: self.command("config", "input", "unset", "gemini-cli")),
        }

    @needs_a_lease
    def test_it_is_turned_off_when_stintd_stops_reading_it(self):
        """Nothing would keep the file small."""
        Settings().set_receiver(True)
        said = f"stintd: Turned off the telemetry of Gemini CLI in {self.path}, because stintd no longer reads it. `stintd init` can turn it on again.\n"
        for name, (stop, go_on) in self.ways_to_stop().items():
            with self.subTest(name):
                self.turn_on()
                self.assertEqual(stop(), said)
                self.assertUntouched()
                self.assertEqual(stop(), "")
                self.assertEqual(go_on(), "")

    @needs_a_lease
    def test_an_input_that_waits_for_the_receiver(self):
        self.turn_on()
        self.assertNotIn("Turned off", self.command("config", "input", "set", "gemini-cli", "logs"))
        self.assertEqual(self.block(), self.ON)
        self.assertIn("Turned off", self.command("config", "set", "otlp-receiver", "on"))
        self.assertUntouched()

    @needs_a_lease
    def test_each_folder_is_looked_at(self):
        other = self.home / "other"
        other.mkdir()
        self.command("config", "source", "add-dir", "gemini-cli", str(other))
        self.turn_on()
        # The user has turned the first one off since.
        self.path.write_text(self.BEFORE)
        said = self.remove_service()
        self.assertEqual((said.count("Turned off"), f"in {other / FILE}," in said), (1, True))
        self.assertEqual(list(other.iterdir()), [])
        # Or changed it so that stintd cannot.
        self.turn_on()
        self.path.write_text(self.path.read_text() + "// mine")
        said = self.remove_service()
        self.assertEqual((said.count("still writes"), said.count("Turned off"), list(other.iterdir())), (1, 1, []))

    def test_what_was_not_read_is_not_lost_silently(self):
        self.turn_on()
        self.telemetry.write_text("made up")
        self.assertIn(f"stintd: {self.telemetry} is still there, because Gemini CLI has it open or stintd had not read all of it. You can delete it.\n",
                      self.remove_service())
        self.assertEqual(self.telemetry.read_text(), "made up")

    def test_other_commands_leave_it_on(self):
        self.turn_on()
        (self.home / "other").mkdir()
        for arguments in (("config", "set", "otlp-receiver", "on"), ("config", "set", "otlp-receiver", "off"), ("config", "source", "disable", "codex"),
                          ("config", "source", "add-dir", "gemini-cli", str(self.home / "other")), ("config", "source", "list"), ("config", "input", "list"),
                          # There was no service to remove.
                          ("service", "remove")):
            with self.subTest(arguments):
                self.assertEqual(self.command(*arguments), "")
                self.assertEqual(self.block(), self.ON)

    def test_telemetry_that_is_not_for_stintd_is_left_alone(self):
        for text in (self.BEFORE, '{"telemetry": {"enabled": true, "otlpEndpoint": "http://127.0.0.1:4319"}}',
                     '{"telemetry": {"enabled": true, "outfile": "/made/up"}}', "{} // mine"):
            self.path.write_text(text)
            self.assertEqual(self.remove_service(), "")
            self.assertUntouched(text)
        self.path.unlink()
        self.assertEqual(self.remove_service(), "")

    def test_settings_that_cannot_be_changed_do_not_keep_the_service(self):
        self.turn_on()
        text = self.path.read_text() + "// mine"
        self.path.write_text(text)
        self.assertRegex(self.remove_service(), "^stintd: Gemini CLI still writes its telemetry for stintd, and nothing reads it now: .* has comments")
        self.assertEqual(self.path.read_text(), text)
        # Nobody knows what stintd reads now.
        self.directory.mkdir(parents=True, exist_ok=True)
        (self.directory / "config.json").write_text("not JSON")
        self.assertEqual(self.remove_service(), "")
        self.assertFalse(self.manager.there)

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

    @needs_a_lease
    def test_files_that_do_not_count(self):
        Settings().set_receiver(True)
        for change, why in ((lambda: Settings().set_source_enabled("gemini-cli", False), "disabled"),
                            (lambda: Settings().set_input("gemini-cli", "logs"), "stintd config input unset gemini-cli")):
            with self.subTest(why):
                self.turn_on()
                # As if by an older version, or by hand. Setup repairs it, without a question.
                change()
                self.assertEqual(self.answer("", "", "", "", "", "y", "n"), 0, self.err)
                self.assertNotIn("the telemetry of Gemini CLI for stintd", self.out)
                self.assertRegex(self.out, r"gemini-cli +telemetry for stintd off")
                self.assertUntouched()
                self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "on"), 1)
                self.assertIn(why, self.err)
                self.assertUntouched()
                Settings().set_source_enabled("gemini-cli", True)
                Settings().set_input("gemini-cli", None)

    def test_another_folder(self):
        other = self.home / "moved"
        (other / ".gemini").mkdir(parents=True)
        with mock.patch.dict(os.environ, GEMINI_CLI_HOME=str(other)):
            self.turn_on()
        self.assertUntouched()
        self.assertEqual(json.loads((other / ".gemini" / FILE).read_text())["telemetry"]["outfile"], str(other / ".gemini" / NAME))
        self.assertTrue((other / ".gemini" / NAME).exists())

    @needs_a_lease
    def test_all_files_or_none(self):
        for broken, what in ((mock.patch.object(init, "_save", side_effect=OSError(28, "No space left on device")), "stintd"),
                             (mock.patch.object(gemini_telemetry, "_replace", side_effect=self.only_once()), "gemini")):
            with self.subTest(what), broken, self.unchanged():
                self.assertEqual(self.quiet("--mode", "local", "--gemini-telemetry", "on", "--otlp-receiver", "on"), 1)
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

    @needs_a_lease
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


if __name__ == "__main__":
    unittest.main()
