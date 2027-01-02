"""`stintd init`: a guided setup, from finding agents to a checked configuration.

Answers change copies in memory. Files are written once, after the whole result is valid.
"""

import base64
import copy
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import urlsplit

from stintd import cli, doctor, gemini_cli, gemini_telemetry, platforms
from stintd.events import CONTENT_MODES, DEFAULT_CONTENT
from stintd.otlp import DEFAULT_PROJECT, PROJECT_MODES
from stintd.platforms import state_dir
from stintd.sender import check_url
from stintd.settings import (
    COMPRESSIONS, CREDENTIALS, DEFAULT_RECEIVER_PORT, ENCODINGS, SETTINGS, SIGNALS, Settings, _load, _save, basic,
    check_ca_file, check_header_name, check_signal, new_receiver_token, only_writer, server,
)
from stintd.registry import source_ids
from stintd.sources import folder_problem, open_sources, resolved_directories

MODES = ("local", "otlp")
PRESETS = {
    "compose": "Tempo and Prometheus from the Compose example, on this computer",
    "collector": "an OpenTelemetry Collector on this computer",
    "grafana-cloud": "Grafana Cloud, with an instance ID and a token",
    "custom": "your own addresses",
}
URLS = {
    "compose": {
        "traces": "http://localhost:4318/v1/traces",
        "metrics": "http://localhost:9090/api/v1/otlp/v1/metrics",
    },
    "collector": {
        "traces": "http://localhost:4318/v1/traces",
        "metrics": "http://localhost:4318/v1/metrics",
    },
}
# Encoding and compression, for both signals.
FORMATS = {"compose": ("json", "none"), "collector": ("json", "none"), "grafana-cloud": ("protobuf", "gzip")}
GRAFANA = "https://otlp-gateway-{region}.grafana.net/otlp/v1/{signal}"
REGION = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
INSTANCE = re.compile(r"[0-9]{1,20}")
OPTIONS = ("url", "encoding", "compression", "ca_file")
CONTENT_HELP = {
    "metadata_only": "models, tokens, prices, times, tool names, ids, and the name of this computer",
    "no_tool_content": "also titles, prompts, and replies",
    "full": "also tool inputs and results",
}
PROJECT_HELP = {"none": "no project", "folder": "the folder name", "full": "also the full path"}


def add_arguments(parser):
    parser.add_argument("--non-interactive", action="store_true", help="ask nothing, and fail if something is missing")
    parser.add_argument("--mode", choices=MODES, help="keep everything on this computer, or send to an OTLP backend")
    parser.add_argument("--preset", choices=tuple(PRESETS), help="which backend to send to")
    parser.add_argument("--region", help="Grafana Cloud region, for example prod-us-east-0")
    parser.add_argument("--instance-id", help="Grafana Cloud instance ID. The token is read from a prompt or stdin")
    for signal in SIGNALS:
        parser.add_argument(f"--{signal}-url", help=f"custom {signal} address, or none")
        parser.add_argument(f"--{signal}-encoding", choices=ENCODINGS, help=f"custom {signal} encoding")
        parser.add_argument(f"--{signal}-compression", choices=COMPRESSIONS, help=f"custom {signal} compression")
        parser.add_argument(f"--{signal}-ca-file", help=f"CA file for the custom {signal} address, or none")
    parser.add_argument("--content", choices=CONTENT_MODES, help="what traces may include (default: metadata_only)")
    parser.add_argument("--project-path", choices=PROJECT_MODES, help="what traces say about the project (default: none)")
    parser.add_argument("--otlp-receiver", choices=("on", "off"),
                        help="let programs on this computer send their telemetry to stintd (default: off)")
    parser.add_argument("--otlp-receiver-port", type=int, help=f"its port (default: {DEFAULT_RECEIVER_PORT})")
    parser.add_argument("--gemini-telemetry", choices=("on", "off"),
                        help="change Gemini CLI's settings so that it writes the calls that its session files do not have to a "
                             "file for stintd, or undo that")
    parser.add_argument("--clear-backend", action="store_true", help="let --mode local remove the saved addresses")
    parser.add_argument("--install-service", action="store_true", help="install and start the background service")


