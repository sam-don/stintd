"""A stand-in for the model APIs, so agents can run without an account or a cost.

It speaks just enough of the Anthropic, OpenAI (Chat Completions and Responses) and Gemini
APIs, as a stream or as one JSON object. A request that offers a shell tool is told to run
COMMAND. When the result comes back, the answer is REPLY. Every answer claims the same tokens,
so what stintd reads can be checked exactly.

It is also a proxy that refuses everything, for agents that look for other servers.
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
SHELLS = {"bash", "shell", "run_command", "run_terminal_command", "run_terminal_cmd", "exec_command", "run_shell_command"}


def _tools(request):
    """{name: JSON schema} of the tools a request offers, in any of the three formats."""
    found = {}
    for tool in request.get("tools") or []:
        for one in tool.get("functionDeclarations") or [tool.get("function") or tool]:
            schema = one.get("input_schema") or one.get("parameters") or one.get("parametersJsonSchema") or {}
            found[one.get("name")] = schema
    return found


def _arguments(schema, command, asks, cwd):
    """Fill in what the tool requires, whatever the agent calls it."""
    values = {}
    for name, about in (schema.get("properties") or {}).items():
        kind = str(about.get("type", "string")).lower()
        if name.lower() in ("command", "commandline", "cmd"):
            values[name] = command
        elif asks and "require_escalated" in (about.get("enum") or []):
            # Codex asks the user when the model wants to leave the sandbox.
            values[name] = "require_escalated"
        elif name not in (schema.get("required") or []):
            continue
        elif about.get("enum"):
            values[name] = about["enum"][0]
        elif kind in ("integer", "number"):
            values[name] = 10_000
        elif kind == "boolean":
            values[name] = False
        else:
            values[name] = cwd if "cwd" in name.lower() else "canary"
    return values


def _has_result(request):
    """Whether the conversation holds the result of a tool."""
    messages = request.get("messages") or request.get("contents") or request.get("input")
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "tool" or message.get("type") == "function_call_output":
            return True
        parts = message.get("content") or message.get("parts")
        for part in parts if isinstance(parts, list) else []:
            if isinstance(part, dict) and (part.get("type") == "tool_result" or "functionResponse" in part):
                return True
    return False


def _stream(events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


def _anthropic(number, model, call, stream):
    usage = {"input_tokens": INPUT, "cache_read_input_tokens": CACHED, "cache_creation_input_tokens": 0, "output_tokens": 1}
    if call:
        block, delta = {"type": "tool_use", "id": f"toolu_{number}", "name": call[0], "input": {}}, \
                       {"type": "input_json_delta", "partial_json": json.dumps(call[1])}
    else:
        block, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": REPLY}
    message = {"id": f"msg_{number}", "type": "message", "role": "assistant", "model": model, "content": [],
               "stop_reason": None, "stop_sequence": None, "usage": usage}
    if not stream:
        whole = {**block, "input": call[1]} if call else {**block, "text": REPLY}
        return {**message, "content": [whole], "stop_reason": "tool_use" if call else "end_turn",
                "usage": {**usage, "output_tokens": OUTPUT}}
    return _stream([
        {"type": "message_start", "message": message},
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use" if call else "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": OUTPUT}},
        {"type": "message_stop"},
    ])


def _openai(number, model, call, stream):
    delta = {"role": "assistant", "content": None if call else REPLY}
    if call:
        delta["tool_calls"] = [{"index": 0, "id": f"call_{number}", "type": "function",
                                "function": {"name": call[0], "arguments": json.dumps(call[1])}}]
    chunk = {"id": f"chatcmpl-{number}", "object": "chat.completion.chunk", "created": 1, "model": model}
    usage = {"prompt_tokens": INPUT + CACHED, "completion_tokens": OUTPUT, "total_tokens": INPUT + CACHED + OUTPUT,
             "prompt_tokens_details": {"cached_tokens": CACHED}}
    if not stream:
        for tool in delta.get("tool_calls", ()):
            del tool["index"]
        return {**chunk, "object": "chat.completion", "usage": usage, "choices": [
            {"index": 0, "message": delta, "finish_reason": "tool_calls" if call else "stop"}]}
    chunks = [
        {**chunk, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if call else "stop"}]},
        {**chunk, "choices": [], "usage": usage},
    ]
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


def _responses(number, model, call, stream):
    if call:
        item = {"type": "function_call", "id": f"fc_{number}", "call_id": f"call_{number}", "status": "completed",
                "name": call[0], "arguments": json.dumps(call[1])}
    else:
        item = {"type": "message", "id": f"msg_{number}", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": REPLY, "annotations": []}]}
    response = {"id": f"resp_{number}", "object": "response", "created_at": 1, "model": model, "status": "in_progress", "output": []}
    done = {**response, "status": "completed", "output": [item], "usage": {
        "input_tokens": INPUT + CACHED, "input_tokens_details": {"cached_tokens": CACHED}, "output_tokens": OUTPUT,
        "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": INPUT + CACHED + OUTPUT}}
    if not stream:
        return done
    return _stream([
        {"type": "response.created", "sequence_number": 0, "response": response},
        {"type": "response.output_item.added", "sequence_number": 1, "output_index": 0, "item": {**item, "status": "in_progress"}},
        {"type": "response.output_item.done", "sequence_number": 2, "output_index": 0, "item": item},
        {"type": "response.completed", "sequence_number": 3, "response": done},
    ])


def _gemini(number, model, call):
    part = {"functionCall": {"id": f"call_{number}", "name": call[0], "args": call[1]}} if call else {"text": REPLY}
    return {
        "candidates": [{"index": 0, "finishReason": "STOP", "content": {"role": "model", "parts": [part]}}],
        "usageMetadata": {"promptTokenCount": INPUT + CACHED, "cachedContentTokenCount": CACHED,
                          "candidatesTokenCount": OUTPUT, "totalTokenCount": INPUT + CACHED + OUTPUT},
        "modelVersion": model, "responseId": f"response_{number}",
    }


# How each path answers, as a stream or as one object.
FORMATS = {"/messages": _anthropic, "/chat/completions": _openai, "/responses": _responses}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def answer(self, body, status=200):
        """A string is a stream of events, anything else is JSON."""
        kind = "text/event-stream" if isinstance(body, str) else "application/json"
        body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def refuse(self):
        """Someone wants to reach another server through this one."""
        self.close_connection = True
        self.answer({}, 403)

    def do_GET(self):
        self.server.requests.append(f"{self.command} {self.path}")
        if not self.path.startswith("/"):
            return self.refuse()
        self.answer({"object": "list", "data": [], "models": []})

    do_HEAD = do_GET

    def do_CONNECT(self):
        self.server.requests.append(f"CONNECT {self.path}")
        self.refuse()

    def body(self):
        if "chunked" not in (self.headers.get("Transfer-Encoding") or "").lower():
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))
        pieces = []
        while size := int(self.rfile.readline().split(b";")[0], 16):
            pieces.append(self.rfile.read(size))
            self.rfile.readline()
        # Headers can follow, up to an empty line.
        while self.rfile.readline().strip():
            pass
        return b"".join(pieces)

    def do_POST(self):
        self.server.requests.append(f"POST {self.path}")
        if not self.path.startswith("/"):
            return self.refuse()
        try:
            request = json.loads(self.body())
        except ValueError:
            request = None
        path = self.path.partition("?")[0]
        if not isinstance(request, dict):
            return self.answer({})
        tools = _tools(request)
        shell = next((name for name in tools if str(name).lower() in SHELLS), None)
        call = (shell, _arguments(tools[shell], self.server.command, self.server.asks, self.server.cwd)) if shell and not _has_result(request) else None
        number, model = next(self.server.numbers), request.get("model") or path.rpartition("/")[2].partition(":")[0]
        speak = next((speak for end, speak in FORMATS.items() if path.endswith(end)), None)
        if self.server.fails and (speak or "enerateContent" in path):
            # Not a code that agents try again after.
            self.answer({"type": "error", "error": {"type": "invalid_request_error", "message": "The canary fails."}}, 400)
        elif speak:
            self.answer(speak(number, model, call, bool(request.get("stream"))))
        elif path.endswith(":streamGenerateContent"):
            self.answer(f"data: {json.dumps(_gemini(number, model, call))}\n\n")
        elif path.endswith(":generateContent"):
            self.answer(_gemini(number, model, call))
        else:
            self.answer({"input_tokens": INPUT, "totalTokens": INPUT})


@contextmanager
def running(command=COMMAND, fails=False, asks=False, cwd="/tmp"):
    """Yield (address, list of requests so far).

    With `fails`, the model only answers with errors. With `asks`, it wants to leave the sandbox of the agent.
    `cwd` is the folder for a tool that must have one.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.requests, server.numbers, server.command = [], count(1), command
    server.fails, server.asks, server.cwd = fails, asks, cwd
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", server.requests
    finally:
        server.shutdown()
        server.server_close()
