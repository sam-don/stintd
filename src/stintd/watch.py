"""A live terminal dashboard of running agent sessions.

The service feed is used when it is running. Otherwise the same live-state
readers as `stintd status` are polled, and today's usage is read from the
saved database without writing to it.
"""

import json
import math
import os
import select
import signal
import socket
import sqlite3
import sys
import time
import unicodedata
from pathlib import Path, PurePath

from stintd import feed, live, platforms
from stintd.platforms import state_dir
from stintd.session import STATES
from stintd.store import day_usage, local_day
from stintd.sync import STATE

try:
    import termios
    import tty
except ImportError:  # Windows has neither module.
    termios = tty = None

# Full rows use this many cells before the project name.
FULL_PREFIX = 60
PROJECT_MIN = 8
# Narrower than this, the compact layout is used so the project stays visible.
NARROW = FULL_PREFIX + PROJECT_MIN
ONCE_WAIT = 2.0
FEED_WAIT = 0.5
ALT_ON = "\x1b[?1049h"
ALT_OFF = "\x1b[?1049l"
HIDE = "\x1b[?25l"
SHOW = "\x1b[?25h"
HOME = "\x1b[H"
CLEAR_DOWN = "\x1b[J"
CLEAR_LINE = "\x1b[2K"
RESET = "\x1b[0m"
BOLD = "\x1b[1m"
# Blocked, then working, then idle, then every other known state.
ORDER = {name: index for index, name in enumerate(("blocked", "working", "idle", "error", "done", "unknown"))}


def printable(text):
    """Drop control and bidirectional characters, using the CLI helper."""
    from stintd.cli import printable as clean

    return clean("" if text is None else str(text))


def whole_number(value):
    return isinstance(value, int) and not isinstance(value, bool)


def finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def wait_text(since_ms, now_ms):
    """How long a session has been in its state, or unknown when the agent did not say."""
    if not whole_number(since_ms):
        return "unknown"
    seconds = max(0, now_ms - since_ms) // 1000
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02}m"


def project_name(cwd):
    if not cwd:
        return "unknown"
    name = printable(PurePath(str(cwd)).name)
    return name or "unknown"


def field(session, name, default=None):
    if isinstance(session, dict):
        return session.get(name, default)
    return getattr(session, name, default)


def known_state(session):
    state = field(session, "state")
    return state if isinstance(state, str) and state in STATES else "unknown"


def state_text(session):
    state = known_state(session)
    reason = field(session, "reason")
    if state == "blocked":
        shown = printable(reason) if isinstance(reason, str) and reason else "unknown"
        return f"blocked ({shown})"
    if isinstance(reason, str) and reason:
        return f"{state} ({printable(reason)})"
    return state


def usable_session(session):
    if isinstance(session, dict):
        state = session.get("state")
    elif hasattr(session, "state"):
        state = session.state
    else:
        return False
    try:
        hash(state)
    except TypeError:
        return False
    return True


def order_sessions(sessions):
    """Blocked first, then working, then idle. Unknown wait times come last in a group."""

    def key(session):
        state = known_state(session)
        rank = ORDER.get(state, len(ORDER))
        since = field(session, "since_ms")
        known_wait = 0 if whole_number(since) else 1
        since_key = since if whole_number(since) else 0
        agent = printable(field(session, "agent") or "")
        return (rank, known_wait, since_key, agent)

    return sorted((session for session in sessions if usable_session(session)), key=key)


def cell_width(text):
    width = 0
    for char in text:
        if unicodedata.combining(char):
            continue
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def clip(text, width):
    """Cut text to a terminal width in cells, not characters."""
    text = printable(text)
    if width <= 0:
        return ""
    if cell_width(text) <= width:
        return text
    out, used = [], 0
    for char in text:
        step = 0 if unicodedata.combining(char) else (2 if unicodedata.east_asian_width(char) in ("W", "F") else 1)
        if used + step > width:
            break
        out.append(char)
        used += step
    return "".join(out)