class Draft(Settings):
    """Settings whose changes stay in memory until `save`."""

    def __init__(self, directory=None):
        super().__init__(directory)
        self.before = {name: _load(self.directory / name) for name in (SETTINGS, CREDENTIALS)}
        self.now = copy.deepcopy(self.before)

    def _read(self, name):
        return copy.deepcopy(self.now[name])

    def _write(self, name, data):
        self.now[name] = copy.deepcopy(data)

    def _alone(self):
        """Nothing is written before `save`, which checks what others did meanwhile."""
        return nullcontext()

    def changed(self):
        return [name for name in (CREDENTIALS, SETTINGS) if self.now[name] != self.before[name]]

    def save(self):
        """Write the files that changed: all of them, or none."""
        changed = self.changed()
        if not changed:
            return
        with only_writer(self.directory):
            self._save_files(changed)

    def _save_files(self, changed):
        for name, data in self.before.items():
            if _load(self.directory / name) != data:
                raise ValueError(f"{name} was changed by something else during the setup, so run it again")
        # Only this user can open the folder that holds the backups.
        with tempfile.TemporaryDirectory(dir=self.directory, prefix=".init.") as folder:
            backups = {}
            for name in changed:
                path, backup = self.directory / name, Path(folder) / name
                if not os.path.lexists(path):
                    backups[name] = None
                    continue
                try:
                    # The same file, so putting it back needs no space and changes nothing.
                    os.link(path, backup, follow_symlinks=False)
                except OSError:
                    shutil.copy2(path, backup)
                backups[name] = backup
            try:
                for name in changed:
                    _save(self.directory / name, self.now[name])
            except BaseException:
                try:
                    for name, backup in backups.items():
                        if backup is None:
                            (self.directory / name).unlink(missing_ok=True)
                        else:
                            os.replace(backup, self.directory / name)
                except OSError as error:
                    raise RuntimeError(f"saving failed, and {name} could not be put back: {error.strerror}. "
                                       "Check it with `stintd config`") from None
                raise


def say(text=""):
    print("\n".join(map(cli.printable, text.split("\n"))))


def address(url):
    """An address without its query, which could hold a key."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def grafana_region(draft):
    """The region if both addresses are Grafana Cloud's, or None."""
    found = re.fullmatch(r"https://otlp-gateway-([a-z0-9-]+)\.grafana\.net/otlp/v1/traces", draft.url("traces") or "")
    if found and draft.url("metrics") == GRAFANA.format(region=found[1], signal="metrics"):
        return found[1]
    return None


def is_preset(draft):
    """Whether the saved addresses came from a preset."""
    urls = {signal: draft.url(signal) for signal in SIGNALS}
    return urls in URLS.values() or grafana_region(draft) is not None


def check_region(text):
    if len(text) > 63 or not REGION.fullmatch(text):
        raise ValueError("the region must be a name like prod-us-east-0")
    return text


def check_instance(text):
    # Not repeated in the message, because it could be a token.
    if not INSTANCE.fullmatch(text):
        raise ValueError("the instance ID must be a number")
    return text


def flag(name):
    return "--" + name.replace("_", "-")


