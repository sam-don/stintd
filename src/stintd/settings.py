"""Where to send data. Passwords are kept in a file of their own."""

import base64
import fcntl
import functools
import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import urlsplit

from stintd.events import CONTENT_MODES, DEFAULT_CONTENT
from stintd.inputs import check as check_input
from stintd.mask import _SECRET_FIELD, mask
from stintd.otlp import DEFAULT_PROJECT, PROJECT_MODES
from stintd.registry import source_ids
from stintd.sender import authorization_secrets, check_url
from stintd.session import ALIASES
from stintd.source import home_dir

SIGNALS = ("traces", "metrics")
SETTINGS = "config.json"
CREDENTIALS = "credentials.json"
PRICES = "prices.json"
# Not "lock", which the service holds in the state folder. Both can be the same folder.
LOCK = ".settings.lock"
SOURCE_KEYS = {"enabled", "directories"}
# 4317 and 4318 are what an OpenTelemetry Collector on the same computer uses.
DEFAULT_RECEIVER_PORT = 4319
# Under this name in credentials.json. Only a hash is saved, because nothing needs the token itself.
RECEIVER_LOGIN = "otlp_receiver"
# These characters mean the same in a header, in a shell, and percent-encoded.
_RECEIVER_TOKEN = re.compile(r"[A-Za-z0-9._~-]{16,512}")
_RECEIVER_HASH = re.compile(r"[0-9a-f]{64}")
KNOWN_TOP = {
    "content", "host_name", "inputs", "metrics_url", "otlp_receiver", "otlp_receiver_port",
    "project_path", "resource_attributes", "sources", "traces_url",
    *(f"{signal}_{option}" for signal in SIGNALS
      for option in ("encoding", "compression", "ca_file", "headers")),
}
ATTRIBUTE_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,127}")
PROTECTED_KEYS = {
    "host.name", "agent", "client", "host", "model", "orchestrator", "type", "origin", "outcome", "job", "instance",
    "le",
}
PROTECTED_PREFIXES = ("service.", "stintd.", "gen_ai.", "telemetry.")
MAX_ATTRIBUTES = 16
ENCODINGS = ("json", "protobuf")
COMPRESSIONS = ("none", "gzip")
# HTTP token characters, RFC 9110.
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,128}")
_RESERVED = {
    "authorization", "host", "content-type", "content-encoding", "content-length",
    "transfer-encoding", "accept", "accept-encoding", "connection", "keep-alive",
    "te", "trailer", "upgrade", "expect", "user-agent",
}
_NEVER_PUBLIC = {"cookie", "x-honeycomb-team", "signoz-ingestion-key"}
MAX_HEADERS = 32
MAX_HEADER_VALUE = 8192


