"""A fake Anthropic Messages API for zero-token tests (spike 6): streams a short text answer, and answers the
background state-summary call with the JSON object it asks for. Logs request metadata, never auth values.

`tool(request) -> {"name", "input"} | None` scripts a tool call: when it returns one for a streamed request, the
answer is that tool_use instead of text. Each logged request keeps the text of its last message's tool_results
and `mcp_tools`, every MCP tool name the request mentions (offered or listed as deferred).

A compaction request (`/compact` or auto-compaction, 2.1.332) gets the `<analysis>`/`<summary>` answer Claude parses,
after `compact_delay` seconds."""
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SUMMARY_MARKER = "THE FOUR STATES"
COMPACT_MARKER = "CRITICAL: Respond with TEXT ONLY"  # the first line of Claude's compaction request


def _text(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(b.get("text", "") for b in c if isinstance(b, dict))
    return ""


class FakeApi:
    def __init__(self, reply="FAKE-OK", summary_state="done", tool=None):
        self.reply, self.summary_state, self.requests, self.tool = reply, summary_state, [], tool
        self.compact_delay = 0.0
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _events(self, events):
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                for event, data in events:
                    self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
                    self.wfile.flush()

            def _tool_use(self, msg, call):
                api.calls = getattr(api, "calls", 0) + 1
                block = {"type": "tool_use", "id": f"toolu_fake{api.calls:04d}", "name": call["name"], "input": {}}
                self._events((
                    ("message_start", {"type": "message_start", "message": msg}),
                    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": block}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                             "delta": {"type": "input_json_delta",
                                                       "partial_json": json.dumps(call["input"])}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use",
                                                                          "stop_sequence": None},
                                       "usage": {"output_tokens": 1}}),
                    ("message_stop", {"type": "message_stop"})))

            def do_GET(self):
                self._send(200, {})

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    body = {}
                system = _text(body.get("system"))
                msgs = body.get("messages") or []
                last = _text(msgs[-1].get("content")) if msgs else ""
                content = msgs[-1].get("content") if msgs else None
                results = [_text(b.get("content")) for b in content if isinstance(b, dict)
                           and b.get("type") == "tool_result"] if isinstance(content, list) else []
                raw = json.dumps(body)
                req = {"path": self.path, "stream": bool(body.get("stream")), "model": body.get("model"),
                       "auth": "bearer" if self.headers.get("authorization") else "none",
                       "system": system, "last_user": last, "tool_results": results,
                       "messages": len(msgs),
                       # every non-assistant message: 2.1.332 sends hook context as a mid-conversation system message
                       "mcp_tools": sorted(set(re.findall(r"mcp__\w+?__\w+", raw))),
                       "all_user": "\n".join(_text(m.get("content")) for m in msgs if m.get("role") != "assistant"),
                       "roles": [m.get("role") for m in msgs]}
                api.requests.append(req)
                if not self.path.split("?")[0].endswith("/v1/messages"):
                    return self._send(200, {"input_tokens": 1})
                if SUMMARY_MARKER in system:
                    text = json.dumps({"state": api.summary_state, "detail": "fake", "tempo": "idle",
                                       "output": {"result": "fake"}})
                elif COMPACT_MARKER in req["last_user"]:
                    time.sleep(api.compact_delay)
                    text = "<analysis>fake</analysis>\n<summary>FAKE-SUMMARY of the conversation</summary>"
                else:
                    text = api.reply
                msg = {"id": "msg_fake", "type": "message", "role": "assistant", "model": body.get("model"),
                       "content": [], "stop_reason": None, "stop_sequence": None,
                       "usage": {"input_tokens": 1, "output_tokens": 1}}
                call = api.tool(req) if api.tool and body.get("stream") and SUMMARY_MARKER not in system else None
                if call:
                    return self._tool_use(msg, call)
                if not body.get("stream"):
                    return self._send(200, {**msg, "content": [{"type": "text", "text": text}], "stop_reason": "end_turn"})
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                for event, data in (
                        ("message_start", {"type": "message_start", "message": msg}),
                        ("content_block_start", {"type": "content_block_start", "index": 0,
                                                 "content_block": {"type": "text", "text": ""}}),
                        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                 "delta": {"type": "text_delta", "text": text}}),
                        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn",
                                                                              "stop_sequence": None},
                                           "usage": {"output_tokens": 1}}),
                        ("message_stop", {"type": "message_stop"})):
                    self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
                    self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
