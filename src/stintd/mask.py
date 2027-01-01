"""Mask secrets before any content leaves the machine.

Masking is never perfect, so content still stays off until the user turns it on.
Every regular expression here is linear-time so a large or strange transcript
cannot stall the service.
"""

import base64
import json
import re

REDACTED = "[REDACTED]"
MAX_CONTENT_CHARS = 16_384
MAX_TITLE_CHARS = 256
# Scan past the truncation point so a secret straddling it is still masked.
SCAN_MARGIN = 4_096
# Nothing after this is looked at, so sources need not keep more. The extra one shows that there was more.
READ_CHARS = MAX_CONTENT_CHARS + SCAN_MARGIN + 1
TRUNCATED = "\n… [truncated]"

# PEM private keys, both whole and cut off before their footer.
_PEM = (
    re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----"),
    re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----[A-Za-z0-9+/=\s\\→]{16,}"),
)

# Tokens and keys with recognisable prefixes or shapes.
_TOKENS = (
    # Anthropic, OpenAI, xAI
    re.compile(r"sk-ant-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9]{32,}\b"),
    re.compile(r"(?<![A-Za-z0-9])xai-[A-Za-z0-9_-]{20,}"),
    # GitHub, GitLab
    re.compile(r"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"(?<![A-Za-z0-9])gl(?:pat|rt|oft)-[A-Za-z0-9_-]{20,}"),
    # AWS, Google
    re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b"),
    re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}"),
    re.compile(r"(?<![A-Za-z0-9])ya29\.[0-9A-Za-z_-]{20,}"),
    # Slack, Stripe, Grafana
    re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[0-9A-Za-z-]{10,}"),
    re.compile(r"https://hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]+"),
    re.compile(r"(?<![A-Za-z0-9])(?:[sr]k_(?:live|test)|whsec)_[0-9A-Za-z]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])gl(?:sa|c)_[A-Za-z0-9_=-]{20,}"),
    # npm, PyPI, Hugging Face, SendGrid, Linear, Tailscale, Vault, DigitalOcean, age
    re.compile(r"(?<![A-Za-z0-9])(?:npm|hf)_[A-Za-z0-9]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])pypi-[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])lin_api_[A-Za-z0-9]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])tskey-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])hvs\.[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])do[por]_v1_[a-f0-9]{64}\b"),
    re.compile(r"(?<![A-Za-z0-9])age-secret-key-1[a-z0-9]{20,}", re.IGNORECASE),
    # The token of stintd's own receiver, see settings.new_receiver_token(). It may follow a %20.
    re.compile(r"stintd_otlp_[A-Za-z0-9_-]{40,}"),
    # JWTs
    re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
)

_TOKEN_WORDS = (
    ("sk-ant-",), ("sk-",), ("sk-",), ("xai-",), ("gh", "github_pat_"), ("gl",), ("akia", "asia", "abia", "acca"),
    ("aiza",), ("ya29.",), ("xox",), ("hooks.slack.com",), ("k_live_", "k_test_", "whsec_"), ("glsa_", "glc_"),
    ("npm_", "hf_"), ("pypi-",), ("sg.",), ("lin_api_",), ("tskey-",), ("hvs.",), ("_v1_",), ("age-secret-key-",),
    ("stintd_otlp_",), ("eyj",),
)

# Text is often JSON or shell inside a JSON string, so a quote can have backslashes before it.
_QUOTE = r"""\\{0,8}["']"""
# A backslash that belongs to a closing quote is not part of a value.
_BACKSLASH = r"""\\(?!\\{0,8}["'])"""
# What is inside quotes, up to the same quote or the end of the line. Group `quote` must be open.
_INSIDE = r"(?P<value>(?:(?!(?P=quote))(?:\\.|[^\\\r\n])){4,})(?P<end>(?P=quote)|\\?(?=[\r\n]|\Z))"

# scheme://user:password@host, where the user can be empty
_URL_PASSWORD = re.compile(
    r"((?<![A-Za-z0-9+.-])[a-zA-Z][a-zA-Z0-9+.-]{1,15}://[^/\s:@\"'<>]{0,128}:)([^/\s@\"'<>]{1,256})(@)"
)

