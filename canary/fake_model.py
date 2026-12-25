"""A stand-in for the model APIs, so agents can run without an account or a cost.

It speaks just enough of the Anthropic, OpenAI and Gemini APIs. A request that offers a
shell tool is told to run COMMAND. When the result comes back, the answer is REPLY.
Every answer claims the same tokens, so what stintd reads can be checked exactly.
"""

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count

REPLY = "The canary is well."
# Long enough to see the agent working in `stintd status`.
COMMAND = "sleep 4 && echo tweet"
INPUT, CACHED, OUTPUT = 100, 20, 7
SHELLS = {"bash", "shell", "run_command", "run_terminal_command", "run_terminal_cmd"}


def _tools(request):
    """{name: JSON schema} of the tools a request offers, in any of the three formats."""
    found = {}
    for tool in request.get("tools") or []:
        for one in tool.get("functionDeclarations") or [tool.get("function") or tool]:
            schema = one.get("input_schema") or one.get("parameters") or one.get("parametersJsonSchema") or {}
            found[one.get("name")] = schema
    return found


def _arguments(schema):
    """Fill in what the tool requires, whatever the agent calls it."""
    values = {}
    for name, about in (schema.get("properties") or {}).items():
        kind = str(about.get("type", "string")).lower()
        if name.lower() in ("command", "commandline"):
            values[name] = COMMAND
        elif name not in (schema.get("required") or []):
            continue
        elif about.get("enum"):
            values[name] = about["enum"][0]
        elif kind in ("integer", "number"):
            values[name] = 10_000
        elif kind == "boolean":
            values[name] = False
        else:
            values[name] = "/tmp" if "cwd" in name.lower() else "canary"
    return values


def _has_result(request):
    """Whether the conversation holds the result of a tool."""
    for message in request.get("messages") or request.get("contents") or []:
        if message.get("role") == "tool":
            return True
        parts = message.get("content") or message.get("parts")
        for part in parts if isinstance(parts, list) else []:
            if isinstance(part, dict) and (part.get("type") == "tool_result" or "functionResponse" in part):
                return True
    return False


def _anthropic(number, model, call):
    usage = {"input_tokens": INPUT, "cache_read_input_tokens": CACHED, "cache_creation_input_tokens": 0, "output_tokens": 1}
    if call:
        block, delta = {"type": "tool_use", "id": f"toolu_{number}", "name": call[0], "input": {}}, \
                       {"type": "input_json_delta", "partial_json": json.dumps(call[1])}
    else:
        block, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": REPLY}
    events = [
        {"type": "message_start", "message": {
            "id": f"msg_{number}", "type": "message", "role": "assistant", "model": model, "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": usage}},
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use" if call else "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": OUTPUT}},
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


def _openai(number, model, call):
    delta = {"role": "assistant", "content": None if call else REPLY}
    if call:
        delta["tool_calls"] = [{"index": 0, "id": f"call_{number}", "type": "function",
                                "function": {"name": call[0], "arguments": json.dumps(call[1])}}]
    chunk = {"id": f"chatcmpl-{number}", "object": "chat.completion.chunk", "created": 1, "model": model}
    usage = {"prompt_tokens": INPUT + CACHED, "completion_tokens": OUTPUT, "total_tokens": INPUT + CACHED + OUTPUT,
             "prompt_tokens_details": {"cached_tokens": CACHED}}
    chunks = [
        {**chunk, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if call else "stop"}]},
        {**chunk, "choices": [], "usage": usage},
    ]
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


def _gemini(number, model, call):
    part = {"functionCall": {"id": f"call_{number}", "name": call[0], "args": call[1]}} if call else {"text": REPLY}
    return {
        "candidates": [{"index": 0, "finishReason": "STOP", "content": {"role": "model", "parts": [part]}}],
        "usageMetadata": {"promptTokenCount": INPUT + CACHED, "cachedContentTokenCount": CACHED,
                          "candidatesTokenCount": OUTPUT, "totalTokenCount": INPUT + CACHED + OUTPUT},
        "modelVersion": model, "responseId": f"response_{number}",
    }


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def answer(self, body, kind="application/json"):
        body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self.server.requests.append(f"{self.command} {self.path}")
        self.answer({"object": "list", "data": [], "models": []})

    do_HEAD = do_GET

    def do_POST(self):
        self.server.requests.append(f"POST {self.path}")
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            request = json.loads(body)
        except ValueError:
            request = None
        path = self.path.partition("?")[0]
        if not isinstance(request, dict):
            return self.answer({})
        tools = _tools(request)
        shell = next((name for name in tools if str(name).lower() in SHELLS), None)
        call = (shell, _arguments(tools[shell])) if shell and not _has_result(request) else None
        number, model = next(self.server.numbers), request.get("model") or path.rpartition("/")[2].partition(":")[0]
        if path.endswith("/messages"):
            self.answer(_anthropic(number, model, call), "text/event-stream")
        elif path.endswith("/chat/completions"):
            self.answer(_openai(number, model, call), "text/event-stream")
        elif path.endswith(":streamGenerateContent"):
            self.answer(f"data: {json.dumps(_gemini(number, model, call))}\n\n", "text/event-stream")
        elif path.endswith(":generateContent"):
            self.answer(_gemini(number, model, call))
        else:
            self.answer({"input_tokens": INPUT, "totalTokens": INPUT})


@contextmanager
def running():
    """Yield (address, list of requests so far)."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.requests, server.numbers = [], count(1)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", server.requests
    finally:
        server.shutdown()
        server.server_close()
