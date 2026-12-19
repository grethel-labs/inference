"""Stand-ins for what the gateway talks to over HTTPS, for its tests: the engine (llama.cpp's
router API) and the cloud providers (an OpenAI-compatible API, Anthropic's Messages API,
Ollama's /api/chat). Each records the requests it got. Loopback only, no network.
"""

from __future__ import annotations

import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PROVIDER_KEY = "sk-fake-provider-key-123"


class Fake(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, handler: type[BaseHTTPRequestHandler], cert: Path, key: Path) -> None:
        super().__init__(("127.0.0.1", 0), handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        self.socket = context.wrap_socket(self.socket, server_side=True)
        self.seen: list[dict[str, Any]] = []
        self.state: dict[str, Any] = {}
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # a client that hangs up is no failure here

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def close(self) -> None:
        self.shutdown()
        self.server_close()


class Base(BaseHTTPRequestHandler):
    server: Fake

    def log_message(self, *args: Any) -> None:
        pass

    def send(self, code: int, body: Any, kind: str = "application/json") -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self) -> Any:
        size = int(self.headers.get("content-length", 0))
        return json.loads(self.rfile.read(size)) if size else None

    def record(self, body: Any) -> None:
        self.server.seen.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})


class Engine(Base):
    """llama.cpp's router: /models with status, /models/load and /unload, chat."""

    KEY = "e" * 40

    def ok(self) -> bool:
        if self.server.state.get("down"):  # switched off by a test: everything fails
            self.send(503, {"error": {"message": "down"}})
            return False
        if self.headers.get("authorization") != f"Bearer {self.KEY}":
            self.send(401, {"error": {"message": "Invalid API Key"}})
            return False
        return True

    def models(self) -> dict[str, str]:
        return self.server.state.setdefault("models", {"qwen3-0.6b": "loaded", "smollm2-135m-q3": "unloaded"})

    def do_GET(self) -> None:  # noqa: N802
        self.record(None)
        if not self.ok():
            return
        if self.path == "/models":
            self.send(200, {"data": [{"id": k, "status": {"value": v}} for k, v in self.models().items()]})
        elif self.path == "/control/v1/models":
            offered = self.models()
            self.send(200, {"memory_mb": 8192, "gpu": False, "fixed": False, "models": [
                {"id": i, "offered": i in offered, "downloaded": i in offered, "fits": i != "qwen3.6-35b-a3b",
                 "memory_mb": 1024, "size_bytes": 1000, "template": "qwen3",
                 **({"checks": {"result": "passed", "before": {"hugging_face_scan": {"status": "safe"}},
                                "after": {"templates": {"default": {"sha256": "5da44855" + "0" * 56, "flags": []}}}}}
                    if i == "qwen3-0.6b" else {})}
                for i in ("qwen3-0.6b", "qwen3.5-4b", "qwen3.6-35b-a3b")],
                "refused": {"evil": {"state": "failed", "error": "1 bytes after the end of the model data"}}})
        elif self.path == "/control/v1/templates":
            self.send(200, {"templates": [{"name": "chatml", "for": "any", "source": "here"}]})
        elif self.path == "/control/v1/authority" and self.server.state.get("authority"):
            self.send(200, {"ca_pem": self.server.state["authority"]})
        elif self.path == "/health":
            self.send(200, {"status": "ok"})
        else:
            self.send(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:  # noqa: N802
        body = self.body()
        self.record(body)
        if not self.ok():
            return
        models = self.models()
        if self.path == "/control/v1/models" and body.get("repository"):
            if not str(body.get("file", "")).endswith(".gguf"):
                return self.send(400, {"error": "only GGUF files are used; .bin can run code when loaded"})
            self.server.state["hub"] = body
            return self.send(202, {"id": body.get("id", "new"), "state": "downloading",
                                   "pinned": {"revision": "c" * 40, "sha256": "d" * 64, "size": 10}})
        if self.path == "/control/v1/models":
            if body.get("id") not in ("qwen3-0.6b", "qwen3.5-4b", "qwen3.6-35b-a3b"):
                return self.send(404, {"error": "the model table has no such model"})
            models[body["id"]] = "unloaded"  # the real one downloads first, then restarts
            return self.send(202, {"id": body["id"], "state": "downloading"})
        if self.path in ("/models/load", "/models/unload"):
            if body["model"] not in models:
                return self.send(400, {"error": {"message": "model not found"}})
            if self.path == "/models/load":
                for k in models:
                    models[k] = "unloaded"  # one model at a time
            models[body["model"]] = "loaded" if self.path == "/models/load" else "unloaded"
            return self.send(200, {"success": True})
        if self.path == "/v1/chat/completions":
            if (stall := self.server.state.get("stall")) is not None:
                stall.wait(30)
            if code := self.server.state.get("chat"):
                return self.send(code, {"error": {"message": "overloaded"}})
            if body["model"] not in models:
                return self.send(400, {"error": {"message": "model not found"}})
            if body.get("stream"):
                last = ""
                if (body.get("stream_options") or {}).get("include_usage"):
                    last = f'data: {json.dumps({"model": body["model"], "choices": [], "usage": {"total_tokens": 9}})}\n\n'
                data = (f'data: {json.dumps({"model": body["model"], "choices": [{"delta": {"content": "hi"}}]})}\n\n'
                        f"{last}data: [DONE]\n\n").encode()
                return self.send(200, data, "text/event-stream")
            message: dict[str, Any] = {"role": "assistant", "content": f"local {body['model']}"}
            if body.get("tools"):
                message["tool_calls"] = [{"id": "c1", "type": "function",
                                          "function": {"name": body["tools"][0]["function"]["name"], "arguments": "{}"}}]
            return self.send(200, {"id": "x", "object": "chat.completion", "model": body["model"],
                                   "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                                   "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7}})
        self.send(404, {"error": {"message": "not found"}})


    def do_DELETE(self) -> None:  # noqa: N802
        self.record(None)
        if not self.ok():
            return
        gone = self.path.removeprefix("/control/v1/models/")
        if self.models().pop(gone, None) is None:
            return self.send(404, {"error": f"{gone} was not added here"})
        return self.send(200, {"id": gone, "offered": False})