def settings_dir(environ=os.environ):
    return Path(environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "stintd"


def file_stamp(path):
    """Identity of a settings file. An unreadable file is a change, not a crash."""
    try:
        info = Path(path).stat()
    except OSError as error:
        return ("error", error.errno)
    return (info.st_ino, info.st_size, info.st_mtime_ns)


def settings_stamp(directory):
    """Stamp config, credentials, and prices. Take this before loading."""
    directory = Path(directory)
    return tuple(file_stamp(directory / name) for name in (SETTINGS, CREDENTIALS, PRICES))


@dataclass(frozen=True)
class Backend:
    url: str
    # The whole Authorization header. Left out of repr so it cannot reach a log.
    authorization: str | None = field(default=None, repr=False)
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    secrets: tuple[str, ...] = field(default=(), repr=False)
    encoding: str = "json"
    compression: str = "none"
    ca_file: str | None = None


@dataclass(frozen=True)
class SourceConfig:
    enabled: bool = True
    directories: tuple[str, ...] = ("default",)


@dataclass(frozen=True)
class Config:
    backends: dict
    content: str
    project_path: str
    host: str
    attributes: dict
    sources: dict
    unknown_sources: dict
    prices: dict
    price_warnings: tuple = ()
    warnings: tuple = ()
    raw: dict = field(default_factory=dict, repr=False)
    otlp_receiver: bool = False
    otlp_receiver_port: int = DEFAULT_RECEIVER_PORT
    # {agent: input} for agents that do not use their default. See inputs.py.
    inputs: dict = field(default_factory=dict)
    # The hash of the token that senders need, or None.
    otlp_receiver_token: str | None = field(default=None, repr=False)

    @property
    def active_inputs(self):
        """What the user picked. Without the receiver only files can arrive, so every agent has its default."""
        return self.inputs if self.otlp_receiver else {}


def server(url):
    """The part of an address a password belongs to."""
    parts = urlsplit(url)
    port = parts.port or {"http": 80, "https": 443}[parts.scheme]
    return f"{parts.scheme}://{parts.hostname}:{port}"


def check_signal(signal, url):
    """Refuse the other signal's address. Its server would say yes and keep nothing."""
    for other in SIGNALS:
        if other != signal and urlsplit(url).path.rstrip("/").endswith(f"/v1/{other}"):
            raise ValueError(f"the {signal} address is one for {other}")
    return url


def check_content(mode):
    if not isinstance(mode, str) or mode not in CONTENT_MODES:
        raise ValueError(f"content must be one of {', '.join(CONTENT_MODES)}")
    return mode


def check_project_path(mode):
    if not isinstance(mode, str) or mode not in PROJECT_MODES:
        raise ValueError(f"project-path must be one of {', '.join(PROJECT_MODES)}")
    return mode


def check_receiver(value):
    if not isinstance(value, bool):
        raise ValueError("otlp_receiver must be true or false")
    return value


def check_receiver_port(value):
    if type(value) is not int or not 1024 <= value <= 65535:
        raise ValueError("otlp-receiver-port must be a number from 1024 to 65535")
    return value


def new_receiver_token():
    """A token for the OTLP receiver. mask.py knows it by its first letters."""
    return f"stintd_otlp_{token_urlsafe(32)}"


def receiver_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _receiver_token(credentials):
    """The saved hash, or None. A damaged one is an error, because None would let everyone in."""
    if RECEIVER_LOGIN not in credentials:
        return None
    saved = credentials[RECEIVER_LOGIN]
    found = saved.get("token_sha256") if isinstance(saved, dict) else None
    if not isinstance(found, str) or not _RECEIVER_HASH.fullmatch(found):
        raise ValueError("the saved token of the OTLP receiver is not valid. "
                         "Replace it with `stintd config otlp-receiver token set`")
    return found


def check_inputs(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("inputs must be an object")
    found = {agent: check_input(agent, name) for agent, name in value.items()}
    # What the user said about the name that stintd uses counts more than an older one.
    return {**{ALIASES.get(agent, agent): name for agent, name in found.items()},
            **{agent: name for agent, name in found.items() if agent not in ALIASES}}


def check_loop(backends, port):
    """Refuse to send to the receiver itself."""
    for signal, backend in backends.items():
        if backend is None:
            continue
        parts = urlsplit(backend.url)
        if parts.port == port and is_loopback(parts.hostname):
            raise ValueError(f"the {signal} address is stintd's own OTLP receiver")


def is_loopback(host):
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    return (getattr(address, "ipv4_mapped", None) or address).is_loopback


def check_encoding(value):
    if value not in ENCODINGS:
        raise ValueError(f"encoding must be one of {', '.join(ENCODINGS)}")
    return value


def check_compression(value):
    if value not in COMPRESSIONS:
        raise ValueError(f"compression must be one of {', '.join(COMPRESSIONS)}")
    return value


def check_header_name(name):
    if not isinstance(name, str) or not _HEADER_NAME.fullmatch(name):
        raise ValueError("a header name must be 1 to 128 HTTP token characters")
    lowered = name.lower()
    if lowered in _RESERVED or lowered.startswith("proxy-"):
        raise ValueError(f"{lowered} cannot be set as a custom header")
    return lowered


def check_header_value(name, value):
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_HEADER_VALUE:
        raise ValueError(f"{name} must be 1 to {MAX_HEADER_VALUE} characters")
    if value != value.strip() or not value.isascii() or not value.isprintable():
        raise ValueError(f"{name} must be plain text on one line, without outer spaces")
    return value


def never_public(name):
    lowered = name.lower()
    return lowered in _NEVER_PUBLIC or _SECRET_FIELD.fullmatch(lowered) is not None


def check_ca_file(path):
    """Refuse a missing file, a private key, or certificates that cannot be loaded."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise ValueError(f"cannot read the CA file: {error.strerror}") from None
    if "PRIVATE KEY" in text:
        raise ValueError("the CA file must not contain a private key")
    try:
        ssl.create_default_context(cafile=str(path))
    except (OSError, ssl.SSLError):
        raise ValueError("the CA file does not hold usable certificates") from None
    return str(path)


def basic(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _no_duplicates(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"duplicate key {key!r}")
        data[key] = value
    return data


def _reject_constant(name):
    raise ValueError(f"{name} is not allowed")


def loads(text, path="JSON"):
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except RecursionError:
        raise ValueError(f"{path} is nested too deeply") from None
    except ValueError as error:
        raise ValueError(f"{path} is not valid JSON: {error}") from None
    return data


def expanded_directory(entry, environ=os.environ):
    """The path a saved directory entry names, keeping `default` as it is."""
    if entry == "default":
        return entry
    home = home_dir(environ)
    if entry == "~":
        return str(home)
    if entry.startswith("~/"):
        return str(home / entry[2:])
    return str(Path(entry))


def same_directory(left, right, environ=os.environ):
    return left == right or expanded_directory(left, environ) == expanded_directory(right, environ)


def _load(path):
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    data = loads(raw, path)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must hold a JSON object")
    return data


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # mkstemp makes a file only this user can read. Replacing the old one is atomic.
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    except BaseException:
        os.unlink(name)
        raise


@contextmanager
def only_writer(directory):
    """Wait until no other program changes the settings, and keep others waiting until this is done.

    Every change writes a whole file, so without this one of two changes at once would be lost.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(os.open(directory / LOCK, os.O_RDWR | os.O_CREAT, 0o600), "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _changes_a_file(method):
    """For a method of Settings that reads a file, changes it, and writes it back."""

    @functools.wraps(method)
    def locked(self, *args, **options):
        with self._alone():
            return method(self, *args, **options)

    return locked


def check_host_name(name):
    if not isinstance(name, str) or not name or name != name.strip():
        raise ValueError("host-name must be 1 to 255 printable characters, with no space at either end")
    if len(name) > 255 or not name.isprintable():
        raise ValueError("host-name must be 1 to 255 printable characters, with no space at either end")
    return name


def _prometheus_label(key):
    return key.replace(".", "_").replace("-", "_")


PROTECTED_LABELS = {_prometheus_label(key) for key in PROTECTED_KEYS}
PROTECTED_LABEL_PREFIXES = tuple(_prometheus_label(prefix) for prefix in PROTECTED_PREFIXES)


def _reserved_attribute(key):
    if key in PROTECTED_KEYS or key.startswith(PROTECTED_PREFIXES):
        return True
    label = _prometheus_label(key)
    return label in PROTECTED_LABELS or label.startswith(PROTECTED_LABEL_PREFIXES)


def check_attribute(key, value):
    if not isinstance(key, str) or not ATTRIBUTE_KEY.fullmatch(key):
        raise ValueError(f"resource attribute {key!r} is not a valid key")
    if _reserved_attribute(key):
        raise ValueError(f"resource attribute {key} is reserved")
    if not isinstance(value, str) or not value or len(value) > 255 or not value.isprintable():
        raise ValueError(f"resource attribute {key} must be 1 to 255 printable characters")
    if mask(value) != value:
        raise ValueError(f"resource attribute {key} looks like a secret")
    return value


def check_attributes(attributes):
    if attributes is None:
        return {}
    if not isinstance(attributes, dict):
        raise ValueError("resource_attributes must be an object")
    if len(attributes) > MAX_ATTRIBUTES:
        raise ValueError(f"at most {MAX_ATTRIBUTES} resource attributes")
    checked, labels = {}, {}
    for key, value in attributes.items():
        checked[key] = check_attribute(key, value)
        label = _prometheus_label(key)
        if label in labels:
            raise ValueError(f"resource attributes {labels[label]} and {key} become the same Prometheus label")
        labels[label] = key
    return checked


def check_directory(entry):
    if not isinstance(entry, str) or not entry:
        raise ValueError("each directory must be text")
    if entry == "default" or entry.startswith("/") or entry.startswith("~/") or entry == "~":
        return entry
    raise ValueError(f"directory {entry!r} must be \"default\", an absolute path, or start with ~/")


def check_source(source_id, value):
    if not isinstance(value, dict):
        raise ValueError(f"sources.{source_id} must be an object")
    unknown = set(value) - SOURCE_KEYS
    if unknown:
        extra = next(iter(sorted(unknown)))
        if extra == "options":
            raise ValueError(f"sources.{source_id}.options is reserved")
        raise ValueError(f"sources.{source_id} has unknown key {extra}")
    enabled = value.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"sources.{source_id}.enabled must be true or false")
    directories = value.get("directories", ["default"])
    if not isinstance(directories, list) or not directories:
        raise ValueError(f"sources.{source_id}.directories must not be empty; use enabled: false to stop reading")
    return SourceConfig(enabled, tuple(check_directory(entry) for entry in directories))


def default_host():
    return socket.gethostname()


def _backend(config, saved, signal, url):
    """The backend for one signal, from already-loaded settings and its saved credentials."""
    check_signal(signal, url)
    encoding = "json" if config.get(f"{signal}_encoding") is None else check_encoding(config.get(f"{signal}_encoding"))
    compression = "none" if config.get(f"{signal}_compression") is None else check_compression(config.get(f"{signal}_compression"))
    ca_file = config.get(f"{signal}_ca_file")
    if ca_file is not None and (not isinstance(ca_file, str) or not ca_file):
        raise ValueError(f"{signal}_ca_file must be a path")
    here = server(url)
    public_server, public = _public_block(config.get(f"{signal}_headers"), signal)
    if public_server != here:
        public = {}
    authorization, secret = None, {}
    secrets = []
    # Never give one server's password or headers to another.
    if isinstance(saved, dict) and saved.get("server") == here:
        if saved.get("authorization") is not None:
            authorization = _check_authorization(saved.get("authorization"), signal)
            secrets.extend(authorization_secrets(authorization))
        secret = _secret_headers(saved, signal)
        secrets.extend(secret.values())
    merged = {**public, **secret}
    if len(merged) > MAX_HEADERS:
        raise ValueError(f"at most {MAX_HEADERS} headers can be set for one signal")
    headers = tuple(sorted(merged.items()))
    return Backend(url, authorization, headers, tuple(secrets), encoding, compression, ca_file)


def parse_config(data, credentials, prices, price_warnings=()):
    """Validate already-loaded files and return one Config."""
    warnings = []
    for key in data:
        if key not in KNOWN_TOP:
            warnings.append(f"unknown setting {key}")
    content = DEFAULT_CONTENT if data.get("content") is None else check_content(data.get("content"))
    project_path = DEFAULT_PROJECT if data.get("project_path") is None else check_project_path(data.get("project_path"))
    host = default_host() if data.get("host_name") is None else check_host_name(data.get("host_name"))
    attributes = check_attributes(data.get("resource_attributes"))
    raw_sources = data.get("sources", {})
    if raw_sources is None:
        raw_sources = {}
    if not isinstance(raw_sources, dict):
        raise ValueError("sources must be an object")
    sources, unknown_sources = {}, {}
    for source_id, value in raw_sources.items():
        if source_id not in source_ids():
            warnings.append(f"unknown source {source_id}")
            unknown_sources[source_id] = value
            continue
        sources[source_id] = check_source(source_id, value)
    for source_id in source_ids():
        sources.setdefault(source_id, SourceConfig())
    backends = {}
    for signal in SIGNALS:
        url = data.get(f"{signal}_url")
        if url is None:
            backends[signal] = None
            continue
        if not isinstance(url, str):
            raise ValueError(f"{signal}_url must be text")
        url = check_signal(signal, check_url(url))
        backends[signal] = _backend(data, credentials.get(signal), signal, url)
    receiver = data.get("otlp_receiver") is not None and check_receiver(data.get("otlp_receiver"))
    port = DEFAULT_RECEIVER_PORT
    if data.get("otlp_receiver_port") is not None:
        port = check_receiver_port(data.get("otlp_receiver_port"))
    if receiver:
        check_loop(backends, port)
    return Config(
        backends, content, project_path, host, attributes, sources, unknown_sources, prices,
        tuple(price_warnings), tuple(warnings), data, receiver, port, check_inputs(data.get("inputs")),
        _receiver_token(credentials),
    )


def _headers_map(raw, where):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be an object")
    found = {}
    for name, value in raw.items():
        checked = check_header_name(name)
        found[checked] = check_header_value(checked, value)
    if len(found) > MAX_HEADERS:
        raise ValueError(f"at most {MAX_HEADERS} headers can be set for one signal")
    return found


def _public_block(raw, signal):
    if raw is None:
        return None, {}
    if not isinstance(raw, dict):
        raise ValueError(f"{signal}_headers must be an object")
    server_id = raw.get("server")
    if server_id is not None and not isinstance(server_id, str):
        raise ValueError(f"{signal}_headers.server must be text")
    values = _headers_map(raw.get("values"), f"{signal}_headers")
    for name in values:
        if never_public(name):
            raise ValueError(f"{name} cannot be a public header")
    return server_id, values


def _secret_headers(saved, signal):
    if not isinstance(saved, dict):
        return {}
    return _headers_map(saved.get("headers"), f"{signal} headers")


def _check_authorization(authorization, signal):
    if not isinstance(authorization, str) or not authorization.isascii() or not authorization.isprintable():
        raise ValueError(f"the saved {signal} password is not valid")
    return authorization


def _forgotten(saved, public=False):
    bits = []
    if isinstance(saved, dict) and saved.get("authorization"):
        bits.append("password")
    if isinstance(saved, dict) and saved.get("headers"):
        bits.append("headers")
    if public:
        bits.append("public headers")
    if not bits:
        return None
    return f"Forgot the saved {' and '.join(bits)} for another server."


def _entry(data, signal, here):
    saved = data.get(signal)
    if isinstance(saved, dict) and saved.get("server") == here:
        return dict(saved), None
    return {"server": here}, _forgotten(saved) if saved else None


def _clean_entry(entry):
    if not entry.get("authorization"):
        entry.pop("authorization", None)
    if not entry.get("headers"):
        entry.pop("headers", None)
    return entry


class Settings:
    def __init__(self, directory=None):
        self.directory = directory or settings_dir()
        self._is_alone = False

    @contextmanager
    def _alone(self):
        """Hold the lock. One method that changes the settings may call another."""
        if self._is_alone:
            yield
            return
        with only_writer(self.directory):
            self._is_alone = True
            try:
                yield
            finally:
                self._is_alone = False

    def _read(self, name):
        return _load(self.directory / name)

    def _write(self, name, data):
        _save(self.directory / name, data)

    def load(self):
        """Read settings, credentials and prices once, and return one validated snapshot."""
        from stintd.pricing import load_user

        data = self._read(SETTINGS)
        credentials = self._read(CREDENTIALS)
        prices, price_warnings = load_user(self.directory)
        return parse_config(data, credentials, prices, price_warnings)

    def url(self, signal):
        url = self._read(SETTINGS).get(f"{signal}_url")
        if url is None:
            return None
        if not isinstance(url, str):
            raise ValueError(f"{signal}_url must be text")
        return check_url(url)

    @_changes_a_file
    def set_url(self, signal, url):
        data = self._read(SETTINGS)
        data.pop(f"{signal}_url", None)
        if url is not None:
            data[f"{signal}_url"] = check_signal(signal, check_url(url))
            on, port = self.receiver()
            if on:
                check_loop({signal: Backend(data[f"{signal}_url"])}, port)
        self._write(SETTINGS, data)

    def content(self):
        mode = self._read(SETTINGS).get("content")
        return DEFAULT_CONTENT if mode is None else check_content(mode)

    @_changes_a_file
    def set_content(self, mode):
        data = self._read(SETTINGS)
        data.pop("content", None)
        if mode is not None:
            data["content"] = check_content(mode)
        self._write(SETTINGS, data)

    def project_path(self):
        mode = self._read(SETTINGS).get("project_path")
        return DEFAULT_PROJECT if mode is None else check_project_path(mode)

    @_changes_a_file
    def set_project_path(self, mode):
        data = self._read(SETTINGS)
        data.pop("project_path", None)
        if mode is not None:
            data["project_path"] = check_project_path(mode)
        self._write(SETTINGS, data)

    def receiver(self):
        """(whether the OTLP receiver is on, its port)"""
        data = self._read(SETTINGS)
        on, port = data.get("otlp_receiver"), data.get("otlp_receiver_port")
        return (
            False if on is None else check_receiver(on),
            DEFAULT_RECEIVER_PORT if port is None else check_receiver_port(port),
        )

    @_changes_a_file
    def _set_receiver(self, key, value):
        data = self._read(SETTINGS)
        data.pop(key, None)
        if value is not None:
            data[key] = value
        # Checks it together with the addresses to send to.
        parse_config(data, {}, {})
        if data.get("otlp_receiver"):
            # The service would refuse the settings.
            self.receiver_token()
        self._write(SETTINGS, data)

    def set_receiver(self, on):
        """Turn the OTLP receiver on or off. None is off, the default."""
        self._set_receiver("otlp_receiver", check_receiver(on) if on else None)

    def set_receiver_port(self, port):
        self._set_receiver("otlp_receiver_port", None if port is None else check_receiver_port(port))

    def receiver_token(self):
        """The hash of the token that the OTLP receiver asks for, or None."""
        return _receiver_token(self._read(CREDENTIALS))

    @_changes_a_file
    def set_receiver_token(self, token):
        """Let only programs with this token send. None lets every program on this computer send."""
        data = self._read(CREDENTIALS)
        data.pop(RECEIVER_LOGIN, None)
        if token is not None:
            if not _RECEIVER_TOKEN.fullmatch(token):
                raise ValueError("the token must be 16 to 512 letters, digits, or any of . _ ~ -")
            data[RECEIVER_LOGIN] = {"token_sha256": receiver_hash(token)}
        self._write(CREDENTIALS, data)

    def inputs(self):
        return check_inputs(self._read(SETTINGS).get("inputs"))

    @_changes_a_file
    def set_input(self, agent, name):
        """Choose where an agent is counted from. None goes back to its default."""
        data = self._read(SETTINGS)
        agent, inputs = ALIASES.get(agent, agent), check_inputs(data.pop("inputs", None))
        inputs.pop(agent, None)
        if name is not None:
            inputs[agent] = check_input(agent, name)
        if inputs:
            data["inputs"] = inputs
        self._write(SETTINGS, data)

    def host_name(self):
        name = self._read(SETTINGS).get("host_name")
        return default_host() if name is None else check_host_name(name)

    @_changes_a_file
    def set_host_name(self, name):
        data = self._read(SETTINGS)
        data.pop("host_name", None)
        if name is not None:
            data["host_name"] = check_host_name(name)
        self._write(SETTINGS, data)

    def attributes(self):
        return check_attributes(self._read(SETTINGS).get("resource_attributes"))

    @_changes_a_file
    def set_attribute(self, key, value):
        data = self._read(SETTINGS)
        attributes = dict(data.get("resource_attributes") or {})
        if value is None:
            attributes.pop(key, None)
        else:
            attributes[key] = check_attribute(key, value)
            check_attributes(attributes)
        if attributes:
            data["resource_attributes"] = attributes
        else:
            data.pop("resource_attributes", None)
        self._write(SETTINGS, data)

    def source_entry(self, source_id):
        sources = self._read(SETTINGS).get("sources") or {}
        if not isinstance(sources, dict):
            raise ValueError("sources must be an object")
        return sources.get(source_id)

    def _save_sources(self, data, sources):
        if sources:
            data["sources"] = sources
        else:
            data.pop("sources", None)
        self._write(SETTINGS, data)

    @_changes_a_file
    def _edit_source(self, source_id, change):
        data = self._read(SETTINGS)
        sources = dict(data.get("sources") or {})
        current = sources.get(source_id)
        if source_id in source_ids():
            parsed = check_source(source_id, current or {})
        else:
            parsed = current
        updated = change(parsed, current)
        if updated is None:
            sources.pop(source_id, None)
        else:
            sources[source_id] = updated
        self._save_sources(data, sources)

    def set_source_enabled(self, source_id, enabled):
        if source_id not in source_ids():
            raise ValueError(f"unknown source {source_id}")

        def change(parsed, current):
            entry = dict(current) if isinstance(current, dict) else {}
            if enabled:
                entry.pop("enabled", None)
            else:
                entry["enabled"] = False
            if source_id in source_ids():
                check_source(source_id, entry)
            return entry or None

        self._edit_source(source_id, change)

    def set_source_directories(self, source_id, directories):
        if source_id not in source_ids():
            raise ValueError(f"unknown source {source_id}")
        directories = [check_directory(entry) for entry in directories]
        if not directories:
            raise ValueError("directories must not be empty; use disable to stop reading")

        def change(parsed, current):
            entry = dict(current) if isinstance(current, dict) else {}
            if directories == ["default"]:
                entry.pop("directories", None)
            else:
                entry["directories"] = directories
            check_source(source_id, entry)
            return entry or None

        self._edit_source(source_id, change)

    @_changes_a_file
    def add_source_directory(self, source_id, directory):
        if source_id not in source_ids():
            raise ValueError(f"unknown source {source_id}")
        directory = check_directory(directory)
        current = self.source_entry(source_id)
        parsed = check_source(source_id, current or {})
        directories = list(parsed.directories)
        if current is None or "directories" not in (current or {}):
            directories = ["default"]
        if not any(same_directory(directory, saved) for saved in directories):
            directories.append(directory)
        self.set_source_directories(source_id, directories)

    @_changes_a_file
    def remove_source_directory(self, source_id, directory):
        directory = check_directory(directory) if source_id in source_ids() else directory
        current = self.source_entry(source_id)
        if source_id not in source_ids():
            if not isinstance(current, dict):
                raise ValueError(f"unknown source {source_id}")
            directories = list(current.get("directories") or [])
            match = next((saved for saved in directories if same_directory(directory, saved)), None)
            if match is None:
                raise ValueError(f"{directory} is not a directory of {source_id}")
            directories.remove(match)

            def change_unknown(parsed, entry):
                updated = dict(entry)
                if directories:
                    updated["directories"] = directories
                else:
                    updated.pop("directories", None)
                return updated or None

            self._edit_source(source_id, change_unknown)
            return
        parsed = check_source(source_id, current or {})
        directories = list(parsed.directories)
        match = next((saved for saved in directories if same_directory(directory, saved)), None)
        if match is None:
            raise ValueError(f"{directory} is not a directory of {source_id}")
        if len(directories) == 1:
            raise ValueError("cannot remove the last directory; disable the source instead")
        directories.remove(match)
        self.set_source_directories(source_id, directories)

    @_changes_a_file
    def reset_source(self, source_id):
        data = self._read(SETTINGS)
        sources = dict(data.get("sources") or {})
        if source_id not in source_ids() and source_id not in sources:
            raise ValueError(f"unknown source {source_id}")
        sources.pop(source_id, None)
        self._save_sources(data, sources)
    def encoding(self, signal):
        value = self._read(SETTINGS).get(f"{signal}_encoding")
        return "json" if value is None else check_encoding(value)

    @_changes_a_file
    def set_encoding(self, signal, value):
        data = self._read(SETTINGS)
        data.pop(f"{signal}_encoding", None)
        if value is not None:
            data[f"{signal}_encoding"] = check_encoding(value)
        self._write(SETTINGS, data)

    def compression(self, signal):
        value = self._read(SETTINGS).get(f"{signal}_compression")
        return "none" if value is None else check_compression(value)

    @_changes_a_file
    def set_compression(self, signal, value):
        data = self._read(SETTINGS)
        data.pop(f"{signal}_compression", None)
        if value is not None:
            data[f"{signal}_compression"] = check_compression(value)
        self._write(SETTINGS, data)

    def ca_file(self, signal):
        value = self._read(SETTINGS).get(f"{signal}_ca_file")
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise ValueError(f"{signal}_ca_file must be a path")
        return value

    @_changes_a_file
    def set_ca_file(self, signal, path):
        data = self._read(SETTINGS)
        data.pop(f"{signal}_ca_file", None)
        if path is not None:
            saved = os.path.abspath(Path(path).expanduser())
            data[f"{signal}_ca_file"] = check_ca_file(saved)
        self._write(SETTINGS, data)

    def listed_headers(self, signal):
        """Return (name, public value or None, secret, stale) for display."""
        config = self._read(SETTINGS)
        url = config.get(f"{signal}_url")
        here = server(url) if isinstance(url, str) else None
        public_server, public = _public_block(config.get(f"{signal}_headers"), signal)
        saved = self._read(CREDENTIALS).get(signal)
        secret_server = saved.get("server") if isinstance(saved, dict) else None
        secret = _secret_headers(saved, signal) if isinstance(saved, dict) else {}
        names = sorted(set(public) | set(secret))
        listed = []
        for name in names:
            stale_secret = name in secret and secret_server != here
            stale_public = name in public and public_server != here
            if name in secret and not stale_secret:
                listed.append((name, None, True, False))
            elif name in public and not stale_public:
                listed.append((name, public[name], False, False))
            else:
                listed.append((name, None, name in secret, True))
        return listed

    @_changes_a_file
    def set_header(self, signal, name, value, public=False):
        """Save a header for the configured server. Return a warning, or None."""
        name = check_header_name(name)
        value = check_header_value(name, value)
        if public and never_public(name):
            raise ValueError(f"{name} cannot be a public header")
        url = self.url(signal)
        if url is None:
            raise ValueError(f"set {signal}-url first")
        here = server(url)
        config = self._read(SETTINGS)
        credentials = self._read(CREDENTIALS)
        public_server, public_values = _public_block(config.get(f"{signal}_headers"), signal)
        dropped_public = bool(public_values) and public_server != here
        if public_server != here:
            public_values = {}
        entry, warning = _entry(credentials, signal, here)
        if dropped_public:
            saved = credentials.get(signal)
            stale = saved if isinstance(saved, dict) and saved.get("server") != here else None
            warning = _forgotten(stale, public=True)
        secret_values = _secret_headers(entry, signal) if entry.get("server") == here else {}
        combined = {**public_values, **secret_values, name: value}
        if len(combined) > MAX_HEADERS:
            raise ValueError(f"at most {MAX_HEADERS} headers can be set for one signal")
        if public:
            public_values[name] = value
            secret_values.pop(name, None)
            config[f"{signal}_headers"] = {"server": here, "values": public_values}
            # Write the new location first, then drop the old copy.
            self._write(SETTINGS, config)
            entry["headers"] = secret_values
            credentials[signal] = _clean_entry(entry)
            if set(credentials[signal]) <= {"server"}:
                credentials.pop(signal, None)
            self._write(CREDENTIALS, credentials)
        else:
            secret_values[name] = value
            public_values.pop(name, None)
            entry["headers"] = secret_values
            credentials[signal] = _clean_entry(entry)
            self._write(CREDENTIALS, credentials)
            if public_values:
                config[f"{signal}_headers"] = {"server": here, "values": public_values}
            else:
                config.pop(f"{signal}_headers", None)
            self._write(SETTINGS, config)
        return warning

    @_changes_a_file
    def unset_header(self, signal, name):
        name = check_header_name(name)
        config = self._read(SETTINGS)
        credentials = self._read(CREDENTIALS)
        public_server, public_values = _public_block(config.get(f"{signal}_headers"), signal)
        public_values.pop(name, None)
        if public_values:
            config[f"{signal}_headers"] = {"server": public_server, "values": public_values}
        else:
            config.pop(f"{signal}_headers", None)
        saved = credentials.get(signal)
        if isinstance(saved, dict):
            headers = _secret_headers(saved, signal)
            headers.pop(name, None)
            saved = dict(saved)
            saved["headers"] = headers
            credentials[signal] = _clean_entry(saved)
            if set(credentials[signal]) <= {"server"}:
                credentials.pop(signal, None)
        self._write(SETTINGS, config)
        self._write(CREDENTIALS, credentials)

    @_changes_a_file
    def set_authorization(self, signal, authorization):
        """Save a password for the server now configured, or forget it with None."""
        data = self._read(CREDENTIALS)
        if authorization is None:
            saved = data.get(signal)
            if isinstance(saved, dict):
                saved = dict(saved)
                saved.pop("authorization", None)
                saved = _clean_entry(saved)
                if set(saved) <= {"server"}:
                    data.pop(signal, None)
                else:
                    data[signal] = saved
            self._write(CREDENTIALS, data)
            return None
        url = self.url(signal)
        if url is None:
            raise ValueError(f"set {signal}-url first")
        if not authorization.isascii() or not authorization.isprintable():
            raise ValueError("a password or token must be plain text on one line")
        entry, warning = _entry(data, signal, server(url))
        if entry.get("headers"):
            entry["headers"] = _secret_headers(entry, signal)
        entry["authorization"] = authorization
        data[signal] = entry
        self._write(CREDENTIALS, data)
        return warning

    def backend(self, signal, url=None):
        """The backend to use, or None. `url` overrides the saved address."""
        url = url or self.url(signal)
        if url is None:
            return None
        config = self._read(SETTINGS)
        saved = self._read(CREDENTIALS).get(signal)
        return _backend(config, saved, signal, url)
