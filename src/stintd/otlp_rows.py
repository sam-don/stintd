"""Turn received OpenTelemetry records into rows that otlp_source.py can read as events.

Names follow https://github.com/open-telemetry/semantic-conventions-genai at 984cd33.
Agents that put their tokens under names of their own have a small table here:

- Claude Code: https://code.claude.com/docs/en/monitoring-usage
- Codex: codex-rs/otel/src/events/session_telemetry.rs in https://github.com/openai/codex
- Gemini CLI: docs/cli/telemetry.md in https://github.com/google-gemini/gemini-cli

Only the attributes named here are kept. What an agent does not say stays unknown.
"""

import hashlib
import json
import re
import shlex

from stintd.inputs import HELPER, default_input
from stintd.mask import prepare, prepare_data
from stintd.otlp import SCOPE
from stintd.otlp_in import finite
from stintd.session import ALIASES
from stintd.transcript import as_json_text, clip

MILLISECOND = 1_000_000
DAY = 86_400 * 1_000_000_000
# More than this in one request is a mistake, and SQLite cannot hold every number.
MAX_COUNT = 10**12
MAX_NAME = 256
# The agent's name becomes a metric label.
MAX_AGENT = 64
UNKNOWN = "unknown"
# Ids that stintd made itself, so that they are not sent on as the agent's.
MADE = "otlp:"
CODEX = re.compile(r"codex(_cli_rs|_exec|_vscode|[-_](cli|tui|app[-_]server))?")
NAMES = {"claude-code": "claude", "claude-code-desktop": "claude", **ALIASES}
# What the names of an agent's own spans and events start with.
PREFIXES = {"claude_code.": "claude", "codex.": "codex", "gemini_cli.": "gemini-cli"}

OPERATIONS = {
    "chat": "model_call", "generate_content": "model_call", "text_completion": "model_call",
    "embeddings": "model_call", "invoke_agent": "turn", "execute_tool": "tool_call",
}
# Calls that Gemini CLI makes for itself, by the name in its log events. Its files have only the calls of a
# conversation, which are "main" and "subagent". Others count with the files only if they are listed here.
# From packages/core/src/telemetry/llmRole.ts in version 0.74.1.
GEMINI_HELPERS = frozenset(f"utility_{role}" for role in (
    "tool", "compressor", "summarizer", "router", "loop_detector", "next_speaker", "edit_corrector", "autocomplete",
    "fast_ack_helper", "state_snapshot_processor",
))
# Its safety checker calls itself a subagent, but has no conversation, and so no file. These are its prompt ids.
GEMINI_CHECKS = frozenset({"conseca-policy-generation", "conseca-policy-enforcement"})
INFERENCE_EVENT = "gen_ai.client.inference.operation.details"
# Token histograms, with the kind of token, or None when an attribute says it.
TOKEN_METRICS = {
    "gen_ai.client.token.usage": None,
    "gen_ai.client.inference.operation.input_tokens": "input",
    "gen_ai.client.inference.operation.output_tokens": "output",
}
CLAUDE_SPANS = {
    "claude_code.interaction": "turn", "claude_code.llm_request": "model_call", "claude_code.tool": "tool_call",
}


def count(value):
    """A number of tokens or milliseconds, or None. Some agents send numbers as text."""
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 13:
        value = int(value)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if type(value) is int and 0 <= value <= MAX_COUNT else None


def name(value, limit=MAX_NAME):
    """A short name on one line, or None."""
    if not isinstance(value, str):
        return None
    return "".join(c for c in value[: limit * 2] if c.isprintable()).strip()[:limit].rstrip() or None


def agent_of(record, *names):
    """Which agent sent a record. Its own span and event names win over a service name the user chose."""
    for text in names:
        for prefix, agent in PREFIXES.items():
            if isinstance(text, str) and text.startswith(prefix):
                return agent
    service = name(record.resource.get("service.name"), MAX_AGENT)
    if service is None or service.startswith("unknown_service"):
        return UNKNOWN
    return "codex" if CODEX.fullmatch(service) else NAMES.get(service, service)


def _hash(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:32]


# Tokens are written as [input, cache read, 5-minute writes, 1-hour writes, output, reasoning]. When it is not
# known how long the cache keeps what was written, all of it is in the 5-minute place and the 1-hour place is None.


def _buckets(total, output, read, write, reasoning):
    """Tokens when the input includes what the cache served, or None if the numbers disagree."""
    if total is None or output is None:
        return None
    fresh = total - (read or 0) - (write or 0)
    if fresh < 0:
        return None
    if reasoning is not None and reasoning > output:
        reasoning = None
    return [fresh, read or 0, write or 0, None if write else 0, output, reasoning]