# HTTP authentication headers and scheme tokens. OTEL_EXPORTER_OTLP_HEADERS has %20 for a space.
_HEADERS = (
    re.compile(
        rf"""(?i)(\b(?:authorization|proxy-authorization)(?:{_QUOTE})?\s*[:=]\s*(?:{_QUOTE})?"""
        rf"""(?:bearer|basic|token|digest|apikey)(?:\s|%20)+)((?:[^\s"',;}}{{\\]|{_BACKSLASH})+)"""
    ),
    re.compile(r"(?i)(\bBearer(?:\s|%20)+)([A-Za-z0-9._~+/=-]{16,})"),
    re.compile(
        rf"""(?i)(\b(?:x-api-key|x-auth-token|x-access-token)(?:{_QUOTE})?\s*[:=]\s*(?:{_QUOTE})?)"""
        rf"""((?:[^\s"',;}}{{\\]|{_BACKSLASH}){{8,}})"""
    ),
    re.compile(
        rf"""(?i)(\b(?:x-honeycomb-team|signoz-ingestion-key)(?:{_QUOTE})?\s*[:=]\s*(?:{_QUOTE})?)"""
        rf"""((?:[^\s"',;}}{{\\]|{_BACKSLASH}){{4,}})"""
    ),
    re.compile(
        rf"""(?i)(\b(?:set-)?cookie(?:{_QUOTE})?\s*:\s*(?:{_QUOTE})?)([^\s=;"'\\]{{1,128}}=[^\r\n"'\\]{{4,}})"""
    ),
    # curl -u user:password
    re.compile(
        rf"""(\bcurl\b[^\r\n]{{0,512}}?\s(?:-u|--user)[\s=]*(?:{_QUOTE})?[^\s:"'\\]{{1,128}}:)"""
        rf"""((?:[^\s"'\\]|{_BACKSLASH})+)"""
    ),
)

_HEADER_WORDS = (
    ("authorization",), ("bearer",), ("x-api-key", "x-auth-token", "x-access-token"),
    ("x-honeycomb-team", "signoz-ingestion-key"), ("cookie",), ("curl",),
)

_SECRET_KEY = (
    r"(?:password|passwd|db[_-]?pass|secret|api[_-]?key|apikey|access[_-]?key|private[_-]?key|"
    r"(?:access|refresh|auth|api|bearer|session|bot|oauth|github|gitlab|slack|npm|signing|webhook|client)[_-]"
    r"(?:token|secret|key))"
)
# Without a header name this can also be ordinary English, so what follows is decoded.
_BASIC = re.compile(r"(?i)(\bBasic\s+)([A-Za-z0-9+/]{8,}={0,2})")
# The name of a JSON field whose whole value is secret.
_SECRET_FIELD = re.compile(
    rf"(?i)(?:.{{0,64}}(?:{_SECRET_KEY}|token)|(?:proxy-)?authorization|(?:set-)?cookie|"
    rf"x-honeycomb-team|signoz-ingestion-key)"
)

# Key-value pairs in JSON, .env, YAML, TOML, and shell commands.
# The negative lookbehind keeps scanning linear even on long identifiers.
_BARE_VALUE = rf"""(?P<value>(?:[^\s"'`#,;}}\])<{{\\]|{_BACKSLASH}){{4,}})"""
_QUOTED_ASSIGNMENT = re.compile(
    rf"""(?i)(?P<prefix>(?<![A-Za-z0-9_.-])["']?[A-Za-z0-9_.-]{{0,48}}(?:{_SECRET_KEY}|token)"""
    rf"""(?:{_QUOTE})?\s*[:=]\s*)(?P<quote>{_QUOTE}){_INSIDE}"""
)
_BARE_ASSIGNMENT = re.compile(
    rf"""(?i)(?P<prefix>(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]{{0,48}}{_SECRET_KEY}\s*[:=]\s*){_BARE_VALUE}"""
)
# Only as an environment variable, because code is full of variables called token.
_ENV_TOKEN = re.compile(rf"""(?P<prefix>(?<![A-Za-z0-9_])(?:[A-Z0-9_]{{0,48}}_)?TOKEN\s*[:=]\s*){_BARE_VALUE}""")
_FLAG = r"(?i)(?P<prefix>--(?:password|passwd|token|api-key|secret)(?:=|\s+))"
_QUOTED_FLAG = re.compile(rf"{_FLAG}(?P<quote>{_QUOTE}){_INSIDE}")
_BARE_FLAG = re.compile(rf"""{_FLAG}(?P<value>(?:[^\s"'\\]|{_BACKSLASH}){{4,}})""")

_NOT_A_SECRET = {
    "true", "false", "null", "none", "nil", "undefined", "string", "number", "boolean", "object",
    "required", "optional", "example", "changeme", "placeholder", "redacted", "dummy", "test",
    "secret", "password", "token", "apikey", "api_key", "your_key_here", "your-api-key",
}
# $NAME, $name, ${...}, $(...), {{...}}, and <...>. A real password can start with these characters too.
_REFERENCE = re.compile(r"\$(?:[A-Z_][A-Z0-9_]*|[a-z_][a-z0-9_]*|[0-9])|\$[{(].*|\{\{.*|<[^<>]*>")
_CODE_PREFIXES = ("self.", "this.", "os.", "env.", "process.", "config.", "settings.", "args.", "req.")


