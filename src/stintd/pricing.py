"""Work out what a model call would cost at the public API price.

This is an estimate. Someone on a subscription does not pay it.

User prices in settings_dir()/prices.json are loaded and validated with the rest of
the settings snapshot. Costing still uses the bundled table until the price-override
work applies them. `use()` is the hook that later work replaces.
"""

import json
import math
import re
from decimal import Decimal, InvalidOperation
from functools import cache
from importlib.resources import files
from pathlib import Path

from stintd.transcript import parse_time

BUCKETS = ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output")
# These are priced as the plain model: claude-haiku-4-5-20251001, claude-opus-5-6[1m],
# gemini-4-neon-high, gemini-4-hydrogen-tiered-high, and grok-4.7-build.
SUFFIX = re.compile(r"(\[[^\]]*\]|-\d{8}|-(minimal|low|medium|high|xhigh|max|tiered|build))+$")
USER_PRICES = "prices.json"
ENTRY_KEYS = {*BUCKETS, "fast_multiplier", "long_prompt", "changes"}
FILE_KEYS = {"version", "models", "aliases", "web_search_usd_per_1000", "us_only_multiplier"}
# The table costing uses. Tests and make_fixtures never read a developer's file.
_active = None


@cache
def prices():
    return json.loads(files("stintd").joinpath("prices.json").read_text(encoding="utf-8"))


def use(table):
    """Replace the active price table. Costing does not read this yet."""
    global _active
    _active = table


def active():
    """The table set by use(), or the bundled prices."""
    return prices() if _active is None else _active


def _number(value, field, *, maximum=1_000_000, decimals=6, minimum=0):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number")
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise ValueError(f"{field} must be a number")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"{field} must be a number") from None
    if number < minimum or number > maximum:
        raise ValueError(f"{field} is out of range")
    exponent = -number.as_tuple().exponent if number.as_tuple().exponent < 0 else 0
    if exponent > decimals:
        raise ValueError(f"{field} has too many decimals")
    return value


def _rates(entry, field, *, nested=False):
    if not isinstance(entry, dict):
        raise ValueError(f"{field} must be an object")
    allowed = {*BUCKETS, "fast_multiplier"}
    if not nested:
        allowed |= {"long_prompt", "changes"}
    unknown = set(entry) - allowed
    if unknown:
        raise ValueError(f"{field} has unknown key {next(iter(sorted(unknown)))}")
    if "input" not in entry or "output" not in entry:
        raise ValueError(f"{field} needs input and output")
    for bucket in BUCKETS:
        if bucket in entry:
            _number(entry[bucket], f"{field}.{bucket}")
    if "fast_multiplier" in entry:
        value = _number(entry["fast_multiplier"], f"{field}.fast_multiplier", maximum=1000, decimals=3, minimum=0)
        if value <= 0:
            raise ValueError(f"{field}.fast_multiplier must be above 0")
    if "long_prompt" in entry:
        prompt = entry["long_prompt"]
        if not isinstance(prompt, dict):
            raise ValueError(f"{field}.long_prompt must be an object")
        extra = set(prompt) - {*BUCKETS, "over", "fast_multiplier"}
        if extra:
            raise ValueError(f"{field}.long_prompt has unknown key {next(iter(sorted(extra)))}")
        over = prompt.get("over")
        if isinstance(over, bool) or not isinstance(over, int) or over <= 0:
            raise ValueError(f"{field}.long_prompt.over must be a positive whole number")
        _rates({k: v for k, v in prompt.items() if k != "over"}, f"{field}.long_prompt", nested=True)
    if "changes" in entry:
        changes_list = entry["changes"]
        if not isinstance(changes_list, list):
            raise ValueError(f"{field}.changes must be a list")
        previous = 0
        for index, change in enumerate(changes_list):
            if not isinstance(change, dict) or "from" not in change:
                raise ValueError(f"{field}.changes[{index}] needs from")
            when = parse_time(change["from"])
            if not when or when <= previous:
                raise ValueError(f"{field}.changes[{index}].from is not a later date")
            previous = when
            _rates({k: v for k, v in change.items() if k != "from"}, f"{field}.changes[{index}]", nested=True)


def load_user(directory):
    """Return (table, warnings) for the user's prices.json, or ({}, ()) if there is none.

    A broken file raises ValueError. Costing does not apply this table yet.
    """
    from stintd.settings import loads

    path = Path(directory) / USER_PRICES
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}, ()
    data = loads(raw, path)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must hold a JSON object")
    unknown = set(data) - FILE_KEYS
    if unknown:
        raise ValueError(f"{path} has unknown key {next(iter(sorted(unknown)))}")
    version = data.get("version", 1)
    if version != 1:
        raise ValueError(f"{path} version must be 1")
    models = data.get("models", {})
    aliases = data.get("aliases", {})
    if not isinstance(models, dict) or not isinstance(aliases, dict):
        raise ValueError(f"{path} models and aliases must be objects")
    bundled = prices()["models"]
    for name, entry in models.items():
        if not isinstance(name, str) or not name:
            raise ValueError(f"{path} model names must be non-empty text")
        if name in aliases:
            raise ValueError(f"{path} {name} is both a model and an alias")
        _rates(entry, f"{path} models.{name}")
    warnings = []
    known = set(models) | set(bundled)
    for name, target in aliases.items():
        if not isinstance(name, str) or not name:
            raise ValueError(f"{path} alias names must be non-empty text")
        if not isinstance(target, str) or not target:
            raise ValueError(f"{path} alias {name} must name a model")
        if target in aliases:
            raise ValueError(f"{path} alias {name} cannot point to another alias")
        if target not in known:
            warnings.append(f"prices: alias {name} names unknown model {target}")
    if "web_search_usd_per_1000" in data:
        _number(data["web_search_usd_per_1000"], f"{path} web_search_usd_per_1000")
    if "us_only_multiplier" in data:
        _number(data["us_only_multiplier"], f"{path} us_only_multiplier", maximum=1000, decimals=3, minimum=0)
    return data, tuple(warnings)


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
