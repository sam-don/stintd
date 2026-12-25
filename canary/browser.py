"""Read web pages in Chrome without a screen, using only the standard library."""

import json
import os
import shutil
import subprocess
import time
from contextlib import contextmanager

NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "brave")


def find():
    return next(filter(None, map(shutil.which, NAMES)), None)


class Browser:
    """Chrome's debugging protocol over a pipe: JSON messages that end in a zero byte."""

    def __init__(self, reader, writer):
        self.reader, self.writer, self.number, self.rest = reader, writer, 0, b""

    def call(self, method, session=None, **params):
        self.number += 1
        message = {"id": self.number, "method": method, "params": params, **({"sessionId": session} if session else {})}
        os.write(self.writer, json.dumps(message).encode() + b"\0")
        while True:
            while b"\0" not in self.rest:
                data = os.read(self.reader, 65536)
                if not data:
                    raise OSError("the browser stopped")
                self.rest += data
            line, _, self.rest = self.rest.partition(b"\0")
            answer = json.loads(line)
            # Anything else is an event, which nobody here waits for.
            if answer.get("id") == self.number:
                if "error" in answer:
                    raise OSError(f"{method}: {answer['error'].get('message')}")
                return answer["result"]

    def open(self, url):
        target = self.call("Target.createTarget", url=url)["targetId"]
        return target, self.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]

    def text(self, page):
        """What a person can read on the page now."""
        result = self.call("Runtime.evaluate", page, expression="document.body ? document.body.innerText : ''", returnByValue=True)
        return result["result"].get("value") or ""


@contextmanager
def running(binary, folder):
    to_chrome, writer = os.pipe()
    reader, from_chrome = os.pipe()
    # Chrome reads from number 3 and writes to number 4. The high numbers keep the two apart.
    script = f'exec "$@" 3<&{to_chrome} 4>&{from_chrome}'
    process = subprocess.Popen(
        ["bash", "-c", script, "browser", binary, "--headless=new", "--remote-debugging-pipe", "--no-sandbox", "--disable-gpu",
         "--disable-dev-shm-usage", "--no-first-run", f"--user-data-dir={folder}", "--window-size=1600,2400", "about:blank"],
        pass_fds=(to_chrome, from_chrome), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.close(to_chrome)
    os.close(from_chrome)
    try:
        yield Browser(reader, writer)
    finally:
        os.close(writer)
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        os.close(reader)


def wait_until_right(pages, wrong, folder, seconds, binary):
    """Open {name: address} one by one, until wrong(name, text) finds no problems. Return those that stay."""
    found = []
    with running(binary, folder) as browser:
        for name, url in pages.items():
            # One at a time, because Chrome hardly draws a page that is not in front.
            target, tab = browser.open(url)
            deadline = time.monotonic() + seconds
            while (problems := wrong(name, browser.text(tab))) and time.monotonic() < deadline:
                time.sleep(0.5)
            found += problems
            browser.call("Target.closeTarget", targetId=target)
    return found
