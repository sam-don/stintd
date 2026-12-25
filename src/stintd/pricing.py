"""Work out what a model call would cost at the public API price.

This is an estimate. Someone on a subscription does not pay it.
"""

import json
import re
from functools import cache
from importlib.resources import files

from stintd.transcript import parse_time

BUCKETS = ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output")
# These are priced as the plain model: claude-haiku-4-5-20251001, claude-opus-5-6[1m],
# gemini-4-neon-high, gemini-4-hydrogen-tiered-high, and grok-4.7-build.
SUFFIX = re.compile(r"(\[[^\]]*\]|-\d{8}|-(minimal|low|medium|high|xhigh|max|tiered|build))+$")


@cache
def prices():
    return json.loads(files("stintd").joinpath("prices.json").read_text(encoding="utf-8"))


def _nano(usd_per_million):
    """USD per million tokens is this many nano-dollars per token."""
    return round(usd_per_million * 1000)


def cost_nano_usd(model, tokens, *, fast=False, us_only=False, web_searches=0, calls=1, at_ns=0):
    """Return the cost in nano-dollars, or None when the price is not known.

    When the tokens are the sum of several calls, whether the higher price for long
    prompts applies is judged by their average prompt.
    """
    table = prices()
    rates = table["models"].get(SUFFIX.sub("", model or ""))
    if rates is None:
        return None
    for change in rates.get("changes", []):
        if at_ns >= parse_time(change["from"]):
            rates = change
    multiplier = rates.get("fast_multiplier") if fast else 1
    if multiplier is None:
        return None
    long_prompt = rates.get("long_prompt")
    if long_prompt and tokens.prompt > long_prompt["over"] * calls:
        rates = long_prompt
    if any(getattr(tokens, bucket) and bucket not in rates for bucket in BUCKETS):
        return None
    total = sum(getattr(tokens, bucket) * _nano(rates.get(bucket, 0)) for bucket in BUCKETS) * multiplier
    if us_only:
        # Whole numbers, rounded down, so every implementation agrees.
        total = total * round(table["us_only_multiplier"] * 10) // 10
    return total + web_searches * round(table["web_search_usd_per_1000"] * 1_000_000)