def compact_layout(forced, width):
    return bool(forced) or width < NARROW


def format_cost(cost):
    number = finite_number(cost)
    # The store leaves unpriced calls out of cost_usd, so a number is only the known part.
    return "unknown" if number is None else f"known ${number:,.2f}"


def format_count(value, noun, plural=None):
    if not whole_number(value):
        return f"unknown {plural or noun + 's'}"
    word = noun if value == 1 else (plural or noun + "s")
    return f"{value:,} {word}"


def today_lines(today, compact, source=None):
    """Today's usage and cost. A missing or broken summary stays unknown."""
    saved = source == "standalone"
    kind = "saved usage" if saved else "today"
    if not isinstance(today, dict):
        return [f"{kind}  unknown"]
    agents = today.get("agents")
    day = printable(today.get("day") or "")
    if not isinstance(agents, dict):
        return [f"{kind}  unknown"]
    if not agents:
        # An empty saved day may mean the daemon has not collected today's usage.
        if saved:
            return [f"{kind}  unknown"]
        label = f"{kind}  {day}".rstrip() if day and not compact else kind
        return [f"{label}  none"]
    rows, costs, turns, tokens = [], [], 0, 0
    known_turns = known_tokens = True
    for agent, row in agents.items():
        row = row if isinstance(row, dict) else {}
        cost = row.get("cost_usd") if "cost_usd" in row else None
        costs.append(cost)
        if whole_number(row.get("turns")):
            turns += row["turns"]
        else:
            known_turns = False
        if whole_number(row.get("tokens")):
            tokens += row["tokens"]
        else:
            known_tokens = False
        if not compact:
            rows.append(
                "  "
                + "  ".join(
                    (
                        printable(agent) or "unknown",
                        format_count(row.get("turns"), "turn"),
                        format_count(row.get("tokens"), "token"),
                        format_cost(cost),
                    )
                )
            )
    numbers = [finite_number(cost) for cost in costs]
    total = None if any(number is None for number in numbers) else sum(numbers)
    counts = (
        format_count(turns if known_turns else None, "turn"),
        format_count(tokens if known_tokens else None, "token"),
    )
    cost = format_cost(total)
    if compact:
        return [f"{kind}  {cost}  {'  '.join(counts)}"]
    summary = "  ".join((*counts, cost))
    heading = f"{kind}  {day}  {summary}" if day else f"{kind}  {summary}"
    return [heading, *rows]


def session_line(session, now_ms, compact, orchestrators=False):
    mark = "!" if known_state(session) == "blocked" else " "
    agent = printable(field(session, "agent") or "unknown") or "unknown"
    client = printable(field(session, "client") or "") or "unknown"
    orchestrator = printable(field(session, "orchestrator") or "")
    state = state_text(session)
    waited = wait_text(field(session, "since_ms"), now_ms)
    project = project_name(field(session, "cwd"))
    if compact:
        return f"{mark}{state}  {waited}  {agent}/{client}{f' in {orchestrator}' if orchestrator else ''}  {project}"
    where = f"  {orchestrator or '-':<12}" if orchestrators else ""
    return f"{mark} {agent:<12}  {client:<8}{where}  {state:<22}  {waited:<8}  {project}"


def paint(line, blocked, color):
    if color and blocked:
        return BOLD + line + RESET
    return line