def _tokens(get):
    write = count(get("gen_ai.usage.cache_write.input_tokens"))
    if write is None:
        write = count(get("gen_ai.usage.cache_creation.input_tokens"))
    output = count(get("gen_ai.usage.output_tokens"))
    if output is None and get("gen_ai.operation.name") == "embeddings":
        output = 0
    return _buckets(
        count(get("gen_ai.usage.input_tokens")), output, count(get("gen_ai.usage.cache_read.input_tokens")), write,
        count(get("gen_ai.usage.reasoning.output_tokens")),
    )


def _claude_tokens(get):
    fresh, output = count(get("input_tokens")), count(get("output_tokens"))
    if fresh is None or output is None:
        return None
    write = count(get("cache_creation_tokens")) or 0
    short, long = count(get("cache_creation_5m_tokens")) or 0, count(get("cache_creation_1h_tokens")) or 0
    # Spans have only the total. In log records both durations are zero when the API did not report them.
    if short + long != write:
        short, long = write, None
    return [fresh, count(get("cache_read_tokens")) or 0, short, long, output, None]


def _gemini_tokens(get):
    prompt, answer = count(get("input_token_count")), count(get("output_token_count"))
    if prompt is None or answer is None:
        return None
    thoughts = count(get("thoughts_token_count"))
    # Gemini counts thinking, and what its own tools read, apart from the answer and the prompt.
    return _buckets(prompt + (count(get("tool_token_count")) or 0), answer + (thoughts or 0),
                    count(get("cached_content_token_count")), 0, thoughts)


def _first(value):
    value = value[0] if isinstance(value, list) and value else value
    return name(value, 64)


def _false(value):
    return value is False or value == "false"


# Content


