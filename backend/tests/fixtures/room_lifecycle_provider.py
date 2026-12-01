"""Disposable deterministic provider for room lifecycle browser QA."""

import json
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

calls = Counter()
gates = {}
lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send_json(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/qa/release":
            key = parse_qs(url.query)["key"][0]
            with lock:
                gates.setdefault(key, threading.Event()).set()
            self.send_json({"released": key})
        elif url.path == "/qa/state":
            with lock:
                self.send_json(dict(calls))
        else:
            self.send_json({"data": [{"id": "qa-a"}, {"id": "qa-b"}]})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = request.get("model", "qa-a")
        messages = request["messages"]
        tools = [message for message in messages if message["role"] == "tool"]
        with lock:
            calls[model] += 1
        text = " ".join(
            str(message.get("content", "")) for message in messages if message["role"] == "user"
        )
        tool_call = None
        content = f"{model}: completed independently."
        held = False
        if "W3-STREAM" in text:
            content = f"{model}: checkpoint before gateway crash."
            held = True
        elif "W3-MULTI" in text and not tools:
            tool_call = (
                "multi",
                "agent_ask_user",
                {
                    "question": "Choose QA environments",
                    "options": ["dev", "staging"],
                    "multi_select": True,
                },
            )
        elif "W3-RECOVERY" in text and not tools and model == "qa-b":
            tool_call = ("question", "agent_ask_user", {"question": "Pending at restart?"})
        elif "W3-CONTROLS" in text or "W3-RESTART" in text or "W3-RECOVERY" in text:
            if not tools:
                tool_call = ("clock", "datetime_now", {})
            elif model == "qa-b" and len(tools) == 1 and "W3-RESTART" not in text:
                tool_call = (
                    "question",
                    "agent_ask_user",
                    {
                        "question": "Which QA environment?",
                        "options": ["dev", "staging"],
                    },
                )
            elif model == "qa-a":
                content = "qa-a: partial output preserved before Stop."
                held = True
        elif "W3-ORDER" in text and model == "qa-a":
            content = "qa-a: first recipient completes second."
            held = True

        base = {
            "id": f"chatcmpl-{model}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
        }
        if not request.get("stream"):
            self.send_json(
                {
                    **base,
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                }
            )
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        def emit(delta, finish=None):
            chunk = {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            if finish:
                chunk["usage"] = {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()

        try:
            if tool_call:
                name, function, args = tool_call
                emit(
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": f"{model}-{name}",
                                "type": "function",
                                "function": {"name": function, "arguments": json.dumps(args)},
                            }
                        ],
                    }
                )
                emit({}, "tool_calls")
            else:
                emit({"role": "assistant", "content": content})
                if held:
                    phase = (
                        "order"
                        if "W3-ORDER" in text
                        else ("stream" if "W3-STREAM" in text else "controls")
                    )
                    key = f"{model}:{phase}"
                    with lock:
                        gate = gates.setdefault(key, threading.Event())
                    gate.wait(timeout=180)
                emit({}, "stop")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 18001), Handler).serve_forever()