def render(snapshot, width=80, height=24, compact=False, now_ms=None, source=None, hint=True, color=False):
    """Turn a snapshot into lines that fit the terminal. Pure, so tests can call it."""
    width, height = max(1, int(width)), max(1, int(height))
    now_ms = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    compact = compact_layout(compact, width)
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    sessions = snapshot.get("sessions")
    sessions = sessions if isinstance(sessions, list) else []
    problems = snapshot.get("problems")
    problems = problems if isinstance(problems, list) else []
    where = printable(source) if source else ""
    quit_hint = "q" if hint else ""
    orchestrators = any(field(session, "orchestrator") for session in sessions)
    if compact:
        header = " ".join(part for part in ("stintd", where, quit_hint) if part)
        columns = None
    else:
        title = "stintd watch" + (f"  {where}" if where else "")
        header = f"{title}   q quit" if hint else title
        columns = f"  AGENT         CLIENT    {'ORCHESTRATOR  ' if orchestrators else ''}STATE                   FOR       PROJECT"
    ordered = order_sessions(sessions)
    body = [session_line(session, now_ms, compact, orchestrators) for session in ordered]
    blocked = [known_state(session) == "blocked" for session in ordered]
    notes = [printable(problem) for problem in problems if problem]
    if not body:
        body, blocked = (["Sessions unknown."] if notes else ["No running agent sessions."]), [False]
    footer = today_lines(snapshot.get("today"), compact, source)
    today = footer[0] if footer else None
    pinned_index = next((index for index, flag in enumerate(blocked) if flag), 0)
    pinned_session, pinned_blocked = body[pinned_index], blocked[pinned_index]

    if height == 1:
        lines, flags = ([notes[0]], [False]) if notes and not ordered else ([pinned_session], [pinned_blocked])
    elif height == 2:
        if notes:
            lines = [pinned_session, notes[0]]
            flags = [pinned_blocked, False]
        else:
            lines = [pinned_session] + ([today] if today else [header])
            flags = [pinned_blocked, False]
    else:
        show_problem = bool(notes)
        room = height - (1 if show_problem else 0)
        show_today = today is not None and room >= 2
        used = 1 + (1 if show_today else 0)
        show_header = room - used >= 1
        if show_header:
            used += 1
        show_columns = columns is not None and height >= 5 and room - used >= 1
        if show_columns:
            used += 1
        session_room = max(1, room - (used - 1))
        if len(body) <= session_room:
            shown, shown_flags = list(body), list(blocked)
        elif session_room == 1:
            shown, shown_flags = [pinned_session], [pinned_blocked]
        else:
            keep = session_room - 1
            hidden = len(body) - keep
            shown = body[:keep] + [f"{hidden} more"]
            shown_flags = blocked[:keep] + [False]
        lines, flags = [], []
        if show_header:
            lines.append(header)
            flags.append(False)
        if show_today:
            lines.append(today)
            flags.append(False)
        if show_columns:
            lines.append(columns)
            flags.append(False)
        lines.extend(shown)
        flags.extend(shown_flags)
        leftover = height - len(lines) - (1 if show_problem else 0)
        for line in footer[1:]:
            if leftover <= 0:
                break
            lines.append(line)
            flags.append(False)
            leftover -= 1
        if show_problem:
            lines.append(notes[0])
            flags.append(False)
        for line in notes[1:]:
            if leftover <= 0:
                break
            lines.append(line)
            flags.append(False)
            leftover -= 1
        # If sessions were hidden and a spare line remains, show the overflow count.
        hidden = len(body) - sum(1 for line in shown if line in body)
        if hidden and leftover and not any(line.endswith(" more") for line in shown):
            lines.append(f"{hidden} more")
            flags.append(False)
    clipped = [paint(clip(line, width), flag, color) for line, flag in zip(lines[:height], flags[:height])]
    return "\n".join(clipped)


def snapshot_from_message(message):
    """A protocol 1 message as a snapshot, or None if it should be ignored."""
    if not isinstance(message, dict) or message.get("protocol") != feed.PROTOCOL:
        return None
    sessions = message.get("sessions")
    if not isinstance(sessions, list):
        return None
    problems = message.get("problems")
    kept = [session for session in sessions if usable_session(session)]
    return {
        "sessions": kept,
        "today": message.get("today"),
        "problems": problems if isinstance(problems, list) else [],
    }


def parse_feed_line(line):
    try:
        message = json.loads(line)
    except (TypeError, ValueError):
        return None
    return snapshot_from_message(message)