def _messages(value, role=None):
    """The text in GenAI messages, which come as JSON text or as values. With `role`, only the last such message."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    if not isinstance(value, list):
        return None
    texts = []
    for message in value:
        if not isinstance(message, dict) or (role and message.get("role") != role):
            continue
        parts = message.get("parts")
        found = [
            part["content"] for part in (parts if isinstance(parts, list) else [])
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("content"), str)
        ]
        if found:
            texts = [*([] if role else texts), "\n".join(found)]
    return "\n\n".join(texts) or None


def _content(mode, **texts):
    """Masked content that `mode` allows. By default there is none, so none reaches the disk."""
    kept = {}
    for key, value in texts.items():
        tool = key in ("tool_input", "tool_output")
        if value is None or mode == "metadata_only" or (tool and mode != "full"):
            continue
        text = prepare_data(as_json_text(value)) if tool else prepare(clip(value) if isinstance(value, str) else None)
        if text:
            kept[key] = text
    return {"content": kept} if kept else {}


def _shown(value):
    return value if isinstance(value, str) and value != "<REDACTED>" else None


# Rows


def _model_call(get, mode):
    return {
        "kind": "model_call",
        "model": name(get("gen_ai.response.model")) or name(get("gen_ai.request.model")),
        "provider": name(get("gen_ai.provider.name"), 64) or name(get("gen_ai.system"), 64),
        "tokens": _tokens(get),
        "stop": _first(get("gen_ai.response.finish_reasons")),
        "response": name(get("gen_ai.response.id")),
        **_content(mode, output=_messages(get("gen_ai.output.messages"))),
    }


def _claude_call(get, mode):
    micros = count(get("cost_usd_micros"))
    return {
        "kind": "model_call",
        "model": name(get("model")),
        "tokens": _claude_tokens(get),
        "stop": name(get("stop_reason"), 64),
        "response": name(get("request_id")),
        "fast": get("speed") == "fast",
        # Only used when stintd has no price for the model.
        "cost": micros * 1000 if micros else None,
        "subagent": name(get("agent_id")),
        **_content(mode, output=_shown(get("response.model_output"))),
    }


def _session(get):
    return name(get("gen_ai.conversation.id")) or name(get("session.id"))


def _span_row(span, agent, mode):
    """The row for a span, or None when it is not about a model, an agent, or a tool."""
    get, failed = span.attributes.get, span.failed or "error.type" in span.attributes
    row = {"session": _session(get), "error": failed}
    if agent == "claude" and span.name.startswith("claude_code."):
        kind = CLAUDE_SPANS.get(span.name)
        row["error"] = failed or _false(get("success"))
        row["entry"] = name(get("app.entrypoint"), 40)
        if kind == "model_call":
            return {**row, **_claude_call(get, mode)}
        if kind == "tool_call":
            texts = _content(mode, tool_input=get("tool_input"), tool_output=_shown(get("new_context")))
            return {**row, "kind": kind, "name": name(get("tool_name")) or UNKNOWN, **texts}
        if kind == "turn":
            return {**row, "kind": kind, **_content(mode, prompt=_shown(get("user_prompt")))}
        return None
    operation = get("gen_ai.operation.name")
    kind = OPERATIONS.get(operation) if isinstance(operation, str) else None
    if kind == "model_call":
        return {**row, **_model_call(get, mode)}
    if kind == "tool_call":
        texts = _content(mode, tool_input=get("gen_ai.tool.call.arguments"), tool_output=get("gen_ai.tool.call.result"))
        return {**row, "kind": kind, "name": name(get("gen_ai.tool.name")) or UNKNOWN, **texts}
    if kind == "turn":
        texts = _content(mode, prompt=_messages(get("gen_ai.input.messages"), "user"))
        return {**row, "kind": kind, "root": get("gen_ai.agent.invocation.root") is True, **texts}
    return None


def _event_name(log):
    """What a log record is about. Claude Code leaves out its prefix in the attribute, but not in the body."""
    for text in (log.name, log.attributes.get("event.name"), log.body):
        if isinstance(text, str) and text:
            return text.removeprefix("claude_code.")
    return ""


def _log_row(log, agent, mode):
    get, event = log.attributes.get, _event_name(log)
    row = {"session": _session(get), "error": False}
    if agent == "claude":
        row.update(turn=name(get("prompt.id")), entry=name(get("app.entrypoint"), 40), took=count(get("duration_ms")))
        if event in ("api_request", "api_error"):
            row["error"] = event == "api_error" or get("request_status") == "failed"
            return {**row, **_claude_call(get, mode)}
        if event == "tool_result":
            row["error"] = _false(get("success"))
            return {**row, "kind": "tool_call", "name": name(get("tool_name")) or UNKNOWN,
                    **_content(mode, tool_input=get("tool_input"))}
        return None
    if agent == "codex":
        row.update(session=name(get("conversation.id")), took=count(get("duration_ms")))
        if event == "codex.sse_event" and get("event.kind") == "response.completed":
            tokens = _buckets(
                count(get("input_token_count")), count(get("output_token_count")), count(get("cached_token_count")),
                count(get("cache_write_token_count")), count(get("reasoning_token_count")),
            )
            return {**row, "kind": "model_call", "model": name(get("model")), "tokens": tokens,
                    "error": get("error.message") is not None}
        if event == "codex.tool_result":
            row["error"] = _false(get("success"))
            return {**row, "kind": "tool_call", "name": name(get("tool_name")) or UNKNOWN,
                    **_content(mode, tool_input=get("arguments"), tool_output=get("output"))}
        return None
    if agent == "gemini-cli":
        # It also logs INFERENCE_EVENT for the same request, without cached and thinking tokens.
        if event != "gemini_cli.api_response":
            return None
        role, prompt = name(get("role")), name(get("prompt_id"))
        return {**row, "kind": "model_call", "turn": prompt, "took": count(get("duration_ms")),
                "helper": role in GEMINI_HELPERS or role == "subagent" and prompt in GEMINI_CHECKS,
                "model": name(get("model")), "tokens": _gemini_tokens(get), "stop": _first(get("finish_reasons")),
                **_content(mode, output=get("response_text"))}
    if event != INFERENCE_EVENT:
        return None
    return {**row, **_model_call(get, mode), "error": "error.type" in log.attributes}


class Batch:
    """The rows of one request, and what was left out of it."""

    def __init__(self, inputs, mode, now_ns):
        # {agent: input} as chosen by the user.
        self.inputs, self.mode, self.now_ns = inputs, mode, now_ns
        # (signal, file name) -> rows
        self.files = {}
        # Spans that say nothing themselves, but may connect others: trace id -> rows.
        self.links = {}
        self.rejected = 0
        self.reasons = []

    def reject(self, reason):
        self.rejected += 1
        if reason not in self.reasons and len(self.reasons) < 5:
            self.reasons.append(reason)

    @property
    def message(self):
        return "; ".join(self.reasons)

    def chosen(self, agent):
        return self.inputs.get(agent) or default_input(agent)

    def wanted(self, signal, agent):
        """Whether this signal is the one input that counts for the agent."""
        chosen = self.chosen(agent)
        if chosen == signal:
            return True
        where = "is not counted" if chosen == "off" else f"is counted from its {chosen}"
        self.reject(f"{agent} {where}, not from {signal}. To change that, run `stintd config input set {shlex.quote(agent)} {signal}`")
        return False

    def timed(self, start_ns, end_ns):
        if 0 < start_ns <= end_ns <= self.now_ns + DAY:
            return True
        self.reject("a time is missing or not possible")
        return False

    def add(self, signal, records):
        # What stintd itself sent must not come back as new activity.
        records = [r for r in records if r.scope != SCOPE["name"] and r.resource.get("service.name") != "stintd"]
        {"traces": self._traces, "logs": self._logs, "metrics": self._metrics}[signal](records)

    def _traces(self, spans):
        for span in spans:
            agent = agent_of(span, span.name)
            row = _span_row(span, agent, self.mode)
            tree = {"span": span.span_id, "parent": span.parent_id}
            if row is None:
                if span.trace_id and span.span_id:
                    self.links.setdefault(span.trace_id, []).append({"kind": "link", **tree})
                continue
            if not span.trace_id or not span.span_id:
                self.reject("a trace or span id is missing")
            elif self.wanted("traces", agent) and self.timed(span.start_ns, span.end_ns):
                self.files.setdefault(("traces", span.trace_id), []).append({
                    **row, **tree, "agent": agent, "trace": span.trace_id, "start": span.start_ns, "end": span.end_ns,
                    "id": f"{MADE}{span.trace_id}-{span.span_id}",
                })
            else:
                self.links.setdefault(span.trace_id, []).append({"kind": "link", **tree})

    def _logs(self, logs):
        for log in logs:
            agent = agent_of(log, log.name, log.attributes.get("event.name"), log.body)
            row = _log_row(log, agent, self.mode)
            if row is None:
                continue
            helper = row.pop("helper", None)
            if helper is not None and self.chosen(agent) == "files":
                if not helper:
                    self.reject(f"{agent} is counted from its files, and from logs only the calls that the files do not have")
                    continue
                # The files have its turn, but under an id that the event does not know.
                row["turn"] = None
            elif not self.wanted("logs", agent):
                continue
            # Agents log a request when it ends.
            start = max(1, log.end_ns - (row.pop("took", None) or 0) * MILLISECOND) if log.end_ns else 0
            if self.timed(start, log.end_ns):
                # An exporter that got no answer sends the same record again, so what is in it is its id.
                made = _hash(agent, log.resource.get("service.instance.id"), log.end_ns, log.trace_id, log.name,
                             log.body, log.attributes)
                self.files.setdefault(("logs", _hash(agent, row["session"] or log.end_ns // DAY)), []).append(
                    {**row, "agent": agent, "start": start, "end": log.end_ns, "id": f"{HELPER if helper else MADE}{made}"})

    def _metrics(self, points):
        """One row for the input and output tokens of the same requests.

        The two may come in separate requests, so the id says nothing about which of them a row has.
        What it does not have is None, and otlp_source.py puts the rows together.
        """
        groups = {}
        for point in points:
            if point.name not in TOKEN_METRICS:
                continue
            kind = TOKEN_METRICS[point.name] or point.attributes.get("gen_ai.token.type")
            agent = agent_of(point)
            if kind not in ("input", "output") or not self.wanted("metrics", agent):
                continue
            if not point.delta:
                self.reject("running totals cannot be split into requests. "
                            "Set OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=delta where the agent runs")
                continue
            total = count(round(point.sum)) if finite(point.sum) else None
            calls = count(point.count)
            if not calls or total is None:
                continue
            start = point.start_ns or point.end_ns
            if self.timed(start, point.end_ns):
                attributes = {k: v for k, v in point.attributes.items() if k != "gen_ai.token.type"}
                family = point.name.removesuffix("input_tokens").removesuffix("output_tokens")
                key = _hash(agent, point.resource, attributes, family, start, point.end_ns)
                groups.setdefault(key, (agent, attributes, start, point.end_ns, {}))[-1][kind] = total, calls
        for key, (agent, attributes, start, end, kinds) in groups.items():
            row = _model_call(attributes.get, self.mode)
            (read, asked), (written, answered) = kinds.get("input", (None, 0)), kinds.get("output", (None, 0))
            if written is None and attributes.get("gen_ai.operation.name") == "embeddings":
                # There never is an output to wait for.
                written = 0
            row.update(tokens=[read, 0, 0, 0, written, None], calls=max(asked, answered), unpriced=True, session=None,
                       error="error.type" in attributes)
            self.files.setdefault(("metrics", _hash(agent, end // DAY)), []).append(
                {**row, "agent": agent, "start": start, "end": end, "id": f"{MADE}{key}"})
