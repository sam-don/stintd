#!/usr/bin/env python3
"""Compare bundled prices with LiteLLM and models.dev. Reports only; never writes.

    python3 tools/check_prices.py
    python3 tools/check_prices.py --litellm sample.json --models-dev sample.json

A failed download is reported as not checked, not as a price change.
A name listed by both datasets fails the check only when it is newer than the
newest bundled model in the same family. Older, variant, alias, and unparseable
names are notices.
"""

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from stintd.pricing import SUFFIX  # Same suffix rule costing uses.

BUNDLED = ROOT / "src" / "stintd" / "prices.json"
LITELLM_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
MODELS_DEV_URL = "https://models.dev/api.json"
BUCKETS = ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output")
FAMILIES = (
    "claude-fable-", "claude-mythos-", "claude-opus-", "claude-sonnet-", "claude-haiku-",
    "gemini-", "grok-", "gpt-",
)
PROVIDERS = {
    "claude-": ("anthropic",),
    "gemini-": ("google",),
    "grok-": ("xai", "x-ai"),
    "gpt-": ("openai",),
}


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def download(url):
    request = urllib.request.Request(url, headers={"User-Agent": "stintd-check-prices"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def canonical(name):
    """The bundled-style name after the same suffix stripping costing uses."""
    return SUFFIX.sub("", name.split("/")[-1]) if name else name


def normalise(name):
    """A dataset name reduced the way bundled names are written."""
    if not name:
        return name
    text = name.split("/")[-1]
    text = text.split("@", 1)[0]
    text = text.split(":", 1)[0]
    text = SUFFIX.sub("", text)
    if text.startswith("claude-"):
        text = re.sub(r"(?<=\d)\.(?=\d)", "-", text)
    return text


CLAUDE_VERSION = re.compile(
    r"^claude-(?:fable|mythos|opus|sonnet|haiku)-(\d+)(?:-(\d+))?$"
)
GROK_VERSION = re.compile(r"^grok-(\d+)(?:[.-](\d+))?(?:-.*)?$")
GEMINI_VERSION = re.compile(r"^gemini-(\d+)(?:\.(\d+))?-([A-Za-z].*)$")
# Azure writes gpt-3.5 as gpt-35.
GPT_VERSION = re.compile(r"^gpt-(?!35(?:-|$))(\d+)(?:\.(\d+))?(?:-.*)?$")


def parse_version(name):
    """A comparable version for a normalised name, or None when it cannot be parsed."""
    match = CLAUDE_VERSION.fullmatch(name or "")
    if match:
        return (int(match.group(1)), int(match.group(2) or 0))
    match = GROK_VERSION.fullmatch(name or "")
    if match:
        minor = match.group(2) or "0"
        return (Decimal(match.group(1)) + Decimal(f"0.{minor}"),)
    match = GEMINI_VERSION.fullmatch(name or "") or GPT_VERSION.fullmatch(name or "")
    if match:
        return (int(match.group(1)), int(match.group(2) or 0))
    return None


def family_ceiling(bundled_models, family):
    """The highest parsed version among bundled models in this family."""
    found = [parse_version(name) for name in bundled_models if family_of(name) == family]
    found = [version for version in found if version is not None]
    return max(found) if found else None


def today_rates(entry, today):
    """Rates in effect today. A dated change replaces the whole rate set."""
    rates = {key: value for key, value in entry.items() if key != "changes"}
    for change in entry.get("changes") or []:
        when = change.get("from") or ""
        if when <= today:
            rates = {key: value for key, value in change.items() if key != "from"}
    return rates


def family_of(name):
    for prefix in FAMILIES:
        if name.startswith(prefix):
            return prefix
    return None


def close(left, right):
    if left is None or right is None:
        return left is right
    return abs(float(left) - float(right)) < 1e-9


def litellm_rates(entry):
    if not isinstance(entry, dict):
        return None
    found = {}
    mapping = {
        "input": "input_cost_per_token",
        "output": "output_cost_per_token",
        "cache_read": "cache_read_input_token_cost",
        "cache_write_5m": "cache_creation_input_token_cost",
        "cache_write_1h": "cache_creation_input_token_cost_above_1hr",
    }
    for bucket, key in mapping.items():
        if key in entry and entry[key] is not None:
            found[bucket] = float(entry[key]) * 1_000_000
    return found or None


def models_dev_rates(entry):
    if not isinstance(entry, dict):
        return None
    cost = entry.get("cost") if "cost" in entry else entry
    if not isinstance(cost, dict):
        return None
    found = {}
    if "input" in cost:
        found["input"] = cost["input"]
    if "output" in cost:
        found["output"] = cost["output"]
    if "cache_read" in cost:
        found["cache_read"] = cost["cache_read"]
    if "cache_write" in cost:
        found["cache_write_5m"] = cost["cache_write"]
    if "cache_write_5m" in cost:
        found["cache_write_5m"] = cost["cache_write_5m"]
    if "cache_write_1h" in cost:
        found["cache_write_1h"] = cost["cache_write_1h"]
    return found or None


def find_litellm(data, name):
    if not isinstance(data, dict):
        return None
    if name in data:
        return litellm_rates(data[name])
    for prefix in ("anthropic/", "google/", "xai/", "x-ai/", "gemini/", "openai/"):
        if prefix + name in data:
            return litellm_rates(data[prefix + name])
    for key, entry in data.items():
        if canonical(key) == name:
            return litellm_rates(entry)
    return None


def find_models_dev(data, name):
    if not isinstance(data, dict):
        return None
    providers = []
    for prefix, names in PROVIDERS.items():
        if name.startswith(prefix) or (prefix == "claude-" and name.startswith("claude-")):
            providers.extend(names)
    if name.startswith("claude-"):
        providers = ["anthropic"]
    for provider in providers:
        block = data.get(provider)
        models = block.get("models") if isinstance(block, dict) else None
        if isinstance(models, dict) and name in models:
            return models_dev_rates(models[name])
        if isinstance(models, dict):
            for key, entry in models.items():
                if canonical(key) == name:
                    return models_dev_rates(entry)
    # Last resort: any provider that lists this exact id or a dated form of it.
    for block in data.values():
        models = block.get("models") if isinstance(block, dict) else None
        if isinstance(models, dict) and name in models:
            return models_dev_rates(models[name])
        if isinstance(models, dict):
            for key, entry in models.items():
                if canonical(key) == name:
                    return models_dev_rates(entry)
    return None


def litellm_names(data):
    if not isinstance(data, dict):
        return set()
    return {normalise(key) for key in data}


def models_dev_names(data):
    names = set()
    if not isinstance(data, dict):
        return names
    for block in data.values():
        models = block.get("models") if isinstance(block, dict) else None
        if isinstance(models, dict):
            names.update(normalise(name) for name in models)
    return names


def compare_bucket(ours, theirs):
    if theirs is None:
        return None
    if ours is None:
        return "missing"
    return "match" if close(ours, theirs) else "differ"


def check(bundled, litellm, models_dev, today=None):
    """Return (exit code, lines). Never writes."""
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    lines = []
    disagree_both = False
    bundled_models = bundled["models"]
    families = {family_of(name) for name in bundled_models if family_of(name)}

    if litellm is None:
        lines.append("litellm: not checked")
    if models_dev is None:
        lines.append("models.dev: not checked")

    for name, entry in sorted(bundled_models.items()):
        ours = today_rates(entry, today)
        left = find_litellm(litellm, name) if litellm is not None else None
        right = find_models_dev(models_dev, name) if models_dev is not None else None
        if litellm is not None and left is None:
            lines.append(f"{name}: missing from litellm")
        if models_dev is not None and right is None:
            lines.append(f"{name}: missing from models.dev")
        for bucket in BUCKETS:
            our = ours.get(bucket)
            a = None if left is None else left.get(bucket)
            b = None if right is None else right.get(bucket)
            left_state = compare_bucket(our, a) if litellm is not None and left is not None else None
            right_state = compare_bucket(our, b) if models_dev is not None and right is not None else None
            if left_state == "differ" and right_state == "differ" and close(a, b):
                lines.append(f"{name}.{bucket}: both datasets have {a}, bundled has {our}")
                disagree_both = True
            elif left_state == "missing" and right_state == "missing" and close(a, b):
                lines.append(f"{name}.{bucket}: both datasets have {a}, bundled has none")
                disagree_both = True
            elif left_state == "differ" and right_state != "differ":
                lines.append(f"{name}.{bucket}: litellm has {a}, bundled has {our}")
            elif right_state == "differ" and left_state != "differ":
                lines.append(f"{name}.{bucket}: models.dev has {b}, bundled has {our}")
            elif left_state == "missing" and right_state != "missing":
                lines.append(f"{name}.{bucket}: litellm has {a}, bundled has none")
            elif right_state == "missing" and left_state != "missing":
                lines.append(f"{name}.{bucket}: models.dev has {b}, bundled has none")
            elif left_state == "differ" and right_state == "differ":
                lines.append(f"{name}.{bucket}: litellm has {a}, models.dev has {b}, bundled has {our}")
            elif left_state == "missing" and right_state == "missing":
                lines.append(f"{name}.{bucket}: litellm has {a}, models.dev has {b}, bundled has none")

    if litellm is not None and models_dev is not None:
        listed = litellm_names(litellm) & models_dev_names(models_dev)
        ceilings = {family: family_ceiling(bundled_models, family) for family in families}
        for name in sorted(listed):
            family = family_of(name)
            if family not in families or name in bundled_models:
                continue
            version = parse_version(name)
            ceiling = ceilings.get(family)
            if version is not None and ceiling is not None and version > ceiling:
                lines.append(f"{name}: newer than bundled {family[:-1]} models")
                disagree_both = True
            else:
                lines.append(f"notice: {name}: not newer than bundled {family[:-1]} models")

    if not lines:
        lines.append("bundled prices match the datasets that were checked")
    return (1 if disagree_both else 0), lines


def main(argv=None):
    parser = argparse.ArgumentParser(description="Compare bundled prices with public datasets.")
    parser.add_argument("--litellm", help="read LiteLLM prices from this file instead of downloading")
    parser.add_argument("--models-dev", help="read models.dev prices from this file instead of downloading")
    parser.add_argument("--today", help="YYYY-MM-DD used for dated bundled changes")
    args = parser.parse_args(argv)
    bundled = load_json(BUNDLED)

    def load_source(path, url):
        if path:
            return load_json(path)
        try:
            return download(url)
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError):
            return None

    litellm = load_source(args.litellm, LITELLM_URL)
    models_dev = load_source(args.models_dev, MODELS_DEV_URL)
    code, lines = check(bundled, litellm, models_dev, args.today)
    for line in lines:
        print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