def today_usage(directory=None, now_ns=None):
    """Today's saved usage, read-only. None when it cannot be known."""
    directory = Path(directory) if directory is not None else state_dir()
    path = directory / STATE
    now_ns = time.time_ns() if now_ns is None else now_ns
    day = local_day(now_ns)
    if not path.is_file():
        return None
    try:
        return {"day": day, "agents": day_usage(path, day)}
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None


def configured_read():
    """Live sessions from the configured sources, as `stintd status` reads them."""
    from stintd.settings import Settings
    from stintd.sources import described, open_sources

    try:
        broken = []
        sources = open_sources(Settings().load(), problems=broken)
    except (OSError, ValueError) as error:
        return [], [f"settings: {error}"]
    sessions, problems = live.read_all(sources=sources)
    return sessions, [*described(broken), *problems]


def poll_snapshot(read=None, usage=None):
    """Live sessions and usage, without talking to the service or writing anything."""
    sessions, problems = (read or configured_read)()
    today = (usage or today_usage)()
    shown = [session.to_dict() if hasattr(session, "to_dict") else session for session in sessions]
    return {"sessions": shown, "today": today, "problems": list(problems)}


class Link:
    """One connection to the live feed socket."""

    def __init__(self, path):
        self.path = Path(path)
        self.sock = None
        self.buf = b""

    def connect(self):
        self.close()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(1)
            sock.connect(str(self.path))
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        self.sock, self.buf = sock, b""
        return self

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock, self.buf = None, b""

    def fileno(self):
        if self.sock is None:
            raise OSError("not connected")
        return self.sock.fileno()

    def receive(self):
        """Return new protocol 1 snapshots. Raise OSError when the feed has gone."""
        if self.sock is None:
            raise OSError("not connected")
        closed = False
        while True:
            try:
                chunk = self.sock.recv(65536)
            except BlockingIOError:
                break
            except OSError:
                self.close()
                raise
            if not chunk:
                closed = True
                break
            self.buf += chunk
        found = []
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            snapshot = parse_feed_line(line)
            if snapshot is not None:
                found.append(snapshot)
        if closed:
            self.close()
            if not found:
                raise OSError("feed closed")
        return found


def feed_path(environ=None):
    return feed.socket_path(os.environ if environ is None else environ)


def open_feed(path=None):
    path = feed_path() if path is None else Path(path)
    if path is None:
        return None
    try:
        return Link(path).connect()
    except OSError:
        return None


def read_feed_once(path=None, wait=ONCE_WAIT, clock=time.monotonic):
    """The first protocol 1 snapshot from the feed, or None."""
    link = open_feed(path)
    if link is None:
        return None
    deadline = clock() + wait
    try:
        while clock() < deadline:
            try:
                found = link.receive()
            except OSError:
                return None
            if found:
                return found[-1]
            remaining = max(0.0, deadline - clock())
            try:
                select.select([link], [], [], remaining)
            except (OSError, ValueError):
                return None
        return None
    finally:
        link.close()


class Screen:
    """Alternate screen, hidden cursor, and cbreak input. Restored on leave."""

    def __init__(self, stdin, stdout):
        self.stdin, self.stdout = stdin, stdout
        self.saved = None
        self.active = False

    def enter(self):
        self.active = True
        fd = _fileno(self.stdin)
        if termios is not None and fd is not None and os.isatty(fd):
            try:
                self.saved = termios.tcgetattr(fd)
                tty.setcbreak(fd)
            except termios.error:
                self.saved = None
        self.stdout.write(ALT_ON + HIDE + HOME + RESET)
        self.stdout.flush()

    def leave(self):
        try:
            if self.active:
                self.stdout.write(RESET + SHOW + ALT_OFF)
                self.stdout.flush()
        finally:
            fd = _fileno(self.stdin)
            if termios is not None and self.saved is not None and fd is not None:
                try:
                    termios.tcsetattr(fd, termios.TCSADRAIN, self.saved)
                except termios.error:
                    pass
            self.saved = None
            self.active = False


def _fileno(stream):
    try:
        return stream.fileno()
    except (AttributeError, OSError, ValueError):
        return None


