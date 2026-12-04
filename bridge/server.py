"""The bridge's API: OpenAI's chat completions for one client, over TLS, with its key.

    GET  /v1/models                 the models of the signed-in backends
    POST /v1/chat/completions       an answer (stream: true is answered as one chunk,
                                    or passed on as it comes for Ollama)
    GET  /bridge/health             the server runs (and which backends are signed in)
    GET  /bridge/status             sign-in state per backend
    POST /bridge/sign-in            {"backend": NAME}: start a sign-in, answer with its address
    POST /bridge/sign-in-code       {"backend": "google", "code": CODE}
    POST /bridge/sign-out           {"backend": NAME}

Every request needs the key (`Authorization: Bearer KEY`), compared in constant time;
there is one key and one client. The `bridge` command's actions use the same API from
a one-off container beside the server.
"""

from __future__ import annotations

import hmac
import json
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from bridge.backends import KINDS, log, Backend, BridgeError, Model, Relay
from bridge.settings import Settings

BODY_MAX = 8 * 1024 * 1024


class Bridge:
    """The backends and the choice between them."""

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.backends: dict[str, Backend] = {name: KINDS[name](settings) for name in settings.backends}

    def backend(self, name: str) -> Backend:
        found = self.backends.get(name)
        if found is None:
            raise BridgeError(404, f"no backend {name!r}; there are: {', '.join(self.backends)}", "unknown_backend")
        return found

    def resolve(self, model: str) -> tuple[Backend, str | None]:
        name, _, slug = model.partition("/")
        if name not in self.backends:
            raise BridgeError(
                404,
                f"the model {model!r} does not exist here; models are named BACKEND or BACKEND/MODEL, "
                f"with BACKEND one of {', '.join(self.backends)}",
                "model_not_found",
            )
        return self.backends[name], slug or None

    def models(self) -> list[Model]:
        found: list[Model] = []
        for backend in self.backends.values():
            if not backend.signed_in():
                continue
            try:
                found += backend.models()
            except BridgeError as exc:
                log(f"bridge: models of {backend.name}: {exc.message}")
        if found:  # the first signed-in backend's own default is the bridge's
            first = found[0]
            found[0] = Model(first.id, first.backend, first.context, default=True)
        return found

    def status(self) -> dict[str, Any]:
        return {"backends": [b.status() for b in self.backends.values()]}

    def stop(self) -> None:
        for backend in self.backends.values():
            backend.stop()


