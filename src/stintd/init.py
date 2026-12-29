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
from pathlib import Path
from urllib.parse import urlsplit

from stintd import cli, doctor, systemd
from stintd.events import CONTENT_MODES, DEFAULT_CONTENT
from stintd.otlp import DEFAULT_PROJECT, PROJECT_MODES
from stintd.sender import check_url
from stintd.settings import (
    COMPRESSIONS, CREDENTIALS, ENCODINGS, SETTINGS, SIGNALS, SOURCE_IDS, Settings, _load, _save, basic,
    check_ca_file, check_header_name, check_signal, server,
)
from stintd.sources import folder_problem, open_sources, resolved_directories
from stintd.sync import state_dir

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

    def changed(self):
        return [name for name in (CREDENTIALS, SETTINGS) if self.now[name] != self.before[name]]

    def save(self):
        """Write the files that changed: all of them, or none."""
        changed = self.changed()
        if not changed:
            return
        for name, data in self.before.items():
            if _load(self.directory / name) != data:
                raise ValueError(f"{name} was changed by something else during the setup, so run it again")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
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
            if name not in SOURCE_IDS:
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
        width = max(map(len, SOURCE_IDS))
        for source_id in SOURCE_IDS:
            state = "on" if config.sources[source_id].enabled else "disabled"
            for _, path in resolved_directories(source_id, config):
                say(f"  {source_id:<{width}}  {state:<8}  {path} ({folder_problem(path) or 'found'})")

    def backend(self):
        """Choose where to send, and return the options that this choice can use."""
        args, draft = self.args, self.draft
        configured = [url for url in self.old_urls.values() if url]
        mode = args.mode
        if mode is None:
            if not self.asks:
                raise ValueError("--non-interactive needs --mode local or --mode otlp")
            mode = self.choose("Where should the data go?", {
                "local": "keep it on this computer", "otlp": "send it to a backend you choose",
            }, "otlp" if configured else "local")
        if mode == "local":
            if configured:
                where = " and ".join(dict.fromkeys(map(address, configured)))
                if not args.clear_backend:
                    if not self.asks:
                        raise ValueError(f"stintd now sends to {where}. Add --clear-backend to remove that")
                    if not self.confirm(f"stintd now sends to {where}. Remove that and stop sending?", False):
                        say("The backend is kept, and stintd will still send to it.")
                        return set()
                for signal in SIGNALS:
                    if draft.url(signal):
                        draft.set_url(signal, None)
            return {"clear_backend"}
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
        if preset == "keep":
            return set()
        if preset == "custom":
            self.custom()
            return {f"{signal}_{option}" for signal in SIGNALS for option in OPTIONS}
        if preset == "grafana-cloud":
            region = self.region()
            urls = {signal: GRAFANA.format(region=region, signal=signal) for signal in SIGNALS}
        else:
            urls = URLS[preset]
        for signal in SIGNALS:
            self.set_backend(signal, urls[signal], *FORMATS[preset], None)
        if preset == "grafana-cloud":
            self.grafana_login()
            return {"region", "instance_id"}
        return set()

    def set_backend(self, signal, url, encoding, compression, ca_file):
        """Change only what differs, so that equal answers change nothing."""
        draft = self.draft
        for current, new, default, save in (
            (draft.url(signal), url, None, draft.set_url),
            (draft.encoding(signal), encoding, "json", draft.set_encoding),
            (draft.compression(signal), compression, "none", draft.set_compression),
            (draft.ca_file(signal), ca_file, None, draft.set_ca_file),
        ):
            if new != current:
                save(signal, None if new == default else new)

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
        user, kept = self.args.instance_id, None not in saved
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
                if kept and all(login.startswith("Basic ") and self.user_of(login) == user for login in saved):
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
                    draft.set_url(signal, None)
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
        if not self.asks or url.startswith("http://"):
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
                keep = {"keep": "the saved login"} if backend.authorization else {"none": "no login"}
                kind = self.choose(f"How does stintd log in to {address(backend.url)}?", {
                    **keep, "token": "a bearer token", "password": "a user name and password",
                }, next(iter(keep)))
                if kind in ("token", "password"):
                    self.warn_plain(backend.url)
                    if kind == "password":
                        user = self.ask("User name", check=check_user)
                        login = basic(user, self.secret("Password: "))
                    else:
                        login = f"Bearer {self.secret('Token: ')}"
                    # A mistake here, such as a token with an accent, ends the setup with nothing written.
                    self.draft.set_authorization(signal, login)
                    used = (here, login)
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
        off = [source_id for source_id in SOURCE_IDS if not config.sources[source_id].enabled]
        if off:
            say(f"  {'disabled':<12}  {', '.join(off)}")
        for signal in SIGNALS:
            for note in unused_secrets(draft, signal):
                say(f"  {note}")

    def service(self):
        if doctor.is_running(state_dir()):
            say("The service is already running. It notices changed settings by itself.")
            return
        if systemd.unit_path().exists():
            say("The service is already installed, but it is not running. "
                "See why with `journalctl --user -u stintd`.")
            return
        if not self.args.install_service:
            if not self.asks:
                say("The service is not installed. Start it with `stintd service install`.")
                return
            if not self.confirm("Install the background service, and start it now and at every login?", True):
                say("Start it later with `stintd service install`, or use `stintd run`.")
                return
        try:
            if shutil.which("systemctl") is None:
                raise RuntimeError("systemd is not available, so use `stintd run` instead")
            say(systemd.install())
        except (OSError, RuntimeError, ValueError) as error:
            forget_failed_install()
            say(f"The service was not started: {error}\nThe settings are saved. "
                "`stintd run` does the same work in the foreground.")