def _istty(stream):
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def use_color(stdout, environ=None):
    environ = os.environ if environ is None else environ
    return _istty(stdout) and "NO_COLOR" not in environ


def terminal_size(stdout, fallback=(80, 24)):
    fd = _fileno(stdout)
    if fd is not None:
        try:
            size = os.get_terminal_size(fd)
            return max(1, size.columns), max(1, size.lines)
        except OSError:
            pass
    return fallback


def draw(stdout, text, height=None):
    """Redraw each line in place. Avoid ESC[J, which can erase a full-width last cell."""
    lines = text.split("\n")
    if height is not None:
        lines = lines[: max(1, int(height))]
    rows = max(len(lines), height or len(lines))
    for index in range(rows):
        stdout.write(f"\x1b[{index + 1};1H")
        stdout.write(CLEAR_LINE)
        if index < len(lines):
            stdout.write(lines[index])
    stdout.flush()


def _read_key(stdin, timeout, extra=(), wake=None):
    fd = _fileno(stdin) if stdin is not None and _istty(stdin) else None
    waiting = ([fd] if fd is not None else []) + list(extra)
    if wake is not None:
        waiting.append(wake)
    timeout = max(0.0, timeout)
    if not waiting:
        time.sleep(timeout or 0.05)
        return None
    try:
        ready, _, _ = select.select(waiting, [], [], timeout)
    except (OSError, ValueError):
        time.sleep(timeout or 0.05)
        return None
    if wake is not None and wake in ready:
        try:
            os.read(wake, 4096)
        except OSError:
            pass
    if fd is not None and fd in ready:
        try:
            data = os.read(fd, 1)
        except OSError:
            return "q"
        return data.decode("utf-8", "replace") if data else "q"
    return None


class Watcher:
    """Follow the feed when it is up, and poll when it is not."""

    def __init__(self, poll=None, connect=None, path=None, refresh=1.0, clock=time.monotonic):
        self.poll = poll or poll_snapshot
        self.connect = connect or open_feed
        self.path = path
        self.refresh = refresh
        self.clock = clock
        self.link = None
        self.snapshot = None
        self.source = "standalone"
        self.from_feed = False
        self.connected_at = None
        self.last_poll = None
        self.next_connect = 0

    def close(self):
        if self.link is not None:
            self.link.close()
            self.link = None
        self.from_feed = False
        self.connected_at = None

    def _connect(self):
        if self.link is not None:
            return
        now = self.clock()
        if now < self.next_connect:
            return
        self.next_connect = now + self.refresh
        self.link = self.connect() if self.path is None else self.connect(self.path)
        if self.link is not None:
            self.connected_at = now
            self.from_feed = False

    def _read_feed(self):
        if self.link is None:
            return
        try:
            found = self.link.receive()
        except OSError:
            self.close()
            self.last_poll = None
            return
        if found:
            self.snapshot = found[-1]
            self.from_feed = True
            self.source = "feed"
        if self.link is not None and self.link.sock is None:
            self.link = None
            self.from_feed = False
            self.connected_at = None
            self.last_poll = None

    def _wait_for_feed(self):
        if self.link is None or self.from_feed:
            return
        deadline = self.clock() + FEED_WAIT
        while self.link is not None and not self.from_feed and self.clock() < deadline:
            remaining = max(0.0, deadline - self.clock())
            try:
                select.select([self.link], [], [], remaining)
            except (OSError, ValueError):
                self.close()
                return
            self._read_feed()

    def _poll_due(self):
        return self.last_poll is None or self.clock() - self.last_poll >= self.refresh

    def _poll(self):
        self.snapshot = self.poll()
        self.last_poll = self.clock()
        self.source = "standalone"
        if not self.from_feed:
            self.source = "standalone"

    def update(self, wait_for_feed=False):
        fresh = self.link is None
        self._connect()
        if (fresh or wait_for_feed) and self.link is not None and not self.from_feed:
            self._wait_for_feed()
        else:
            self._read_feed()
        if self.link is not None and self.from_feed and self.snapshot is not None:
            return self.snapshot, "feed"
        timed_out = (
            self.link is not None
            and self.connected_at is not None
            and self.clock() - self.connected_at >= FEED_WAIT
        )
        if self.link is None or timed_out or self.snapshot is None:
            if self._poll_due() or self.snapshot is None:
                self._poll()
        return self.snapshot, self.source if self.snapshot is not None else "standalone"

    def wait_fds(self):
        if self.link is None:
            return []
        try:
            return [self.link.fileno()]
        except OSError:
            return []