class Provider(Base):
    """One server for the three kinds of cloud API, told apart by path."""

    def authorised(self) -> bool:
        given = self.headers.get("x-api-key") or self.headers.get("authorization", "").removeprefix("Bearer ")
        if given != PROVIDER_KEY:
            self.send(401, {"error": {"message": "invalid x-api-key", "type": "authentication_error"}})
            return False
        return True

    def redirected(self) -> bool:
        """With state["redirect"] set to an address, every request is sent there."""
        target = self.server.state.get("redirect")
        if target:
            self.send_response(302)
            self.send_header("location", target + self.path)
            self.send_header("content-length", "0")
            self.end_headers()
        return bool(target)

    def do_GET(self) -> None:  # noqa: N802
        self.record(None)
        if self.redirected() or not self.authorised():
            return
        if self.path.startswith("/v1/models") and self.headers.get("x-api-key"):  # Anthropic
            self.send(200, {"data": [{"id": "claude-test-1", "type": "model"}], "has_more": False})
        elif self.path.startswith("/v1/models"):  # OpenAI-compatible, base …/v1
            self.send(200, {"object": "list", "data": [{"id": "gpt-test"}, {"id": "vendor/model-b"}]})
        elif self.path == "/api/tags":
            self.send(200, {"models": [{"name": "glm-5.4"}, {"name": "gpt-oss:120b"}]})
        else:
            self.send(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:  # noqa: N802
        body = self.body()
        self.record(body)
        if self.redirected() or not self.authorised():
            return
        if failure := self.server.state.get("fail"):
            return self.send(*failure)
        if self.path == "/v1/chat/completions":
            if body.get("temperature") == 99:
                return self.send(400, {"error": {"message": "bad request from provider"}})
            message: dict[str, Any] = {"role": "assistant", "content": f"openai {body['model']}"}
            if body.get("tools"):
                message = {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c9", "type": "function", "function": {"name": body["tools"][0]["function"]["name"],
                                                                  "arguments": "{\"a\": 1}"}}]}
            return self.send(200, {"id": "y", "object": "chat.completion", "model": body["model"],
                                   "choices": [{"index": 0, "message": message, "finish_reason": "stop"}]})
        if self.path == "/v1/messages":
            if body.get("tools"):
                content = [{"type": "text", "text": "Looking."},
                           {"type": "tool_use", "id": "toolu_1", "name": body["tools"][0]["name"], "input": {"a": 1}}]
                stop = "tool_use"
            else:
                content = [{"type": "text", "text": f"anthropic {body['model']}"}]
                stop = "end_turn"
            return self.send(200, {"id": "msg_1", "type": "message", "role": "assistant", "content": content,
                                   "stop_reason": stop, "usage": {"input_tokens": 5, "output_tokens": 7}})
        if self.path == "/api/chat":
            message = {"role": "assistant", "content": f"ollama {body['model']}"}
            if body.get("tools"):
                message = {"role": "assistant", "content": "",
                           "tool_calls": [{"function": {"name": body["tools"][0]["function"]["name"],
                                                        "arguments": {"a": 1}}}]}
            return self.send(200, {"model": body["model"], "message": message, "done": True, "done_reason": "stop",
                                   "prompt_eval_count": 3, "eval_count": 4})
        self.send(404, {"error": {"message": "not found"}})
