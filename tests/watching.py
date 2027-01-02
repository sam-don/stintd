"""Waiting for a watcher in a test, and asking it which folders it watches.

Only what every system promises is used, see stintd.platforms.Watcher. Some systems need a moment to notice a change.
"""

import select
import time


def changes(watcher, told, seconds=10):
    """(every changed file, whether to look again) up to the moment when told(changed, look again)."""
    changed, look_again, deadline = set(), False, time.monotonic() + seconds
    while not told(changed, look_again):
        if not select.select([watcher], [], [], max(0, deadline - time.monotonic()))[0]:
            raise AssertionError(f"told only {changed}, {look_again}")
        more, again = watcher.read()
        changed, look_again = changed | more, look_again or again
    return changed, look_again


def check_watched(test, watcher, folders, others=()):
    """New files in `folders` are told, and those in `others`, which are made first, are not."""
    hidden, seen = ({folder / "probe.txt" for folder in some} for some in (others, folders))
    for path in (*hidden, *seen):
        path.write_text("made up")
    changed, _ = changes(watcher, lambda changed, _: seen <= changed)
    test.assertEqual(changed & hidden, set())


def rounds(watcher, step, done):
    """Repeat step(), such as one round of the service, until done()."""
    for _ in range(100):
        select.select([watcher], [], [], 0.1)
        step()
        if done():
            return
    raise AssertionError("it never happened")