def _looks_like_placeholder(value, quoted, after=""):
    """`after` is the character that follows an unquoted value."""
    if value.startswith(REDACTED[:-1]) or len(value) < 4:
        return True
    if _REFERENCE.fullmatch(value):
        return True
    lower = value.lower()
    if lower in _NOT_A_SECRET:
        return True
    if not quoted and (lower.startswith(_CODE_PREFIXES) or ("(" in value and after in tuple(")\"',"))):
        return True
    return False


def _replace_quoted(match):
    if _looks_like_placeholder(match["value"], quoted=True):
        return match.group(0)
    return f"{match['prefix']}{match['quote']}{REDACTED}{match['end']}"


def _replace_bare(match):
    after = match.string[match.end() : match.end() + 1]
    if _looks_like_placeholder(match["value"], quoted=False, after=after):
        return match.group(0)
    return f"{match['prefix']}{REDACTED}"


def _replace_basic(match):
    value = match[2].rstrip("=")
    try:
        decoded = base64.b64decode(value + "=" * (-len(value) % 4)).decode()
    except ValueError:
        return match.group(0)
    return f"{match[1]}{REDACTED}" if ":" in decoded and decoded.isprintable() else match.group(0)


# Each pattern with what to put instead, and lower-case words of which its matches always hold
# one. Looking for those first is many times faster, because most text has no secrets.
_KEEP_PREFIX = rf"\1{REDACTED}"
_KEY_WORDS = ("pass", "secret", "key", "token")
_STEPS = (
    *((pattern, REDACTED, ("private key",)) for pattern in _PEM),
    *zip(_TOKENS, (REDACTED,) * len(_TOKENS), _TOKEN_WORDS, strict=True),
    (_URL_PASSWORD, rf"\1{REDACTED}\3", ("://",)),
    *zip(_HEADERS, (_KEEP_PREFIX,) * len(_HEADERS), _HEADER_WORDS, strict=True),
    (_BASIC, _replace_basic, ("basic",)),
    (_QUOTED_ASSIGNMENT, _replace_quoted, _KEY_WORDS),
    (_QUOTED_FLAG, _replace_quoted, ("--",)),
    (_BARE_ASSIGNMENT, _replace_bare, _KEY_WORDS),
    (_ENV_TOKEN, _replace_bare, ("token",)),
    (_BARE_FLAG, _replace_bare, ("--",)),
)


def mask(text):
    """Replace secrets that look like keys, tokens, or passwords."""
    if not text:
        return text
    lower = text.lower()
    for pattern, replacement, words in _STEPS:
        if any(word in lower for word in words):
            text = pattern.sub(replacement, text)
    return text


def _cut(masked, limit):
    """Shorten masked text whose end was already missing.

    The end may hold half a secret, which nothing recognises. Masking can shorten the
    text and bring that end below the limit, so always leave the margin out.
    """
    return masked[: max(0, min(limit, len(masked) - SCAN_MARGIN))] + TRUNCATED


def prepare(text, limit=MAX_CONTENT_CHARS):
    """Mask secrets and cap length before text leaves the machine."""
    if not text:
        return None
    if len(text) > limit + SCAN_MARGIN:
        return _cut(mask(text[: limit + SCAN_MARGIN]), limit)
    masked = mask(text)
    return masked[:limit] + TRUNCATED if len(masked) > limit else masked


def _mask_value(value, limit, secret=False):
    """Mask every string in decoded JSON. `secret` means the field's name says it is one."""
    if isinstance(value, str):
        if secret and not _looks_like_placeholder(value, quoted=True):
            return REDACTED
        return prepare(value, limit) or value
    if isinstance(value, list):
        return [_mask_value(item, limit, secret) for item in value]
    if isinstance(value, dict):
        return {
            mask(key): _mask_value(item, limit, _SECRET_FIELD.fullmatch(key) is not None)
            for key, item in value.items()
        }
    return value


def prepare_data(text, limit=MAX_CONTENT_CHARS):
    """Like prepare(), for tool data, which is often JSON.

    Each string is masked before it is encoded again, so escaping cannot hide a
    secret and the result is still JSON, unless it is too long.
    """
    if text and text.lstrip()[:1] in ("{", "["):
        try:
            value = json.loads(text)
            masked = _mask_value(value, limit + SCAN_MARGIN)
            if masked != value:
                encoded = json.dumps(masked, separators=(",", ":"), ensure_ascii=False)
                if len(text) > limit + SCAN_MARGIN:
                    return _cut(encoded, limit)
                return encoded[:limit] + TRUNCATED if len(encoded) > limit else encoded
        except (ValueError, RecursionError):
            pass
    return prepare(text, limit)