class Handler(BaseHTTPRequestHandler):
    server_version = "inference-bridge"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 330  # seconds a connection may stay silent
    bridge: Bridge
    key: bytes

    # -- plumbing --------------------------------------------------------------------

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class's name
        """One line per request, without bodies or headers."""

    def _send(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _fail(self, error: BridgeError) -> None:
        self._send(error.status, error.body())

    def _allowed(self) -> bool:
        given = self.headers.get("authorization", "")
        scheme, _, token = given.partition(" ")
        ok = scheme.lower() == "bearer" and hmac.compare_digest(token.strip().encode(), self.key)
        if not ok:
            self._fail(BridgeError(401, "a valid API key is required (Authorization: Bearer KEY)",
                                   "invalid_api_key", "authentication_error"))  # fmt: skip
        return ok

    def _body(self) -> dict[str, Any]:
        try:
            size = int(self.headers.get("content-length", "0"))
        except ValueError:
            raise BridgeError(400, "content-length is not a number") from None
        if size > BODY_MAX:
            raise BridgeError(413, f"the request is larger than {BODY_MAX} bytes", "request_too_large")
        raw = self.rfile.read(size) if size else b"{}"
        try:
            body = json.loads(raw)
        except ValueError:
            raise BridgeError(400, "the request is not JSON", "invalid_json") from None
        if not isinstance(body, dict):
            raise BridgeError(400, "the request must be a JSON object", "invalid_json")
        return body

    def _route(self, method: str) -> None:
        started = time.monotonic()
        path = self.path.split("?", 1)[0]
        status = 0
        try:
            if not self._allowed():
                status = 401
                return
            status = self._dispatch(method, path)
        except BridgeError as exc:
            status = exc.status
            self._fail(exc)
        except Exception as exc:  # noqa: BLE001 - the client gets an answer, the log the reason
            status = 500
            log(f"bridge: {method} {path} failed: {type(exc).__name__}: {exc}")
            self._fail(BridgeError(500, "the bridge failed; its log says why", "internal_error"))
        finally:
            log(f"bridge: {method} {path} {status} {time.monotonic() - started:.1f}s")

    def do_GET(self) -> None:  # noqa: N802 - the base class's name
        self._route("GET")

    def do_POST(self) -> None:  # noqa: N802 - the base class's name
        self._route("POST")

    # -- the API ---------------------------------------------------------------------

    def _dispatch(self, method: str, path: str) -> int:
        bridge = self.bridge
        if method == "GET" and path in ("/v1/models", "/models"):
            self._send(200, {"object": "list", "data": [m.listed() for m in bridge.models()]})
            return 200
        if method == "POST" and path in ("/v1/chat/completions", "/chat/completions"):
            return self._chat(self._body())
        if method == "GET" and path == "/bridge/health":
            self._send(200, {"status": "ok", **bridge.status()})
            return 200
        if method == "GET" and path == "/bridge/status":
            self._send(200, bridge.status())
            return 200
        if method == "GET" and path == "/bridge/models":
            models = [{"id": m.id, "backend": m.backend, "context_tokens": m.context, "default": m.default}
                      for m in bridge.models()]  # fmt: skip
            self._send(200, {"models": models})
            return 200
        if method == "POST" and path in ("/bridge/sign-in", "/bridge/sign-in-code", "/bridge/sign-out"):
            body = self._body()
            backend = bridge.backend(str(body.get("backend", "")))
            if path == "/bridge/sign-in":
                found = backend.sign_in()
            elif path == "/bridge/sign-out":
                found = backend.sign_out()
            else:
                found = backend.sign_in_code(str(body.get("code", "")))
            self._send(200, found)
            return 200
        raise BridgeError(404, f"no such endpoint: {method} {path}", "not_found")

    def _chat(self, body: dict[str, Any]) -> int:
        model = body.get("model")
        if not isinstance(model, str) or not model:
            raise BridgeError(400, "name a model, as GET /v1/models lists them", "model_required")
        if not isinstance(body.get("messages"), list) or not body["messages"]:
            raise BridgeError(400, "messages must be a non-empty list", "messages_required")
        backend, slug = self.bridge.resolve(model)
        deadline = time.monotonic() + self.bridge.s.timeout
        answer = backend.chat(slug, body, deadline)
        if isinstance(answer, Relay):
            return self._relay(answer, model)
        if body.get("stream"):
            self._stream_one(answer)
        else:
            self._send(200, answer)
        return 200

    def _stream_one(self, answer: dict[str, Any]) -> None:
        """A whole answer as server-sent events: one chunk with the text, one that ends it."""
        base = {"id": answer["id"], "object": "chat.completion.chunk", "created": answer["created"],
                "model": answer["model"]}  # fmt: skip
        text = answer["choices"][0]["message"]["content"]
        events = [
            {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]},
            {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        data = b"".join(f"data: {json.dumps(e)}\n\n".encode() for e in events) + b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _relay(self, answer: Relay, model: str) -> int:
        """Ollama's answer as it comes, in chunks; its own model name replaced by the bridge's."""
        stream = answer.stream
        try:
            if "event-stream" not in answer.content_type:
                data = stream.read()
                try:
                    found = json.loads(data)
                    if isinstance(found, dict) and "model" in found:
                        found["model"] = model
                        data = json.dumps(found).encode()
                except ValueError:
                    pass
                self.send_response(answer.status)
                self.send_header("content-type", answer.content_type)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return answer.status
            self.send_response(answer.status)
            self.send_header("content-type", answer.content_type)
            self.send_header("cache-control", "no-cache")
            self.send_header("transfer-encoding", "chunked")
            self.end_headers()
            while line := stream.readline():
                if line.startswith(b"data: {"):
                    try:
                        event = json.loads(line[6:])
                        event["model"] = model
                        line = f"data: {json.dumps(event)}\n".encode()
                    except ValueError:
                        pass
                self.wfile.write(f"{len(line):x}\r\n".encode() + line + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            return answer.status
        finally:
            stream.close()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(bridge: Bridge, cert: str, key_file: str) -> Server:
    """The HTTPS server, not yet serving: `serve_forever()` in a thread of the caller's."""
    handler = type("BoundHandler", (Handler,), {"bridge": bridge, "key": bridge.s.api_key.encode()})
    server = Server((bridge.s.host, bridge.s.port), handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key_file)
    # The handshake happens in the request's thread, so a slow client holds up no other.
    server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    return server


def run_in_thread(server: Server) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="api")
    thread.start()
    return thread