class Wizard:
    def __init__(self, args, draft):
        self.args, self.draft = args, draft
        self.asks = not args.non_interactive
        self.old_urls = {signal: draft.url(signal) for signal in SIGNALS}
        # A new token for the receiver, to show once it is saved.
        self.token = None
        # The settings of Gemini CLI, one for each of its folders.
        self.gemini = []

    # Questions

    def ask(self, question, default="", check=lambda text: text, shown=None):
        """One line. Enter takes the default, and a wrong answer is asked again."""
        shown = default if shown is None else shown
        while True:
            text = input(cli.printable(f"{question}{f' [{shown}]' if shown else ''}: ")).strip()
            try:
                return check(text or default)
            except ValueError as error:
                say(f"  {error}")

    def confirm(self, question, default):
        def check(text):
            if text.lower() in ("y", "yes"):
                return True
            if text.lower() in ("n", "no"):
                return False
            raise ValueError("answer y or n")

        return self.ask(question, "y" if default else "n", check, "Y/n" if default else "y/N")

    def choose(self, question, options, default):
        """One of `options`, a dict of names and what they mean, by name or number."""
        names = list(options)
        say(question)
        for number, name in enumerate(names, 1):
            say(f"  {number}) {name}: {options[name]}")

        def check(text):
            if text in names:
                return text
            if text.isascii() and text.isdigit() and 1 <= int(text) <= len(names):
                return names[int(text) - 1]
            raise ValueError(f"answer with a name or a number from 1 to {len(names)}")

        return self.ask("Choice", default, check)

    def secret(self, prompt):
        while True:
            try:
                return cli._read_secret(prompt)
            except ValueError as error:
                say(f"  {error}")

    # Steps

    def sources(self):
        say("Agents")
        self.list_sources()
        while self.asks:
            problem = self.conflict()
            if problem:
                say(f"  {problem}. Turn one of them off.")
            name = self.ask("Type a source to turn it on or off, or press Enter to go on")
            if not name:
                if problem:
                    continue
                return
            if name not in source_ids():
                say(f"  there is no source called {name}")
                continue
            self.draft.set_source_enabled(name, not self.draft.load().sources[name].enabled)
            self.list_sources()

    def conflict(self):
        try:
            open_sources(self.draft.load())
        except ValueError as error:
            return str(error)
        return None

    def list_sources(self):
        config = self.draft.load()
        width = max(map(len, (*source_ids(), *config.unknown_sources)))
        for source_id in source_ids():
            state = "on" if config.sources[source_id].enabled else "disabled"
            found = resolved_directories(source_id, config)
            for _, path in found:
                say(f"  {source_id:<{width}}  {state:<8}  {path} ({folder_problem(path) or 'found'})")
            if not found:
                # Only a source from another package can be without its usual folder.
                say(f"  {source_id:<{width}}  {state}")
        problems = []
        open_sources(config, check_conflicts=False, problems=problems)
        for source_id, reason in dict.fromkeys(problems):
            say(f"  {source_id:<{width}}  problem   {reason}")
        for source_id in config.unknown_sources:
            say(f"  {source_id:<{width}}  unknown")

    def backend(self):
        """Choose where to send."""
        args, draft = self.args, self.draft
        configured = [url for url in self.old_urls.values() if url]
        mode = args.mode
        if mode is None:
            if not self.asks:
                raise ValueError("--non-interactive needs --mode local or --mode otlp")
            mode = self.choose("Where should the data go?", {
                "local": "keep it on this computer", "otlp": "send it to a backend you choose",
            }, "otlp" if configured else "local")
            refuse_unused(args, mode, args.preset)
        if mode == "local":
            if configured:
                where = " and ".join(dict.fromkeys(map(address, configured)))
                if not args.clear_backend:
                    if not self.asks:
                        raise ValueError(f"stintd now sends to {where}. Add --clear-backend to remove that")
                    if not self.confirm(f"stintd now sends to {where}. Remove that and stop sending?", False):
                        say("The backend is kept, and stintd will still send to it.")
                        return
                for signal in SIGNALS:
                    if draft.url(signal):
                        self.remove_backend(signal)
            return
        preset = args.preset
        if preset is None:
            if self.asks:
                options = dict(PRESETS)
                if configured:
                    options = {"keep": f"what is saved now, {' and '.join(map(address, configured))}", **options}
                preset = self.choose("Which backend?", options, "keep" if configured else "compose")
            elif configured:
                preset = "keep"
            else:
                raise ValueError(f"--mode otlp needs --preset {', '.join(PRESETS)}")
            refuse_unused(args, mode, preset)
        if preset == "keep":
            return
        if preset == "custom":
            self.custom()
            return
        if preset == "grafana-cloud":
            region = self.region()
            urls = {signal: GRAFANA.format(region=region, signal=signal) for signal in SIGNALS}
        else:
            urls = URLS[preset]
        for signal in SIGNALS:
            self.set_backend(signal, urls[signal], *FORMATS[preset], None)
        if preset == "grafana-cloud":
            self.grafana_login()

    def set_backend(self, signal, url, encoding, compression, ca_file):
        """Change only what differs, so that equal answers change nothing."""
        draft = self.draft
        if ca_file is None and draft.ca_file(signal):
            say(f"The saved {signal} CA file {draft.ca_file(signal)} will be removed from the settings.")
        for current, new, default, save in (
            (draft.url(signal), url, None, draft.set_url),
            (draft.encoding(signal), encoding, "json", draft.set_encoding),
            (draft.compression(signal), compression, "none", draft.set_compression),
            (draft.ca_file(signal), ca_file, None, draft.set_ca_file),
        ):
            if new != current:
                save(signal, None if new == default else new)

    def remove_backend(self, signal):
        """Remove an address with its format and CA file, so that a later one does not inherit them."""
        self.set_backend(signal, None, "json", "none", None)

    def region(self):
        current = grafana_region(self.draft)
        if self.args.region is not None:
            return check_region(self.args.region)
        if self.asks:
            return self.ask("Region, as in otlp-gateway-REGION.grafana.net, for example prod-us-east-0",
                            current or "", check_region)
        if current is None:
            raise ValueError("--preset grafana-cloud needs --region")
        return current

    def grafana_login(self):
        saved = {self.draft.backend(signal).authorization for signal in SIGNALS}
        user = self.args.instance_id
        # Grafana Cloud uses Basic, so another kind of login is not one of its own.
        kept = all(login and login.startswith("Basic ") for login in saved)
        if user is not None:
            check_instance(user)
        if self.asks:
            if user is None:
                if kept and self.confirm("Keep the saved Grafana Cloud login?", True):
                    return
                user = self.ask("Instance ID", check=check_instance)
            token = self.secret("Token: ")
        elif user is None:
            if kept:
                return
            raise ValueError("--preset grafana-cloud needs --instance-id, and the token on stdin")
        else:
            try:
                if sys.stdin.isatty():
                    raise ValueError("nothing was entered")
                token = cli._read_secret("")
            except ValueError:
                # The same command again, without the token, for the login that is already saved.
                if kept and all(self.user_of(login) == user for login in saved):
                    say("No token was given, so the saved login is kept.")
                    return
                raise ValueError("the Grafana Cloud token must be given on stdin") from None
        for signal in SIGNALS:
            self.draft.set_authorization(signal, basic(user, token))

    @staticmethod
    def user_of(login):
        try:
            return base64.b64decode(login.partition(" ")[2]).decode().partition(":")[0]
        except ValueError:
            return None

    def custom(self):
        args, draft, from_preset = self.args, self.draft, is_preset(self.draft)
        given = {signal: getattr(args, f"{signal}_url") for signal in SIGNALS}
        if not self.asks and not any(self.old_urls.values()) and not any(given.values()):
            raise ValueError("--preset custom needs --traces-url or --metrics-url")
        while True:
            urls = {signal: self.custom_url(signal, given[signal]) for signal in SIGNALS}
            if any(urls.values()):
                break
            if not self.asks or None not in given.values():
                raise ValueError("custom needs at least one address, or use --mode local")
            say("  give at least one address")
        for signal in SIGNALS:
            url, current = urls[signal], self.old_urls[signal]
            options = {name: getattr(args, f"{signal}_{name}") for name in OPTIONS[1:]}
            if url is None:
                unused = next((name for name, value in options.items() if value is not None), None)
                if unused:
                    raise ValueError(f"{flag(f'{signal}_{unused}')} needs a {signal} address")
                if current:
                    self.remove_backend(signal)
                continue
            # A preset's format belongs to its own server.
            reset = from_preset and url != current
            encoding = options["encoding"] or ("json" if reset else draft.encoding(signal))
            compression = options["compression"] or ("none" if reset else draft.compression(signal))
            if self.asks:
                if not options["encoding"]:
                    encoding = self.ask(f"{signal} encoding, json or protobuf", encoding, one_of(ENCODINGS))
                if not options["compression"]:
                    compression = self.ask(f"{signal} compression, none or gzip", compression, one_of(COMPRESSIONS))
            ca_file = self.ca_file(signal, options["ca_file"], url)
            self.set_backend(signal, url, encoding, compression, ca_file)
        if self.asks:
            self.custom_secrets()

    def custom_url(self, signal, given):
        current = self.old_urls[signal]

        def check(text):
            return None if text in ("", "none") else check_signal(signal, check_url(text))

        if given is not None:
            return check(given)
        if not self.asks:
            return current
        return self.ask(f"{signal} address, or none", current or "", check, address(current) if current else "none")

    def ca_file(self, signal, given, url):
        current = self.draft.ca_file(signal)

        def check(text):
            if text in ("", "none"):
                return None
            path = os.path.abspath(Path(text).expanduser())
            return path if path == current else check_ca_file(path)

        if given is not None:
            return check(given)
        if url.startswith("http://"):
            # Not used without TLS, so a new address does not take it along.
            return current if url == self.old_urls[signal] else None
        if not self.asks:
            return current
        return self.ask(f"{signal} CA file, or none", current or "none", check)

    def custom_secrets(self):
        used = None
        for signal in SIGNALS:
            backend = self.draft.backend(signal)
            if backend is None:
                continue
            here = server(backend.url)
            if used and used[0] == here and self.confirm("Use the same login for metrics?", True):
                self.draft.set_authorization(signal, used[1])
            else:
                options = {"none": "no login"}
                if backend.authorization:
                    options = {"keep": "the saved login", "none": "no login, and remove the saved one"}
                kind = self.choose(f"How does stintd log in to {address(backend.url)}?", {
                    **options, "token": "a bearer token", "password": "a user name and password",
                }, next(iter(options)))
                if kind in ("token", "password"):
                    self.warn_plain(backend.url)
                    used = (here, self.new_login(signal, kind))
                elif kind == "none" and backend.authorization:
                    self.draft.set_authorization(signal, None)
            while True:
                name = self.ask(f"Secret header to add for {signal}, or press Enter to go on",
                                check=lambda text: check_header_name(text) if text else "")
                if not name:
                    break
                self.warn_plain(backend.url)
                try:
                    self.draft.set_header(signal, name, self.secret("Value: "))
                except ValueError as error:
                    say(f"  {error}")

    def new_login(self, signal, kind):
        """Ask for a login until it can be saved, and return it."""
        while True:
            try:
                if kind == "password":
                    user = self.ask("User name", check=check_user)
                    login = basic(user, self.secret("Password: "))
                else:
                    login = f"Bearer {self.secret('Token: ')}"
                self.draft.set_authorization(signal, login)
                return login
            except ValueError as error:
                say(f"  {error}")

    @staticmethod
    def warn_plain(url):
        if url.startswith("http://"):
            say("This address is not encrypted, so others on the network could read the secret.")

    def privacy(self):
        draft = self.draft
        url = draft.url("traces")
        moved = url is not None and url != self.old_urls["traces"]
        if url:
            destination = f"sent to {address(url)}"
        else:
            destination = "kept on this machine only"
        if self.asks:
            say()
            say(f"Privacy\nTraces are {destination}. By default they hold only metadata, never prompts, replies, "
                "tool data, or project paths.")
        self.exported("content", "What may traces include?", CONTENT_HELP, DEFAULT_CONTENT,
                      draft.content(), draft.set_content, moved, destination)
        self.exported("project_path", "What may traces say about the project?", PROJECT_HELP, DEFAULT_PROJECT,
                      draft.project_path(), draft.set_project_path, moved, destination)

    def receiver(self):
        """Whether programs on this computer may send to stintd. Only a yes turns it on."""
        args, draft = self.args, self.draft
        if args.otlp_receiver_port is not None:
            draft.set_receiver_port(args.otlp_receiver_port)
        was_on, port = draft.receiver()
        on = was_on
        if args.otlp_receiver is not None:
            on = args.otlp_receiver == "on"
        if self.asks and (args.otlp_receiver is None or on and not was_on):
            say()
            say("Receiver\nPrograms on this computer can send their own OpenTelemetry data to stintd, at "
                f"http://127.0.0.1:{port}. Only agents whose files stintd cannot read, and scripts, need this.")
        if self.asks and args.otlp_receiver is None:
            on = self.confirm("Turn on the receiver?" if not was_on else "Keep the receiver on?", was_on)
        if on == was_on:
            return
        try:
            draft.set_receiver(on)
        except ValueError as error:
            if args.otlp_receiver is not None:
                raise
            say(f"The receiver stays off: {error}.")
            return
        if on and self.asks:
            self.receiver_token()

    def gemini_cli(self):
        """Have Gemini CLI write down the calls that its session files do not have. Only a yes changes its settings."""
        counted = gemini_telemetry.counted(self.draft)
        self.find_gemini(counted)
        # If nothing reads the file, nothing keeps it small either.
        wanted = self.ask_gemini() if counted else False
        for settings in self.gemini:
            if wanted:
                settings.turn_on()
            elif wanted is not None and settings.is_on:
                settings.turn_off()

    def find_gemini(self, counted):
        """Read the settings of Gemini CLI, if it is here."""
        given, config = self.args.gemini_telemetry, self.draft.load()
        folders = [path for _, path in resolved_directories("gemini-cli", config) if folder_problem(path) is None]
        try:
            if given is None:
                # The Antigravity apps keep their files in the same folder.
                folders = [path for path in folders if (path / gemini_cli.STORE).is_dir() or any(
                    (path / name).exists() for name in (gemini_telemetry.FILE, gemini_telemetry.BACKUP))]
            self.gemini = [gemini_telemetry.GeminiSettings(path) for path in dict.fromkeys(folders)]
        except (OSError, ValueError) as error:
            if given is not None:
                raise
            if self.asks and counted:
                say(f"\nGemini CLI\n{error}. {cli.RECEIVER_HELP}#gemini-cli says how to do it by hand.")
            return
        if given != "on":
            return
        if not config.sources["gemini-cli"].enabled:
            raise ValueError("--gemini-telemetry on needs the source gemini-cli, which is disabled")
        if not counted:
            raise ValueError("--gemini-telemetry on is for an agent that is counted from its files. "
                             "`stintd config input unset gemini-cli` goes back to them")
        if not self.gemini:
            raise ValueError("--gemini-telemetry on needs Gemini CLI, and its folder was not found")

    def ask_gemini(self):
        """Whether Gemini CLI may write its telemetry for stintd. None leaves it as it is."""
        given, was_on = self.args.gemini_telemetry, any(settings.is_on for settings in self.gemini)
        if not self.gemini or given is None and not self.asks:
            return None
        if given == "off":
            return False
        self.explain_gemini()
        others = []
        for settings in self.gemini:
            if settings.sends_to(self.draft.receiver()[1]):
                say("Gemini CLI now sends its telemetry to stintd's receiver. The file takes its place.")
            elif other := settings.elsewhere():
                others.append(other)
                say(f"Gemini CLI now sends its telemetry to {other}. That would stop.")
        if given == "on":
            return True
        if was_on:
            return self.confirm("Keep the telemetry of Gemini CLI for stintd on?", True)
        return self.confirm("Turn on the telemetry of Gemini CLI for stintd?", not others)

    def explain_gemini(self):
        """Why the telemetry is needed, everything that a yes changes, and how to undo it."""
        say("\nGemini CLI\n"
            "Why: Gemini CLI's session files leave out its helper calls: web search and fetch, routing, compression, and "
            "summaries. Without its telemetry, the tokens and costs of those calls are missing. With it, stintd adds only "
            "those calls, so nothing is counted twice.\n"
            "What changes:")
        for settings in self.gemini:
            say(f"  {settings.path} is edited. In its telemetry block:")
            say(f"    enabled true, target local, outfile {settings.outfile}")
            if settings.logs_prompts:
                say("    logPrompts stays on, as you set it, so the file will have your prompts")
            else:
                say("    logPrompts false, so prompts are not logged")
            if gemini_telemetry.REMOVED in settings.block:
                say(f"    removed: {gemini_telemetry.REMOVED}")
            if settings.saved is not None or not settings.is_on:
                say(f"  {settings.backup} keeps the file as it was")
            say(f"  Gemini CLI writes its telemetry to {settings.telemetry}, and sends it nowhere")
        say("    Only you can read it. It also has Gemini CLI's command line, with the prompt of `gemini -p`, and its system "
            "instructions. stintd keeps none of that\n"
            "    stintd empties it after reading it. While stintd does not run, the file grows, and Gemini CLI works as usual\n"
            f"Undo: {gemini_telemetry.undo_command(self.draft)}")

    def gemini_state(self):
        """What becomes of the telemetry of Gemini CLI, for the summary."""
        for settings in self.gemini:
            if settings.changed:
                say(f"  {'gemini-cli':<12}  telemetry for stintd {'on' if settings.will_be_on else 'off'}, in {settings.path}")

    def save(self):
        """Write everything that changed, or nothing."""
        done = []
        try:
            for settings in self.gemini:
                if settings.changed:
                    done.append(settings)
                    settings.save()
            self.draft.save()
        except BaseException:
            try:
                for settings in done:
                    settings.revert()
            except OSError as error:
                raise ValueError(f"saving failed, and {settings.path} could not be put back: {error.strerror}. The file as it "
                                 f"was may be in {settings.backup}") from None
            raise
        if self.draft.changed():
            say(f"Saved in {self.draft.directory}.")
        for settings in done:
            say(f"Changed {settings.path}. Gemini CLI reads it when it starts.")
        if names := done and gemini_telemetry.variables():
            say(f"These variables are set, and Gemini CLI prefers them to its settings: {', '.join(names)}")

    def receiver_token(self):
        """Offer a token while the receiver is new, because no program has to change for it yet."""
        if self.draft.receiver_token():
            say("Programs must send the token that is already saved. "
                "`stintd config otlp-receiver token set` makes a new one.")
            return
        say("Without a token, every user of this computer could send made-up usage. "
            "With one, each program needs one more setting.")
        if self.confirm("Create a token?", True):
            self.token = new_receiver_token()
            self.draft.set_receiver_token(self.token)

    def show_token(self):
        """The only time it is shown, so not before it is saved."""
        if self.token:
            say(f"\nThe token for the receiver, shown only now:\n  {self.token}\n"
                f"Programs must send it with every request. {cli.RECEIVER_HELP}#a-token says how.")

    def exported(self, option, question, options, private, current, save, moved, destination):
        """Choose one privacy mode. More data, or a new destination for it, must be agreed to."""
        given, names = getattr(self.args, option), list(options)
        label = option.replace("_", "-")
        mode = given
        if mode is None:
            mode = self.choose(question, options, current) if self.asks else current
        if mode != private and (moved or names.index(mode) > names.index(current)):
            if not self.asks and given is None:
                raise ValueError(f"{label} is {mode}, and would now be {destination}. "
                                 f"Add {flag(option)} {mode} to agree, or {flag(option)} {private}")
            say(f"{label} {mode} ({options[mode]}) will be {destination}.")
            if option == "content":
                say("Secrets are masked, but masking is never perfect.")
            if self.asks and not self.confirm(f"Turn on {label} {mode}?", False):
                mode = private if moved else current
                say(f"{label} is {mode}.")
        if mode != current:
            save(mode)

    # Results

    def summary(self):
        draft, config = self.draft, self.draft.load()
        say()
        say("Settings")
        for signal in SIGNALS:
            backend = config.backends[signal]
            if backend is None:
                say(f"  {signal:<12}  not sent")
                continue
            extra = [backend.encoding]
            if backend.compression != "none":
                extra.append(backend.compression)
            if backend.ca_file:
                extra.append(f"CA file {backend.ca_file}")
            if backend.authorization:
                extra.append("with a login")
            if backend.headers:
                extra.append(f"headers {', '.join(name for name, _ in backend.headers)}")
            say(f"  {signal:<12}  {address(backend.url)} ({', '.join(extra)})")
        say(f"  {'content':<12}  {config.content}")
        say(f"  {'project-path':<12}  {config.project_path}")
        if config.otlp_receiver:
            token = "with a token" if config.otlp_receiver_token else "without a token"
            say(f"  {'receiver':<12}  http://127.0.0.1:{config.otlp_receiver_port} ({token})")
        self.gemini_state()
        off = [source_id for source_id in source_ids() if not config.sources[source_id].enabled]
        if off:
            say(f"  {'disabled':<12}  {', '.join(off)}")
        for signal in SIGNALS:
            for note in unused_secrets(draft, signal):
                say(f"  {note}")

    def service(self):
        if doctor.is_running(state_dir()):
            say("The service is already running. It notices changed settings by itself.")
            return
        manager = platforms.service_manager()
        if manager.installed():
            say("The service is already installed, but it is not running. "
                f"See why with `{manager.log_hint()}`.")
            return
        if not self.args.install_service:
            if not self.asks:
                say("The service is not installed. Start it with `stintd service install`.")
                return
            if not self.confirm("Install the background service, and start it now and at every login?", True):
                say("Start it later with `stintd service install`, or use `stintd run`.")
                return
        try:
            if not manager.available():
                raise RuntimeError(f"{manager.name} is not available, so use `stintd run` instead")
            try:
                message = manager.install()
            except (OSError, RuntimeError, ValueError):
                manager.forget_failed_install()
                raise
            say(message)
        except (OSError, RuntimeError, ValueError) as error:
            say(f"The service was not started: {error}\nThe settings are saved. "
                "`stintd run` does the same work in the foreground.")