def once(stdout, compact=False, poll=None, path=None, now_ms=None, size=None):
    snapshot = read_feed_once(path)
    source = "feed"
    if snapshot is None:
        snapshot = (poll or poll_snapshot)()
        source = "standalone"
    if size is None:
        if _istty(stdout):
            size = (terminal_size(stdout)[0], 10_000)
        else:
            size = (10_000, 10_000)
    text = render(snapshot, width=size[0], height=size[1], compact=compact, now_ms=now_ms, source=source, hint=False)
    stdout.write(text + "\n")
    stdout.flush()
    problems = snapshot.get("problems") if isinstance(snapshot, dict) else []
    return 1 if problems else 0


def _signals():
    names = ["SIGTERM"]
    if hasattr(signal, "SIGHUP"):
        names.append("SIGHUP")
    if hasattr(signal, "SIGWINCH"):
        names.append("SIGWINCH")
    if hasattr(signal, "SIGTSTP"):
        names.append("SIGTSTP")
    return [getattr(signal, name) for name in names]


def run(compact=False, once_only=False, refresh=1.0, stdin=None, stdout=None, stderr=None,
        poll=None, connect=None, path=None, now_ms=None):
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    refresh = 1.0 if refresh is None else float(refresh)
    if once_only:
        return once(stdout, compact=compact, poll=poll, path=path, now_ms=now_ms)
    if not _istty(stdout):
        print("stintd: watch needs a terminal; use --once to print a snapshot", file=stderr)
        return 1
    screen = Screen(stdin, stdout)
    watcher = Watcher(poll=poll, connect=connect, path=path, refresh=refresh)
    stopping = []
    resized = []
    previous = {}
    previous_wakeup = None
    wake = waker = None
    keys = stdin if _istty(stdin) else None

    def stop(*_):
        stopping.append(True)

    def resize(*_):
        resized.append(True)

    def suspend(*_):
        screen.leave()
        if hasattr(signal, "SIGTSTP"):
            signal.signal(signal.SIGTSTP, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGTSTP)
            signal.signal(signal.SIGTSTP, suspend)
        screen.enter()
        resized.append(True)

    try:
        wake, waker = platforms.wake_pipe()
        previous_wakeup = signal.set_wakeup_fd(waker)
        for number in _signals():
            previous[number] = signal.getsignal(number)
            if number == getattr(signal, "SIGWINCH", None):
                signal.signal(number, resize)
            elif number == getattr(signal, "SIGTSTP", None):
                signal.signal(number, suspend)
            else:
                signal.signal(number, stop)
        screen.enter()
        snapshot, source = watcher.update(wait_for_feed=True)
        color = use_color(stdout)
        while not stopping:
            width, height = terminal_size(stdout)
            stamp = now_ms() if callable(now_ms) else now_ms
            draw(stdout, render(snapshot, width, height, compact, stamp, source, color=color), height)
            key = _read_key(keys, refresh, watcher.wait_fds(), wake)
            if stopping or key in ("q", "Q"):
                return 0
            if resized:
                resized.clear()
            snapshot, source = watcher.update()
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        try:
            watcher.close()
        finally:
            screen.leave()
            for number, handler in previous.items():
                signal.signal(number, handler)
            if previous_wakeup is not None:
                try:
                    signal.set_wakeup_fd(previous_wakeup)
                except (ValueError, OSError):
                    pass
            for descriptor in (wake, waker):
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