def forget_failed_install():
    """Remove the unit file of an install that systemd never enabled, or it would look installed."""
    path = systemd.unit_path()
    if not os.path.lexists(path.parent / "default.target.wants" / path.name):
        path.unlink(missing_ok=True)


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
    old, new = draft.before[CREDENTIALS].get(signal), draft.now[CREDENTIALS].get(signal)
    public = draft.now[SETTINGS].get(f"{signal}_headers")
    notes = []
    for saved, headers in ((old, "headers"), (public, "values")):
        if not isinstance(saved, dict) or saved.get("server") == here:
            continue
        names = ["the login"] if saved.get("authorization") else []
        names += [f"header {name}" for name in sorted(saved.get(headers) or {})]
        if not names:
            continue
        what = f"{signal}: {', '.join(names)} for {saved.get('server')}"
        if saved is old and not (isinstance(new, dict) and new.get("server") == saved.get("server")):
            notes.append(f"{what} will be forgotten, because a new secret replaces it.")
        else:
            notes.append(f"{what} stays saved. It is used only with that server.")
    return notes


def refuse_unused(args, used):
    """An option that the chosen backend ignores is a mistake, so do not drop it silently."""
    names = ["region", "instance_id", "clear_backend"]
    names += [f"{signal}_{option}" for signal in SIGNALS for option in OPTIONS]
    if args.preset is not None and args.mode == "local":
        raise ValueError("--preset needs --mode otlp")
    for name in names:
        if name not in used and getattr(args, name) not in (None, False):
            needed = {"region": "--preset grafana-cloud", "instance_id": "--preset grafana-cloud",
                      "clear_backend": "--mode local"}.get(name, "--preset custom")
            raise ValueError(f"{flag(name)} is only for {needed}")


def check():
    """Run the checks of `stintd doctor`, and return the names of those that failed."""
    checks = doctor.examine(None, Settings(), state_dir(), systemd.unit_path().exists(), time.time_ns())
    say(doctor.to_text(checks))
    return [found.name for found in checks if found.status == "fail"]


def prepare(args):
    """Collect the answers and save them. Return the wizard, or None if the user said no."""
    draft = Draft()
    draft.load()
    wizard = Wizard(args, draft)
    wizard.sources()
    if wizard.asks:
        say()
    refuse_unused(args, wizard.backend())
    wizard.privacy()
    problem = wizard.conflict()
    if problem:
        raise ValueError(problem)
    wizard.summary()
    if not draft.changed():
        say("Nothing to change.")
    elif wizard.asks and not wizard.confirm("Save these settings?", True):
        return None
    else:
        draft.save()
        say(f"Saved in {draft.directory}.")
    return wizard


def run(args):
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
