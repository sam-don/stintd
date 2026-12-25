"""Where to send data. Passwords are kept in a file of their own."""

import base64
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from stintd.events import CONTENT_MODES, DEFAULT_CONTENT
from stintd.sender import check_url

SIGNALS = ("traces", "metrics")
SETTINGS = "config.json"
CREDENTIALS = "credentials.json"


def settings_dir(environ=os.environ):
    return Path(environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "stintd"


@dataclass(frozen=True)
class Backend:
    url: str
    # The whole Authorization header. Left out of repr so it cannot reach a log.
    authorization: str | None = field(default=None, repr=False)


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


def basic(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _load(path):
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    except ValueError as error:
        raise ValueError(f"{path} is not valid JSON: {error}") from None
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


class Settings:
    def __init__(self, directory=None):
        self.directory = directory or settings_dir()

    def url(self, signal):
        url = _load(self.directory / SETTINGS).get(f"{signal}_url")
        if url is None:
            return None
        if not isinstance(url, str):
            raise ValueError(f"{signal}_url must be text")
        return check_url(url)

    def set_url(self, signal, url):
        data = _load(self.directory / SETTINGS)
        data.pop(f"{signal}_url", None)
        if url is not None:
            data[f"{signal}_url"] = check_signal(signal, check_url(url))
        _save(self.directory / SETTINGS, data)

    def content(self):
        mode = _load(self.directory / SETTINGS).get("content")
        return DEFAULT_CONTENT if mode is None else check_content(mode)

    def set_content(self, mode):
        data = _load(self.directory / SETTINGS)
        data.pop("content", None)
        if mode is not None:
            data["content"] = check_content(mode)
        _save(self.directory / SETTINGS, data)

    def set_authorization(self, signal, authorization):
        """Save a password for the server now configured, or forget it with None."""
        data = _load(self.directory / CREDENTIALS)
        data.pop(signal, None)
        if authorization is not None:
            url = self.url(signal)
            if url is None:
                raise ValueError(f"set {signal}-url first")
            if not authorization.isascii() or not authorization.isprintable():
                raise ValueError("a password or token must be plain text on one line")
            data[signal] = {"server": server(url), "authorization": authorization}
        _save(self.directory / CREDENTIALS, data)

    def backend(self, signal, url=None):
        """The backend to use, or None. `url` overrides the saved address."""
        url = url or self.url(signal)
        if url is None:
            return None
        check_signal(signal, url)
        saved = _load(self.directory / CREDENTIALS).get(signal)
        # Never give one server's password to another.
        if isinstance(saved, dict) and saved.get("server") == server(url):
            return Backend(url, saved.get("authorization"))
        return Backend(url)