def one_of(names):
    def check(text):
        if text not in names:
            raise ValueError(f"answer {' or '.join(names)}")
        return text

    return check


def check_user(text):
    if not text or ":" in text:
        raise ValueError("a user name is needed, without a colon")
    return text


def unused_secrets(draft, signal):
    """Say what happens to a login or headers saved for a server that is not used now."""
    url = draft.url(signal)
    here = server(url) if url else None
    notes = []
    for file, key, headers in ((CREDENTIALS, signal, "headers"), (SETTINGS, f"{signal}_headers", "values")):
        saved, new = draft.before[file].get(key), draft.now[file].get(key)
        if not isinstance(saved, dict) or saved.get("server") == here:
            continue
        names = ["the login"] if saved.get("authorization") else []
        names += [f"header {name}" for name in sorted(saved.get(headers) or {})]
        if not names:
            continue
        what = f"{signal}: {', '.join(names)} for {saved.get('server')}"
        if not (isinstance(new, dict) and new.get("server") == saved.get("server")):
            notes.append(f"{what} will be forgotten, because a new secret replaces it.")
        else:
            notes.append(f"{what} stays saved. It is used only with that server.")
    return notes


def refuse_unused(args, mode, preset):
    """An option that the chosen backend ignores is a mistake, so do not drop it silently.

    A mode or preset of None is not chosen yet. Then only refuse what no choice could use.
    """
    needs = {"region": "--preset grafana-cloud", "instance_id": "--preset grafana-cloud"}
    needs |= {f"{signal}_{option}": "--preset custom" for signal in SIGNALS for option in OPTIONS}
    given = {name: needed for name, needed in needs.items() if getattr(args, name) is not None}
    if args.preset is not None and mode == "local":
        raise ValueError("--preset needs --mode otlp")
    for name, needed in given.items():
        if mode == "local" or (preset is not None and needed != f"--preset {preset}"):
            raise ValueError(f"{flag(name)} is only for {needed}")
    if args.clear_backend and (mode == "otlp" or args.preset is not None or given):
        raise ValueError("--clear-backend is only for --mode local, without options for a backend")
    if len(set(given.values())) > 1:
        raise ValueError(f"{flag(next(iter(given)))} and {flag(list(given)[-1])} are for different presets")
    without = [signal for signal in SIGNALS if getattr(args, f"{signal}_url") in ("", "none")]
    for signal in without:
        for option in OPTIONS[1:]:
            if f"{signal}_{option}" in given:
                raise ValueError(f"{flag(f'{signal}_{option}')} needs a {signal} address")
    if len(without) == len(SIGNALS):
        raise ValueError("custom needs at least one address, or use --mode local")


