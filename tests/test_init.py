"""The setup wizard. Every address, name, and secret here is made up."""

import base64
import contextlib
import io
import json
import os
import re
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
import managing
from stintd import cli, doctor, init, settings
from stintd.settings import Settings
from test_transport import _write_ca

COMPOSE = init.URLS["compose"]
COLLECTOR = init.URLS["collector"]
REGION = "prod-xx-made-up-0"
GATEWAY = f"https://otlp-gateway-{REGION}.grafana.net/otlp/v1"
TOKEN = "made-up-token-value"
TRACES, METRICS = "https://traces.example.invalid/v1/traces", "https://metrics.example.invalid/v1/metrics"
REAL_EXAMINE = doctor.examine
REAL_PATH = os.environ.get("PATH", os.defpath)
OK = [doctor.Check("sending", "traces", "ok", "works")]
BAD = [*OK, doctor.Check("sending", "metrics", "fail", "made-up failure")]
GRAFANA = ("--mode", "otlp", "--preset", "grafana-cloud", "--region", REGION, "--instance-id", "12345")
CUSTOM = ("--mode", "otlp", "--preset", "custom")


class Input(io.StringIO):
    def __init__(self, text, tty):
        super().__init__(text)
        self.tty = tty

    def isatty(self):
        return self.tty


class InitCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        environ = {
            "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / "config"),
            "XDG_STATE_HOME": str(self.home / "state"), "XDG_DATA_HOME": str(self.home / "data"),
            "PATH": str(self.home / "bin"),
        }
        self.directory = self.home / "config" / "stintd"
        self.examine = mock.Mock(return_value=OK)
        self.manager = managing.made_up(self)
        self.getpass = mock.Mock(side_effect=AssertionError("asked for a secret"))
        for patch in (
            mock.patch.dict(os.environ, environ, clear=True),
            mock.patch.object(doctor, "examine", self.examine),
            mock.patch("getpass.getpass", self.getpass),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def run_init(self, *arguments, stdin="", tty=False):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", Input(stdin, tty)), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            try:
                code = cli.main(["init", *arguments])
            except SystemExit as error:
                code = error.code
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def quiet(self, *arguments, stdin=""):
        return self.run_init("--non-interactive", *arguments, stdin=stdin)

    def answer(self, *answers, flags=(), secrets=()):
        self.getpass.side_effect = list(secrets)
        return self.run_init(*flags, stdin="".join(f"{a}\n" for a in answers), tty=True)

    def saved(self, name="config.json"):
        path = self.directory / name
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def write(self, name="config.json", **data):
        self.directory.mkdir(parents=True, exist_ok=True)
        # Not how stintd would format it, so any rewrite shows.
        (self.directory / name).write_text(json.dumps(data), encoding="utf-8")

    def files(self):
        if not self.directory.exists():
            return {}
        return {p.name: (p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns) for p in self.directory.iterdir()
                if p.name != settings.LOCK}

    def ca(self):
        with mock.patch.dict(os.environ, PATH=REAL_PATH):
            return str(_write_ca(self.home / "ca"))

    def secure(self, url=TRACES):
        """Save a custom traces backend with every option set. Return its CA file."""
        ca = self.ca()
        self.write(traces_url=url, traces_encoding="protobuf", traces_compression="gzip", traces_ca_file=ca)
        return ca

    @contextlib.contextmanager
    def unchanged(self):
        before = self.files()
        yield
        self.assertEqual(self.files(), before)


class NonInteractive(InitCase):
    def test_local(self):
        self.assertEqual(self.quiet("--mode", "local"), 0, self.err)
        self.assertIsNone(self.saved())
        self.assertIn("not sent", self.out)
        self.examine.assert_called_once()
        self.assertEqual(self.manager.installs, 0)

    def test_local_with_the_real_checks(self):
        with mock.patch.object(init.doctor, "examine", REAL_EXAMINE):
            self.assertEqual(self.quiet("--mode", "local"), 0, self.err)
        self.assertIn("no address set", self.out)

    def test_presets(self):
        for preset, urls in (("compose", COMPOSE), ("collector", COLLECTOR)):
            with self.subTest(preset=preset):
                self.assertEqual(self.quiet("--mode", "otlp", "--preset", preset), 0, self.err)
                self.assertEqual(self.saved(), {f"{signal}_url": url for signal, url in urls.items()})

    def test_grafana_cloud(self):
        self.assertEqual(self.quiet(*GRAFANA, stdin=f"{TOKEN}\n"), 0, self.err)
        self.assertEqual(self.saved(), {
            f"{signal}_{name}": value for signal in ("traces", "metrics")
            for name, value in (("url", f"{GATEWAY}/{signal}"), ("encoding", "protobuf"), ("compression", "gzip"))
        })
        login = "Basic " + base64.b64encode(f"12345:{TOKEN}".encode()).decode()
        for signal in ("traces", "metrics"):
            self.assertEqual(self.saved("credentials.json")[signal]["authorization"], login)
        self.assertEqual((self.directory / "credentials.json").stat().st_mode & 0o777, 0o600)
        self.assert_no_secret(TOKEN, login)

    def assert_no_secret(self, *secrets):
        for secret in secrets:
            self.assertNotIn(secret, self.out + self.err)
            self.assertNotIn(secret, json.dumps(self.saved() or {}))

    def test_custom(self):
        self.assertEqual(self.quiet(
            *CUSTOM, "--traces-url", TRACES, "--metrics-url", METRICS,
            "--metrics-encoding", "protobuf", "--traces-compression", "gzip",
        ), 0, self.err)
        self.assertEqual(self.saved(), {"traces_url": TRACES, "metrics_url": METRICS,
                                        "metrics_encoding": "protobuf", "traces_compression": "gzip"})
        self.assertEqual(self.quiet(*CUSTOM, "--metrics-url", "none"), 0, self.err)
        self.assertNotIn("metrics_url", self.saved())
        self.assertEqual(self.saved()["traces_url"], TRACES)

    def test_missing_or_wrong_input(self):
        cases = {
            (): "--mode",
            ("--mode", "otlp"): "--preset",
            CUSTOM: "--traces-url",
            (*CUSTOM, "--traces-url", "none"): "at least one",
            (*CUSTOM, "--traces-url", "nonsense"): "not an http",
            (*CUSTOM, "--traces-url", METRICS): "is one for metrics",
            (*CUSTOM, "--traces-url", TRACES, "--metrics-encoding", "json"): "needs a metrics address",
            (*CUSTOM, "--traces-url", TRACES, "--traces-ca-file", "/made/up.pem"): "CA file",
            GRAFANA[:4]: "--region",
            (*GRAFANA[:4], "--region", "evil.example/"): "region",
            GRAFANA[:6]: "--instance-id",
            GRAFANA: "stdin",
            ("--mode", "local", "--preset", "compose"): "--mode otlp",
            ("--mode", "local", "--traces-url", TRACES): "--preset custom",
            ("--mode", "otlp", "--preset", "compose", "--region", REGION): "grafana-cloud",
            ("--mode", "otlp", "--preset", "compose", "--clear-backend"): "--mode local",
        }
        for arguments, message in cases.items():
            with self.subTest(arguments=arguments):
                self.assertEqual(self.quiet(*arguments), 1)
                self.assertIn(message, self.err)
                self.assertIn("nothing was changed", self.err)
                self.assertEqual(self.files(), {})
        self.examine.assert_not_called()

    def test_a_secret_argument_is_refused_and_not_repeated(self):
        for arguments in (("--token", TOKEN), (f"--token={TOKEN}",), (TOKEN,)):
            self.assertEqual(self.quiet("--mode", "local", *arguments), 2)
            self.assertNotIn(TOKEN, self.out + self.err)
        self.assertEqual(self.quiet(*GRAFANA[:6], "--instance-id", TOKEN), 1)
        self.assertNotIn(TOKEN, self.out + self.err)

    def test_privacy_changes_only_when_asked(self):
        self.quiet("--mode", "otlp", "--preset", "compose")
        self.assertEqual(Settings().load().content, "metadata_only")
        self.assertEqual(Settings().load().project_path, "none")
        self.assertEqual(self.quiet("--mode", "otlp", "--content", "full", "--project-path", "folder"), 0, self.err)
        self.assertEqual((self.saved()["content"], self.saved()["project_path"]), ("full", "folder"))
        self.assertIn(COMPOSE["traces"], self.out)
        with self.unchanged():
            self.assertEqual(self.quiet("--mode", "otlp"), 0, self.err)

    def test_content_does_not_follow_to_a_new_server_unasked(self):
        self.write(traces_url=TRACES, content="full", project_path="full")
        with self.unchanged():
            self.assertEqual(self.quiet("--mode", "otlp", "--preset", "compose"), 1)
            self.assertIn("--content full", self.err)
            self.assertEqual(self.quiet("--mode", "otlp", "--preset", "compose", "--content", "full"), 1)
            self.assertIn("--project-path", self.err)
        self.assertEqual(self.quiet("--mode", "otlp", "--preset", "compose", "--content", "metadata_only",
                                    "--project-path", "none"), 0, self.err)
        self.assertEqual(self.saved()["content"], "metadata_only")

    def test_again_writes_nothing(self):
        for arguments, stdin in (
            (("--mode", "local"), ""),
            (("--mode", "otlp", "--preset", "compose", "--content", "no_tool_content"), ""),
            (GRAFANA + ("--content", "no_tool_content"), f"{TOKEN}\n"),
            ((*CUSTOM, "--traces-url", TRACES, "--content", "full"), ""),
        ):
            with self.subTest(arguments=arguments):
                extra = () if arguments[1] == "otlp" else ("--clear-backend",)
                self.assertEqual(self.quiet(*arguments, *extra, stdin=stdin), 0, self.err)
                with self.unchanged():
                    self.assertEqual(self.quiet(*arguments, *extra, stdin=stdin), 0, self.err)
                self.assertIn("Nothing to change", self.out)

    def test_grafana_again_without_the_token_keeps_the_login(self):
        self.quiet(*GRAFANA, stdin=f"{TOKEN}\n")
        with self.unchanged():
            self.assertEqual(self.quiet(*GRAFANA), 0, self.err)
            self.assertEqual(self.quiet(*GRAFANA[:4]), 0, self.err)
            self.assertEqual(self.quiet(*GRAFANA[:-1], "999"), 1)

    def test_local_needs_a_flag_to_remove_a_backend(self):
        self.quiet(*GRAFANA, stdin=f"{TOKEN}\n")
        with self.unchanged():
            self.assertEqual(self.quiet("--mode", "local"), 1)
        self.assertIn("--clear-backend", self.err)
        credentials = (self.directory / "credentials.json").read_bytes()
        self.assertEqual(self.quiet("--mode", "local", "--clear-backend"), 0, self.err)
        self.assertNotIn("traces_url", self.saved())
        self.assertNotIn("metrics_url", self.saved())
        self.assertEqual((self.directory / "credentials.json").read_bytes(), credentials)
        self.assertIn("stays saved", self.out)

    def test_a_new_preset_replaces_the_old_format(self):
        self.quiet(*GRAFANA, stdin=f"{TOKEN}\n")
        self.assertEqual(self.quiet("--mode", "otlp", "--preset", "compose"), 0, self.err)
        self.assertEqual(self.saved(), {f"{signal}_url": url for signal, url in COMPOSE.items()})
        self.quiet(*GRAFANA, stdin=f"{TOKEN}\n")
        self.assertEqual(self.quiet(*CUSTOM, "--traces-url", TRACES), 0, self.err)
        self.assertNotIn("traces_encoding", self.saved())
        self.assertEqual(self.saved()["metrics_encoding"], "protobuf")

    def test_headers_of_another_server_are_not_lost_silently(self):
        self.write(traces_url=TRACES, unknown="kept")
        self.write("credentials.json", traces={"server": "https://traces.example.invalid:443",
                                               "headers": {"x-made-up": "hidden-value"}})
        self.assertEqual(self.quiet("--mode", "otlp", "--preset", "compose"), 0, self.err)
        self.assertRegex(self.out, "x-made-up.*stays saved")
        self.assertEqual(self.saved()["unknown"], "kept")
        self.assertEqual(self.quiet(*GRAFANA, stdin=f"{TOKEN}\n"), 0, self.err)
        self.assertRegex(self.out, "x-made-up.*will be forgotten")
        self.assertNotIn("hidden-value", self.out)

    def test_disabled_sources(self):
        self.write(sources={"grok": {"enabled": False}})
        with self.unchanged():
            self.assertEqual(self.quiet("--mode", "local"), 0, self.err)
        self.assertRegex(self.out, r"grok +disabled")
        self.assertRegex(self.out, r"claude +on")

    def test_broken_settings_are_left_alone(self):
        self.write()
        (self.directory / "config.json").write_text("{broken", encoding="utf-8")
        with self.unchanged():
            self.assertEqual(self.quiet("--mode", "local"), 1)

    def test_a_failed_second_write_restores_the_first(self):
        for first_time in (True, False):
            if not first_time:
                self.write(traces_url=TRACES)
                self.write("credentials.json", traces={"server": "https://traces.example.invalid:443",
                                                       "authorization": "Bearer old"})
            real, calls = settings._save, []

            def save(path, data):
                calls.append(path.name)
                if len(calls) == 2:
                    raise OSError(28, "No space left on device")
                real(path, data)

            with self.subTest(first_time=first_time), self.unchanged(), mock.patch.object(init, "_save", save):
                self.assertEqual(self.quiet(*GRAFANA, stdin=f"{TOKEN}\n"), 1)
            self.assertEqual(calls, ["credentials.json", "config.json"])

    def test_a_change_made_meanwhile_is_not_overwritten(self):
        draft = init.Draft()
        draft.set_url("traces", TRACES)
        self.write(content="full")
        with self.unchanged(), self.assertRaises(ValueError):
            draft.save()

    def test_two_changes_at_once_are_both_kept(self):
        """One writer stops right before it writes. The other must not get in between."""
        here = {"server": "https://traces.example.invalid:443", "authorization": "Bearer made-up"}

        def with_draft():
            draft = init.Draft()
            draft.set_receiver_token(TOKEN)
            draft.save()

        def token():
            Settings().set_receiver_token(TOKEN)

        def login():
            Settings().set_authorization("traces", "Bearer made-up")

        for first, second in ((login, token), (token, login), (with_draft, login)):
            with self.subTest(first=first.__name__):
                self.write(traces_url=TRACES)
                self.write("credentials.json")
                real, writing, done = settings._save, threading.Event(), threading.Event()

                def save(path, data):
                    if threading.current_thread() is one and not writing.is_set():
                        writing.set()
                        # Without a lock the other one is done long before.
                        done.wait(0.5)
                    real(path, data)

                def other():
                    second()
                    done.set()

                one, two = threading.Thread(target=first), threading.Thread(target=other)
                with mock.patch.object(settings, "_save", save), mock.patch.object(init, "_save", save):
                    one.start()
                    self.assertTrue(writing.wait(5))
                    two.start()
                    one.join(5)
                    two.join(5)
                self.assertEqual(self.saved("credentials.json"), {
                    "traces": here, "otlp_receiver": {"token_sha256": settings.receiver_hash(TOKEN)}})

    def test_failed_checks_keep_the_settings(self):
        self.examine.return_value = BAD
        self.assertEqual(self.quiet("--mode", "otlp", "--preset", "compose"), 1)
        self.assertEqual(self.saved()["traces_url"], COMPOSE["traces"])
        self.assertIn("metrics", self.err)
        self.assertIn("saved", self.err)

    def test_a_real_backend_gets_no_activity(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/v1"
        with mock.patch.object(init.doctor, "examine", REAL_EXAMINE):
            self.assertEqual(self.quiet(*CUSTOM, "--traces-url", f"{url}/traces", "--metrics-url", f"{url}/metrics"),
                             0, self.out + self.err)
        self.assertEqual(dict(received), {"/v1/traces": doctor.EMPTY["traces"], "/v1/metrics": doctor.EMPTY["metrics"]})

    def test_a_removed_address_takes_its_options_along(self):
        ca = self.secure()
        self.assertEqual(self.quiet("--mode", "local", "--clear-backend"), 0, self.err)
        self.assertEqual(self.saved(), {})
        self.assertIn(f"CA file {ca} will be removed", self.out)
        self.assertEqual(self.quiet(*CUSTOM, "--traces-url", TRACES), 0, self.err)
        self.assertEqual(self.saved(), {"traces_url": TRACES})
        self.secure()
        self.assertEqual(self.quiet(*CUSTOM, "--traces-url", "none", "--metrics-url", METRICS), 0, self.err)
        self.assertEqual(self.saved(), {"metrics_url": METRICS})

    def test_grafana_to_local_resets_the_format(self):
        self.quiet(*GRAFANA, stdin=f"{TOKEN}\n")
        self.assertEqual(self.quiet("--mode", "local", "--clear-backend"), 0, self.err)
        self.assertEqual(self.saved(), {})

    def test_ca_file_option(self):
        ca = self.ca()
        self.assertEqual(self.quiet(*CUSTOM, "--traces-url", TRACES, "--traces-ca-file", ca), 0, self.err)
        self.assertEqual(self.saved(), {"traces_url": TRACES, "traces_ca_file": ca})
        with self.unchanged():
            self.assertEqual(self.quiet(*CUSTOM, "--traces-url", TRACES), 0, self.err)
        self.assertEqual(self.quiet(*CUSTOM, "--traces-ca-file", "none"), 0, self.err)
        self.assertEqual(self.saved(), {"traces_url": TRACES})

    def test_a_new_http_address_drops_the_ca_file(self):
        plain = TRACES.replace("https:", "http:")
        ca = self.secure()
        self.assertEqual(self.quiet(*CUSTOM, "--traces-url", plain), 0, self.err)
        self.assertEqual(self.saved(), {"traces_url": plain, "traces_encoding": "protobuf",
                                        "traces_compression": "gzip"})
        self.assertIn(f"CA file {ca} will be removed", self.out)
        # One that is asked for is saved, as for https.
        self.assertEqual(self.quiet(*CUSTOM, "--traces-url", plain, "--traces-ca-file", ca), 0, self.err)
        self.assertEqual(self.saved()["traces_ca_file"], ca)
        with self.unchanged():
            self.assertEqual(self.quiet(*CUSTOM, "--traces-url", plain), 0, self.err)

    def test_a_forgotten_public_header_is_reported(self):
        self.write(traces_url=TRACES, traces_headers={"server": "https://traces.example.invalid:443",
                                                      "values": {"x-made-up": "public"}})
        draft = init.Draft()
        draft.set_url("traces", COMPOSE["traces"])
        self.assertRegex(" ".join(init.unused_secrets(draft, "traces")), "x-made-up.*stays saved")
        draft.set_header("traces", "x-other", "hidden-value")
        self.assertRegex(" ".join(init.unused_secrets(draft, "traces")), "x-made-up.*will be forgotten")

    def test_a_bearer_token_is_not_a_grafana_login(self):
        self.write(**{f"{signal}_url": f"{GATEWAY}/{signal}" for signal in ("traces", "metrics")})
        entry = {"server": f"https://otlp-gateway-{REGION}.grafana.net:443"}
        basic = {**entry, "authorization": settings.basic("12345", TOKEN)}
        bearer = {**entry, "authorization": f"Bearer {TOKEN}"}
        for metrics in (bearer, basic):
            self.write("credentials.json", traces=bearer, metrics=metrics)
            with self.subTest(metrics=metrics), self.unchanged():
                self.assertEqual(self.quiet(*GRAFANA[:4]), 1)
                self.assertIn("--instance-id", self.err)
        # Asked for a new login at once, without an offer to keep that one.
        self.assertEqual(self.answer("", "", "grafana-cloud", "", "12345", "", "", "", "y", "n", secrets=[TOKEN]),
                         0, self.out + self.err)
        self.assertEqual(self.saved("credentials.json"), {"traces": basic, "metrics": basic})

    def test_unknown_sources_are_shown(self):
        self.write(sources={"made-up-source-name": {"enabled": True}})
        with self.unchanged():
            self.assertEqual(self.quiet("--mode", "local"), 0, self.err)
        self.assertRegex(self.out, r"made-up-source-name +unknown")

    def test_two_sources_cannot_share_a_folder(self):
        self.write(sources={"claude": {"directories": ["/made/up"]},
                            "claude-cowork": {"directories": ["/made/up/projects"]}})
        with self.unchanged():
            self.assertEqual(self.quiet("--mode", "otlp", "--preset", "compose"), 1)
        self.assertIn("share the folder", self.err)
        self.examine.assert_not_called()

    def test_a_failed_check_is_named_once(self):
        fail = doctor.Check("agents", "claude", "fail", "made-up failure")
        self.examine.return_value = [fail, *BAD, fail]
        self.assertEqual(self.quiet("--mode", "local"), 1)
        self.assertIn("failed: claude, metrics.", self.err)

    def test_wrong_options_fail_before_the_token_is_read(self):
        with mock.patch.object(cli, "_read_secret", side_effect=AssertionError("read a secret")):
            self.assertEqual(self.quiet(*GRAFANA, "--traces-url", TRACES, stdin=f"{TOKEN}\n"), 1)
        self.assertIn("--preset custom", self.err)


class Service(InitCase):
    def test_only_with_the_flag(self):
        self.assertEqual(self.quiet("--mode", "local", "--install-service"), 0, self.err)
        self.assertEqual(self.manager.installs, 1)

    def test_already_there(self):
        self.manager.there = True
        self.assertEqual(self.quiet("--mode", "local", "--install-service"), 0, self.err)
        self.assertIn("already installed", self.out)
        self.assertIn("See why with `made-up-log stintd`.", self.out)
        with mock.patch.object(doctor, "is_running", return_value=True):
            self.quiet("--mode", "local", "--install-service")
        self.assertIn("already running", self.out)
        self.assertEqual(self.manager.installs, 0)
        self.assertTrue(self.manager.there)

    def test_without_a_service_manager(self):
        self.manager.exists = False
        self.assertEqual(self.quiet("--mode", "local", "--install-service"), 0, self.err)
        self.assertIn("made-up manager is not available, so use `stintd run` instead", self.out)
        self.assertEqual(self.manager.installs, 0)

    def test_an_install_that_worked_stays_when_nobody_can_be_told(self):
        def say(text=""):
            if text == "stintd is running.":
                raise OSError("made up")

        with mock.patch.object(init, "say", say):
            self.quiet("--mode", "local", "--install-service")
        self.assertEqual(self.manager.installs, 1)
        self.assertTrue(self.manager.there)

    def test_a_failed_install_does_not_look_installed(self):
        self.manager.error = RuntimeError("Failed to connect to bus")
        self.assertEqual(self.quiet("--mode", "local", "--install-service"), 0, self.err)
        self.assertIn("Failed to connect to bus", self.out)
        self.assertEqual(self.manager.installs, 1)
        self.assertFalse(self.manager.there)


class Interactive(InitCase):
    # Answers in order: sources, mode, backend questions, content, project, save, service.

    def test_needs_a_terminal(self):
        self.assertEqual(self.run_init(stdin="\n" * 20), 2)
        self.assertIn("--non-interactive", self.err)
        self.assertEqual(self.files(), {})

    def test_first_time_local(self):
        self.assertEqual(self.answer("", "", "", "", "", "y"), 0, self.err)
        self.assertEqual(self.files(), {})
        self.assertEqual(self.manager.installs, 1)

    def test_first_time_compose(self):
        self.assertEqual(self.answer("", "otlp", "1", "", "", "", "y", "n"), 0, self.err)
        self.assertEqual(self.saved(), {f"{signal}_url": url for signal, url in COMPOSE.items()})
        self.assertEqual(self.manager.installs, 0)

    def test_grafana_then_accept_everything(self):
        self.assertEqual(self.answer(
            "", "otlp", "grafana-cloud", "Bad Region", REGION, "not-a-number", "12345", "", "", "", "y", "n",
            secrets=["", TOKEN]), 0, self.err)
        self.assertEqual(self.saved()["traces_url"], f"{GATEWAY}/traces")
        self.assertNotIn(TOKEN, self.out + self.err)
        with self.unchanged():
            self.assertEqual(self.answer("", "", "", "", "", "", "n"), 0, self.err)
            # Choosing it again shows the saved region, and keeps the login.
            self.assertEqual(self.answer("", "", "grafana-cloud", "", "", "", "", "", "n"), 0, self.err)
        self.assertIn(REGION, self.out)

    def test_custom_with_a_login_and_a_header(self):
        self.assertEqual(self.answer(
            "", "otlp", "custom", TRACES, "", "protobuf", "", "", "token", "x-made-up", "", "", "", "", "y", "n",
            secrets=[TOKEN, "hidden-value"]), 0, self.err)
        self.assertEqual(self.saved(), {"traces_url": TRACES, "traces_encoding": "protobuf"})
        self.assertEqual(self.saved("credentials.json"), {"traces": {
            "server": "https://traces.example.invalid:443", "authorization": f"Bearer {TOKEN}",
            "headers": {"x-made-up": "hidden-value"}}})
        self.assertNotIn(TOKEN, self.out + self.err)
        self.assertNotIn("hidden-value", self.out + self.err)
        with self.unchanged():
            self.assertEqual(self.answer("", "", "custom", *[""] * 7, "", "", "", "n"), 0, self.err)

    def test_one_login_for_both_signals(self):
        self.assertEqual(self.answer(
            "", "otlp", "custom", TRACES, "https://traces.example.invalid/v1/metrics", *[""] * 6,
            "password", "made-up-user", "", "y", "", "", "", "", "y", "n", secrets=[TOKEN]), 0, self.err)
        saved = self.saved("credentials.json")
        self.assertEqual(saved["traces"], saved["metrics"])

    def test_sources(self):
        self.write(sources={"grok": {"enabled": False}})
        with self.unchanged():
            self.assertEqual(self.answer("", "", "", "", "", "n"), 0, self.err)
        self.assertRegex(self.out, r"grok +disabled")
        self.assertEqual(self.answer("nonsense", "grok", "opencode", "", "", "", "", "", "y", "n"), 0, self.err)
        self.assertEqual(self.saved(), {"sources": {"opencode": {"enabled": False}}})

    def test_two_sources_cannot_share_a_folder(self):
        self.write(sources={"claude": {"directories": ["/made/up"]}, "claude-cowork": {"directories": ["/made/up/projects"]}})
        self.assertIsNotNone(init.Wizard(mock.Mock(), init.Draft()).conflict())
        self.assertEqual(self.answer("", "claude-cowork", "", "", "", "", "", "y", "n"), 0, self.err)
        self.assertFalse(self.saved()["sources"]["claude-cowork"]["enabled"])

    def test_removing_a_backend_is_confirmed(self):
        self.quiet("--mode", "otlp", "--preset", "compose")
        with self.unchanged():
            self.assertEqual(self.answer("", "local", "", "", "", "", "n"), 0, self.err)
        self.assertIn("backend is kept", self.out)
        self.assertEqual(self.answer("", "local", "y", "", "", "", "y", "n"), 0, self.err)
        self.assertEqual(self.saved(), {})

    def test_content_is_confirmed_after_the_destination(self):
        self.quiet("--mode", "otlp", "--preset", "compose")
        with self.unchanged():
            self.assertEqual(self.answer("", "", "", "full", "", "folder", "", "", "n"), 0, self.err)
        self.assertLess(self.out.index(f"will be sent to {COMPOSE['traces']}"), self.out.index("Turn on content full"))
        self.assertEqual(self.answer("", "", "", "full", "y", "folder", "y", "", "y", "n"), 0, self.err)
        self.assertEqual((self.saved()["content"], self.saved()["project_path"]), ("full", "folder"))
        # A new server needs a new yes. Without one, content goes back to private.
        self.assertEqual(self.answer("", "", "custom", TRACES, *[""] * 10, "", "", "", "", "", "y", "n"),
                         0, self.out + self.err)
        self.assertEqual(Settings().load().content, "metadata_only")
        self.assertEqual(Settings().load().project_path, "none")

    def test_local_content_stays_here(self):
        self.answer("", "local", "full", "y", "", "", "y", "n")
        self.assertIn("kept on this machine only", self.out)
        self.assertEqual(self.saved(), {"content": "full"})

    def test_cancelling_changes_nothing(self):
        self.write(traces_url=TRACES)
        self.write("credentials.json", traces={"server": "https://traces.example.invalid:443",
                                               "authorization": "Bearer made-up"})
        answers = ["grok", "", "otlp", "compose", "full", "y", "folder", "y", "y", ""]
        for count in range(len(answers) + 1):
            with self.subTest(count=count), self.unchanged():
                self.assertEqual(self.answer(*answers[:count]), 1)
                self.assertIn("nothing was changed", self.err)
        with self.unchanged():
            self.assertEqual(self.answer(*answers, "n"), 1)
        with self.unchanged():
            self.assertEqual(self.answer("", "otlp", "grafana-cloud", REGION, "12345",
                                         secrets=[KeyboardInterrupt]), 1)
        self.examine.assert_not_called()

    def test_wrong_options_fail_before_any_question(self):
        for flags, message in (
            (("--mode", "local", "--preset", "compose"), "--mode otlp"),
            (("--mode", "local", "--region", REGION), "grafana-cloud"),
            (("--mode", "otlp", "--clear-backend"), "--mode local"),
            (("--preset", "compose", "--clear-backend"), "--mode local"),
            (("--preset", "compose", "--traces-url", TRACES), "--preset custom"),
            (("--region", REGION, "--traces-url", TRACES), "different presets"),
            (("--traces-url", "none", "--traces-encoding", "json"), "needs a traces address"),
            (("--traces-url", "none", "--metrics-url", "none"), "at least one"),
        ):
            with self.subTest(flags=flags), mock.patch("builtins.input", side_effect=AssertionError("asked")):
                self.assertEqual(self.answer(flags=flags), 1)
                self.assertIn(message, self.err)
        self.assertEqual(self.files(), {})

    def test_options_that_an_answer_makes_useless_are_refused(self):
        for answers, flags, message in (
            (("", "local"), ("--preset", "compose"), "--preset needs --mode otlp"),
            (("", "local"), ("--region", REGION), "grafana-cloud"),
            (("", "otlp"), ("--clear-backend",), "--mode local"),
            (("", "otlp", "compose"), ("--region", REGION), "grafana-cloud"),
        ):
            with self.subTest(flags=flags):
                self.assertEqual(self.answer(*answers, flags=flags), 1)
                self.assertIn(message, self.err)
        self.assertEqual(self.files(), {})

    def test_a_new_http_address_drops_the_ca_file(self):
        ca = self.secure()
        plain = TRACES.replace("https:", "http:")
        self.assertEqual(self.answer("", "", "custom", plain, "", "", "", "", "", "", "", "", "y", "n"),
                         0, self.out + self.err)
        self.assertNotIn("traces_ca_file", self.saved())
        self.assertIn(f"CA file {ca} will be removed", self.out)

    def test_removing_a_saved_login(self):
        here = "https://traces.example.invalid:443"
        self.write(traces_url=TRACES)
        self.write("credentials.json", traces={"server": here, "authorization": "Bearer made-up",
                                               "headers": {"x-made-up": "hidden-value"}})
        self.assertEqual(self.answer("", "", "custom", *[""] * 5, "none", "", "", "", "", "y", "n"),
                         0, self.out + self.err)
        self.assertEqual(self.saved("credentials.json"),
                         {"traces": {"server": here, "headers": {"x-made-up": "hidden-value"}}})

    def test_no_login_keeps_the_one_of_another_server(self):
        self.write(traces_url=TRACES)
        self.write("credentials.json", traces={"server": "https://other.example.invalid:443",
                                               "authorization": "Bearer made-up"})
        with self.unchanged():
            self.assertEqual(self.answer("", "", "custom", *[""] * 5, "none", "", "", "", "", "n"),
                             0, self.out + self.err)
        self.assertRegex(self.out, "the login.*stays saved")

    def test_a_wrong_token_is_asked_again(self):
        self.assertEqual(self.answer(
            "", "otlp", "custom", TRACES, *[""] * 4, "token", "", "", "", "", "y", "n",
            secrets=["made-up-t\u00f6ken", TOKEN]), 0, self.out + self.err)
        self.assertIn("plain text", self.out)
        self.assertNotIn("made-up-t", self.out + self.err)
        self.assertEqual(self.saved("credentials.json")["traces"]["authorization"], f"Bearer {TOKEN}")

    def test_stopping_at_the_service_question_says_what_was_saved(self):
        self.assertEqual(self.answer("", "otlp", "compose", "", "", "", "y"), 1)
        self.assertIn("settings are saved", self.err)
        self.assertNotIn("nothing was changed", self.err)
        self.assertEqual(self.saved()["traces_url"], COMPOSE["traces"])

    def token_shown(self):
        return re.findall(r"stintd_otlp_[\w-]{43}", self.out + self.err)

    def test_the_receiver_stays_off_by_default(self):
        for flags in ((), ("--otlp-receiver-port", "4319")):
            with self.subTest(flags=flags):
                self.assertEqual(self.answer("", "", "", "", "", "y", "n", flags=flags), 0, self.err)
                self.assertRegex(self.out, r"Turn on the receiver\? \[y/N\]")
                self.assertNotIn("Create a token", self.out)
                self.assertFalse(Settings().load().otlp_receiver)
                self.assertIsNone(self.saved("credentials.json"))

    def test_the_receiver_with_a_token(self):
        # Enter takes the token.
        self.assertEqual(self.answer("", "", "", "", "y", "", "y", "n"), 0, self.err)
        self.assertRegex(self.out, r"Create a token\? \[Y/n\]")
        config, (token,) = Settings().load(), self.token_shown()
        self.assertEqual((config.otlp_receiver, config.otlp_receiver_token), (True, settings.receiver_hash(token)))
        self.assertRegex(self.out, r"receiver +http://127.0.0.1:4319 \(with a token\)")
        self.assertLess(self.out.index("Saved in"), self.out.index(token))
        # Enter keeps the receiver and its token, and no other one is offered.
        with self.unchanged():
            self.assertEqual(self.answer("", "", "", "", "", "n"), 0, self.err)
        self.assertEqual(self.token_shown(), [])
        # The token outlives the receiver.
        self.assertEqual(self.answer("", "", "", "", "n", "y", "n"), 0, self.err)
        self.assertFalse(Settings().load().otlp_receiver)
        self.assertEqual(self.answer("", "", "", "", "y", "y", "n"), 0, self.err)
        self.assertIn("already saved", self.out)
        self.assertEqual(Settings().load(), config)

    def test_the_receiver_without_a_token(self):
        self.assertEqual(self.answer("", "", "", "", "n", "y", "n", flags=("--otlp-receiver", "on")), 0, self.err)
        self.assertNotIn("Turn on the receiver", self.out)
        self.assertEqual(self.out.count("\nReceiver\n"), 1)
        self.assertLess(self.out.index("\nReceiver\n"), self.out.index("Create a token?"))
        self.assertRegex(self.out, r"\(without a token\)")
        self.assertEqual((self.saved(), self.saved("credentials.json")), ({"otlp_receiver": True}, None))

    def test_a_token_that_is_not_saved_is_not_shown(self):
        with self.unchanged():
            self.assertEqual(self.answer("", "", "", "", "y", "y", "n"), 1)
        self.assertEqual(self.token_shown(), [])

    def test_the_receiver_cannot_use_the_port_of_a_backend(self):
        self.write(traces_url="http://127.0.0.1:4319/v1/traces")
        with self.unchanged():
            self.assertEqual(self.answer("", "", "", "", "", "y", "n"), 0, self.err)
        self.assertIn("The receiver stays off: the traces address is stintd's own OTLP receiver.", self.out)

    def test_nothing_about_the_receiver_without_questions(self):
        self.assertEqual(self.quiet("--mode", "local"), 0, self.err)
        self.assertEqual(self.files(), {})
        # Nobody may be there to read a token.
        self.assertEqual(self.quiet("--mode", "local", "--otlp-receiver", "on"), 0, self.err)
        self.assertEqual((self.saved("credentials.json"), self.token_shown()), (None, []))


if __name__ == "__main__":
    unittest.main()
