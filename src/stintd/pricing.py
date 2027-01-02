"""Work out what a model call would cost at the public API price, or at the user's price.

This is an estimate. Someone on a subscription does not pay it.

User prices in settings_dir()/prices.json replace whole bundled entries. The active
table defaults to the bundled prices, so tests and make_fixtures never read a
developer's file.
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
# gpt-5.4-2026-03-05, gemini-4-neon-high, gemini-4-hydrogen-tiered-high, and grok-4.7-build.
SUFFIX = re.compile(r"(\[[^\]]*\]|-\d{8}|-\d{4}-\d\d-\d\d|-(minimal|low|medium|high|xhigh|max|tiered|build))+$")
USER_PRICES = "prices.json"
ENTRY_KEYS = {*BUCKETS, "fast_multiplier", "long_prompt", "changes"}
FILE_KEYS = {"version", "models", "aliases", "web_search_usd_per_1000", "us_only_multiplier"}
# Bedrock inference-profile and foundation-model ARNs. Application profiles stay unknown.
BEDROCK_ARN = re.compile(
    r"^arn:aws:bedrock:[^:]+:[^:]+:(?:inference-profile|foundation-model)/(.+)$"
)
# global.anthropic.claude-… with an optional date and -v1 or -v1:0.
GLOBAL_BEDROCK = re.compile(
    r"^global\.anthropic\.(claude-[A-Za-z0-9.-]+?)(?:-\d{8})?(?:-v1(?::0)?)?$"
)
# Each route prefix prices only that maker's models.
ROUTE_PREFIXES = (
    ("anthropic/", "claude-", True),
    ("google/", "gemini-", False),
    ("x-ai/", "grok-", False),
    ("xai/", "grok-", False),
    ("openai/", "gpt-", False),
)
# The table costing uses. Tests and make_fixtures never read a developer's file.
_active = None
_UNKNOWN = object()


@cache
def prices():
    return json.loads(files("stintd").joinpath("prices.json").read_text(encoding="utf-8"))


def use(table):
    """Replace the active price table. None restores the bundled prices."""
    global _active
    _active = None if table is None else compile_table(table)


def active():
    """The compiled table set by use(), or the bundled prices."""
    return bundled_table() if _active is None else _active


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
    # Null says that the maker publishes none for these prices, where the one of the model would count otherwise.
    if "fast_multiplier" in entry and not (nested and entry["fast_multiplier"] is None):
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


def check_user(data, path="prices.json"):
    """Validate a parsed prices table. A broken table raises ValueError.

    An alias whose target does not exist is a warning, not an error.
    """
    if not isinstance(data, dict):
        raise ValueError(f"{path} must hold a JSON object")
    unknown = set(data) - FILE_KEYS
    if unknown:
        raise ValueError(f"{path} has unknown key {next(iter(sorted(unknown)))}")
    version = data.get("version", 1)
    if isinstance(version, bool) or version != 1:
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
    return tuple(warnings)


def load_user(directory):
    """Return (table, warnings) for the user's prices.json, or ({}, ()) if there is none.

    A broken file raises ValueError.
    """
    from stintd.settings import loads

    path = Path(directory) / USER_PRICES
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}, ()
    data = loads(raw, path)
    return data, check_user(data, path)


def _pico(usd_per_million):
    """USD per million tokens is this many pico-dollars per token."""
    return int(Decimal(str(usd_per_million)) * 1_000_000)


def _thousandths(multiplier):
    return int(Decimal(str(multiplier)) * 1000)


def _compile_rates(entry):
    compiled = {bucket: _pico(entry[bucket]) for bucket in BUCKETS if bucket in entry}
    if "fast_multiplier" in entry:
        # Null means that the maker does not publish one.
        fast = entry["fast_multiplier"]
        compiled["fast_thousandths"] = None if fast is None else _thousandths(fast)
    if "long_prompt" in entry:
        prompt = entry["long_prompt"]
        compiled["long_prompt"] = {"over": prompt["over"], **_compile_rates({k: v for k, v in prompt.items() if k != "over"})}
    if "changes" in entry:
        compiled["changes"] = [
            {"from_ns": parse_time(change["from"]), **_compile_rates({k: v for k, v in change.items() if k != "from"})}
            for change in entry["changes"]
        ]
    compiled["usd"] = entry
    return compiled


def compile_table(user=None):
    """Build the immutable table costing uses from bundled prices and an optional user file."""
    bundled = prices()
    user = user or {}
    models = {name: _compile_rates(entry) for name, entry in bundled["models"].items()}
    user_models = {name: _compile_rates(entry) for name, entry in (user.get("models") or {}).items()}
    aliases = dict(user.get("aliases") or {})
    web = user["web_search_usd_per_1000"] if "web_search_usd_per_1000" in user else bundled["web_search_usd_per_1000"]
    us_only = user["us_only_multiplier"] if "us_only_multiplier" in user else bundled["us_only_multiplier"]
    return {
        "bundled": models,
        "user": user_models,
        "aliases": aliases,
        "web_search_nano": int(Decimal(str(web)) * 1_000_000),
        "us_thousandths": _thousandths(us_only),
        "raw_user": user,
        "raw_bundled": bundled,
    }


@cache
def bundled_table():
    return compile_table()


def _user_target(table, name):
    """The compiled entry a user name refers to, _UNKNOWN if dangling, or None."""
    if not name:
        return None
    if name in table["user"]:
        return table["user"][name]
    if name in table["aliases"]:
        target = table["aliases"][name]
        if target in table["user"]:
            return table["user"][target]
        if target in table["bundled"]:
            return table["bundled"][target]
        return _UNKNOWN
    return None


def _strip(name):
    return SUFFIX.sub("", name) if name else name


def _route(name):
    """The bundled-style name a routed id means, or None."""
    if not name:
        return None
    rest = name[11:] if name.startswith("openrouter/") else name
    for prefix, maker, claude in ROUTE_PREFIXES:
        if rest.startswith(prefix):
            model = rest[len(prefix):]
            model = model.replace(".", "-") if claude else model
            return model if model.startswith(maker) else None
    if rest.startswith("claude-"):
        # GitHub Copilot writes claude-sonnet-4.6.
        return rest.replace(".", "-")
    match = GLOBAL_BEDROCK.fullmatch(rest)
    if match:
        return match.group(1).replace(".", "-")
    return None


def _bundled_name(table, name):
    """The bundled model a reported name is known to mean, or None."""
    if not name:
        return None
    bundled = table["bundled"]
    if name in bundled:
        return name
    stripped = _strip(name)
    if stripped in bundled:
        return stripped
    for candidate in (name, stripped):
        routed = _route(candidate)
        if not routed:
            continue
        if routed in bundled:
            return routed
        routed_stripped = _strip(routed)
        if routed_stripped in bundled:
            return routed_stripped
    return None


def _arn_id(name):
    match = BEDROCK_ARN.fullmatch(name or "")
    return match.group(1) if match else None


def resolve(model, provider=None, table=None):
    """Return (compiled entry or None, source, rule, matched name).

    source is user, bundled, or unknown. A matched user entry is final.
    """
    table = active() if table is None else table
    reported = model or ""

    def user_hit(name, rule):
        found = _user_target(table, name)
        if found is _UNKNOWN:
            return None, "unknown", rule, name
        if found is None:
            return None
        if name in table["user"] or table["aliases"].get(name) in table["user"]:
            source = "user"
        else:
            source = "bundled"
        return found, source, rule, name

    checks = []
    if provider and reported:
        checks.append((f"{provider}/{reported}", "exact user provider/model"))
    if reported:
        checks.append((reported, "exact user model"))
    arn_id = _arn_id(reported)
    if arn_id:
        if provider:
            checks.append((f"{provider}/{arn_id}", "exact user provider/ARN id"))
        checks.append((arn_id, "exact user ARN id"))
    for name, rule in checks:
        hit = user_hit(name, rule)
        if hit is not None:
            return hit

    names = [reported]
    if arn_id:
        names.append(arn_id)
    for candidate in names:
        bundled_name = _bundled_name(table, candidate)
        if not bundled_name:
            continue
        found = _user_target(table, bundled_name)
        if found is _UNKNOWN:
            return None, "unknown", "bundled name alias", bundled_name
        if found is not None:
            if bundled_name in table["user"] or table["aliases"].get(bundled_name) in table["user"]:
                source = "user"
            else:
                source = "bundled"
            if bundled_name in table["user"]:
                rule = "user override of bundled name"
            elif bundled_name in table["aliases"]:
                rule = "user alias of bundled name"
            elif bundled_name == candidate:
                rule = "bundled name"
            else:
                rule = "bundled meaning"
            return found, source, rule, bundled_name
        rule = "bundled name" if bundled_name == candidate else "bundled meaning"
        return table["bundled"][bundled_name], "bundled", rule, bundled_name
    return None, "unknown", "unknown", reported


def _effective(entry, at_ns):
    rates = entry
    for change in entry.get("changes", []):
        if at_ns >= change["from_ns"]:
            rates = change
    return rates


def cost_nano_usd(model, tokens, *, provider=None, fast=False, us_only=False, web_searches=0, calls=1, at_ns=0):
    """Return the cost in nano-dollars, or None when the price is not known.

    When the tokens are the sum of several calls, whether the higher price for long
    prompts applies is judged by their average prompt.
    """
    table = active()
    entry, _, _, _ = resolve(model, provider, table)
    if entry is None:
        return None
    rates = _effective(entry, at_ns)
    fast_thousandths = rates.get("fast_thousandths") if fast else 1000
    long_prompt = rates.get("long_prompt")
    if long_prompt and tokens.prompt > long_prompt["over"] * calls:
        rates = long_prompt
        if fast:
            # The same one, unless long prompts have their own.
            fast_thousandths = rates.get("fast_thousandths", fast_thousandths)
    if fast_thousandths is None:
        return None
    if any(getattr(tokens, bucket) and bucket not in rates for bucket in BUCKETS):
        return None
    total = sum(getattr(tokens, bucket) * rates.get(bucket, 0) for bucket in BUCKETS)
    us_thousandths = table["us_thousandths"] if us_only else 1000
    # Whole numbers, rounded down once, so every implementation agrees.
    cost = total * fast_thousandths * us_thousandths // 1_000_000_000
    return cost + web_searches * table["web_search_nano"]


def explain(model, provider=None, at_ns=0):
    """Rates, source, and the rule that matched, for `stintd prices show`."""
    table = active()
    entry, source, rule, matched = resolve(model, provider, table)
    if entry is None:
        return {"model": model, "provider": provider, "source": "unknown", "rule": rule, "matched": matched, "rates": None}
    rates = _effective(entry, at_ns)
    usd = dict(rates.get("usd") or {})
    usd.pop("changes", None)
    return {
        "model": model, "provider": provider, "source": source, "rule": rule, "matched": matched,
        "rates": usd,
    }


def unknown_buckets(entry):
    """Bucket names a written entry leaves unknown."""
    missing = [bucket for bucket in BUCKETS if bucket not in entry]
    if "fast_multiplier" not in entry:
        missing.append("fast_multiplier")
    return missing