def check():
    """Run the checks of `stintd doctor`, and return the names of those that failed."""
    checks = doctor.examine(None, Settings(), state_dir(), platforms.service_manager().installed(), time.time_ns())
    say(doctor.to_text(checks))
    # A source with two folders has two checks of the same name.
    return list(dict.fromkeys(found.name for found in checks if found.status == "fail"))


def prepare(args):
    """Collect the answers and save them. Return the wizard, or None if the user said no."""
    # Before any question, and before a secret is read.
    refuse_unused(args, args.mode, args.preset)
    draft = Draft()
    draft.load()
    wizard = Wizard(args, draft)
    wizard.sources()
    if wizard.asks:
        say()
    wizard.backend()
    wizard.privacy()
    wizard.receiver()
    wizard.gemini_cli()
    problem = wizard.conflict()
    if problem:
        raise ValueError(problem)
    wizard.summary()
    if not draft.changed() and not any(settings.changed for settings in wizard.gemini):
        say("Nothing to change.")
    elif wizard.asks and not wizard.confirm("Save these settings?", True):
        return None
    else:
        wizard.save()
        wizard.show_token()
    return wizard


def run(args):
    try:
        # Before anything else is said about how to run this, because without one it never works.
        platforms.service_manager()
    except platforms.Unsupported as error:
        print(f"stintd: {cli.printable(str(error))}\nstintd: nothing was changed", file=sys.stderr)
        return 1
    if not args.non_interactive and not sys.stdin.isatty():
        print("stintd: setup asks questions, and stdin is not a terminal. Use --non-interactive with --mode.",
              file=sys.stderr)
        return 2
    try:
        wizard = prepare(args)
    except (EOFError, KeyboardInterrupt):
        wizard = None
        print()
    except (OSError, ValueError) as error:
        print(f"stintd: {cli.printable(str(error))}\nstintd: nothing was changed", file=sys.stderr)
        return 1
    if wizard is None:
        print("stintd: setup was cancelled, and nothing was changed", file=sys.stderr)
        return 1
    try:
        say()
        failed = check()
        say()
        wizard.service()
    except (EOFError, KeyboardInterrupt):
        print("\nstintd: stopped. The settings are saved, but setup did not finish.", file=sys.stderr)
        return 1
    if failed:
        print(f"stintd: the settings are saved, but these checks failed: {', '.join(failed)}. "
              "Run `stintd doctor` after fixing them.", file=sys.stderr)
        return 1
    say("Setup is complete. Check it at any time with `stintd doctor`.")
    return 0
