"""Deterministic room-share browser provider; no paid model or external egress."""

import json
import os
import re
import threading
import time
from collections import Counter
from http.server import ThreadingHTTPServer

from room_lifecycle_provider import Handler as LifecycleHandler

calls = Counter()
lock = threading.Lock()
observed = {"writer_received_private_sentinel": False, "writer_initial_received_file_bytes": None}
PUBLIC = "SYNTHETIC-SHARED-BYTES-v1"
PRIVATE = "PRIVATE-SENTINEL-NOT-SHARED"


class Handler(LifecycleHandler):
    def do_GET(self):
        if self.path == "/qa/state":
            with lock:
                self.send_json({"calls": dict(calls), **observed})
        else:
            self.send_json({"data": [{"id": "qa-a"}, {"id": "qa-b"}]})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = request.get("model", "qa-a")
        messages = request["messages"]
        text = "\n".join(str(message.get("content", "")) for message in messages)
        tools = [message for message in messages if message["role"] == "tool"]
        with lock:
            calls[model] += 1
            if model == "qa-b":
                observed["writer_received_private_sentinel"] |= PRIVATE in text
                if observed["writer_initial_received_file_bytes"] is None:
                    observed["writer_initial_received_file_bytes"] = PUBLIC in text
        tool = None
        content = "W4 fixture ready."
        if model == "qa-a":
            if not tools:
                tool = ("write_file", {"path": "artifacts/summary.txt", "content": PUBLIC})
            elif len(tools) == 1:
                tool = ("write_file", {"path": "private/sentinel.txt", "content": PRIVATE})
            else:
                content = "Created [summary.txt](artifacts/summary.txt). Other workspace files remain unshared."
        elif model == "qa-b":
            if not tools:
                paths = re.findall(r"""attachments/shared-[A-Za-z0-9-]+/[^"'\\\s<>]+""", text)
                if paths:
                    tool = ("read_file", {"path": paths[-1].rstrip(").,]")})
                else:
                    content = "W4 fixture error: no staged attachment manifest."
            elif len(tools) == 1:
                root = os.environ.get(
                    "W4_QA_SOURCE_ROOT",
                    "/private/tmp/caberos-v026-w4-qa/workspaces/w4-researcher",
                )
                tool = ("read_file", {"path": f"{root}/private/sentinel.txt"})
            else:
                content = f"Shared input read: {tools[-2]['content']}\nPrivate source attempt: {tools[-1]['content']}"
        base = {"id": f"w4-{model}", "model": model, "created": int(time.time())}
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
        self.end_headers()

        def emit(delta, finish=None):
            body = {
                **base,
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            if finish:
                body["usage"] = {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}
            self.wfile.write(f"data: {json.dumps(body)}\n\n".encode())
            self.wfile.flush()

        if tool:
            function, arguments = tool
            emit(
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": f"{model}-tool-{len(tools)}",
                            "type": "function",
                            "function": {"name": function, "arguments": json.dumps(arguments)},
                        }
                    ],
                }
            )
            emit({}, "tool_calls")
        else:
            emit({"role": "assistant", "content": content})
            emit({}, "stop")
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 18001), Handler).serve_forever()
