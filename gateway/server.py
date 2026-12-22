"""The gateway's HTTPS server: the model API for the client, the management API and
the management page, all on one port.

Model API (a client's key, `Authorization: Bearer KEY`: the shared key of the setting
`api_key`, or a key of its own made through the management API, see gateway/clients.py):

    GET  /v1/models?scope=local|subscription|cloud   models and aliases of the classes in scope
    POST /v1/chat/completions                        an answer, routed by the model id or
                                                     alias; `X-Model-Resolved` names the model

While the engine is down, a client with a grant of the emergency path may be answered
by a provider the administrator approved (gateway/emergency.py); such answers carry
`X-Fallback: emergency`.

Management API (the admin password as a Bearer token, or the page's session): under
/admin/v1/, described in gateway/openapi.json (served at /admin/v1/openapi.json).
A client's key opens nothing there, and the admin password nothing under /v1/.

Management page: /ui/ (static files, a strict content security policy).
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import ssl
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import inference
from gateway.catalog import TIERS, Catalog
from gateway.clients import Client, Clients
from gateway.cloud import PRESETS, Connections
from gateway.common import CLASSES, ERRORS, GatewayError, Model, Relay, Source, chunks, log, within
from gateway.emergency import Emergency
from gateway.local import Engines
from gateway.persons import ID, Person, Persons
from gateway.discovery import RemoteSource
from gateway.settings import Settings
from gateway.subscription import KINDS, SLUG, Backend

BODY_MAX = 8 * 1024 * 1024
UI = Path(__file__).resolve().parent / "ui"
OPENAPI = Path(__file__).resolve().parent / "openapi.json"
SESSION_SECONDS = 12 * 3600
NO_ENGINE = ("this gateway has no engine: local models need one of the adapters inference-gateway and "
             "inference-gateway-vulkan, or an engine that OpsTend connects (GATEWAY_ENGINE_URL or "
             "OPSTEND_AI_ENGINE_1_URL)")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".svg": "image/svg+xml", ".json": "application/json"}  # fmt: skip
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
       "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")  # fmt: skip


class Gateway:
    """The sources of models and the choice between them."""

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.engine = Engines(settings) if settings.engines else None
        self.backends: dict[str, Backend] = {name: KINDS[name](settings) for name in settings.backends}
        self.connections = Connections(settings)
        self.clients = Clients(settings)
        self.persons = Persons(settings)
        self.catalog = Catalog(settings.state)
        self.limits: dict[str, dict[str, Any]] = {}  # source: the last limit it reported
        self.emergency = Emergency(self)
        self._catalog_stopped = threading.Event()

    def sources(self) -> list[Source]:
        found: list[Source] = [self.engine] if self.engine else []
        return [*found, *self.backends.values(), *self.connections.live.values()]

    def backend(self, name: str) -> Backend:
        found = self.backends.get(name)
        if found is None:
            raise GatewayError(404, f"no subscription backend {name!r}; there are: {', '.join(self.backends) or '–'}",
                               "unknown_backend")  # fmt: skip
        return found

    def source(self, prefix: str) -> Source | None:
        if prefix == "local":
            return self.engine
        return self.backends.get(prefix) or self.connections.live.get(prefix)

    def resolve(self, model: str) -> tuple[Source, str | None, str]:
        """The source, its own model id (None: the plan's default) and the gateway's id
        of the model that answers: an alias is resolved now.
        """
        prefix, _, slug = model.partition(":")
        if slug in TIERS and (prefix in ("subscription", "cloud", "local") or self.source(prefix)):
            aliases = {a.id: a for a in self.models("cloud", with_aliases=True) if a.alias}
            if model not in aliases:
                raise GatewayError(503, f"no model can stand for {model} now: none is signed in, loaded or allowed "
                                        "for aliases", "alias_unresolved")  # fmt: skip
            model = aliases[model].resolves_to
            prefix, _, slug = model.partition(":")
        source = self.source(prefix)
        if source is None:
            if prefix in self.connections.broken:
                raise GatewayError(503, f"the connection {prefix} cannot be used: {self.connections.broken[prefix]}",
                                   "connection_broken")  # fmt: skip
            raise GatewayError(404, f"the model {model!r} does not exist here; GET /v1/models?scope=cloud lists them",
                               "model_not_found")  # fmt: skip
        if not self.catalog.flags(Model(model, source.name, source.cls))[1]:
            raise GatewayError(404, f"the model {model!r} is hidden by the administrator", "model_hidden")
        if slug == "default" and isinstance(source, Backend) and prefix in ("codex", "gemini"):
            return source, None, model
        if slug and isinstance(source, Backend) and not SLUG.fullmatch(slug):
            # A command line tool gets the name as an argument: never something it reads as an option.
            raise GatewayError(400, f"{model!r} is not a model name", "invalid_model")
        if slug and source.ready() and source.offers(model) is False:
            raise GatewayError(404, f"the model {model!r} is not offered (any more); GET /v1/models lists what is",
                               "model_not_found")  # fmt: skip
        return source, slug or None, model

    def answer(self, source: Source, slug: str | None, body: dict[str, Any], deadline: float) -> dict[str, Any] | Relay:
        """An answer; a limit the source reports is kept for the status until it answers again."""
        try:
            found = source.chat(slug, body, deadline)
        except GatewayError as exc:
            if exc.code == "quota_exhausted" or (exc.status == 429 and exc.code != "busy"):
                self.limits[source.name] = {"since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                            "message": exc.message[:300]}  # fmt: skip
            raise
        if not isinstance(found, Relay) or found.status < 400:
            self.limits.pop(source.name, None)
        return found

    def check(self, model: str) -> dict[str, Any]:
        """A cheap check of one model: a four-token answer, its time and the error if any."""
        started = time.monotonic()
        try:
            source, slug, resolved = self.resolve(model)
            body = {"model": resolved, "messages": [{"role": "user", "content": "Say OK."}], "max_tokens": 4}
            found = self.answer(source, slug, body, started + min(self.s.timeout, 120))
            if isinstance(found, Relay):
                with found.stream as stream:
                    data = stream.read()
                if found.status >= 400:
                    raise GatewayError(found.status, f"answered {found.status}: {data[:300].decode(errors='replace')}")
        except GatewayError as exc:
            return {"id": model, "ok": False, "status": exc.status, "code": exc.code, "error": exc.message,
                    "seconds": round(time.monotonic() - started, 2)}  # fmt: skip
        return {"id": model, "resolved": resolved, "ok": True, "seconds": round(time.monotonic() - started, 2)}

    def describe(self, source: Source) -> dict[str, Any]:
        found = source.describe()
        if source.name in self.limits:
            found["limited"] = self.limits[source.name]
        return found

    def models(self, scope: str, with_aliases: bool = False, hidden: bool = False) -> list[Model]:
        """The models of the sources in `scope` that are ready, scored; then, if asked
        for, the aliases that resolve in that scope.
        """
        found: list[Model] = []
        sources = [s for s in self.sources() if within(s.cls, scope)]
        for source in sources:
            try:
                if source.ready():
                    found += [self.catalog.dress(m) for m in source.models()]
            except GatewayError as exc:
                ERRORS.add(source.name, exc.message)
                log(f"gateway: models of {source.name}: {exc.message}")
        shown = [m for m in found if m.visible]
        if shown:
            first = next((n for n, m in enumerate(shown) if m.loaded), None)
            if first is None:
                first = next((n for n, m in enumerate(shown) if m.catalog_state != "stale"), None)
            if first is not None:
                shown[first] = shown[first].but(default=True)
        listed = (shown + [m for m in found if not m.visible]) if hidden else shown
        if with_aliases:
            listed += self.catalog.aliases(shown, scope, [(s.name if s is not self.engine else "local", s.cls)
                                                          for s in sources])  # fmt: skip
        return listed

    def status(self) -> dict[str, Any]:
        return {
            "version": inference.__version__,
            "features": ["emergency", "catalog-refresh", "client-key-limits"],
            "emergency": self.emergency.describe(),
            "scopes": {"default": self.s.default_scope, "key": self.s.key_scope},
            "engine": self.describe(self.engine) if self.engine else None,
            "subscriptions": [self.describe(b) for b in self.backends.values()],
            "connections": [{**c, **({"limited": self.limits[c["name"]]} if c["name"] in self.limits else {})}
                            for c in self.connections.describe()],
        }

    def refresh_catalog(self, name: str) -> dict[str, Any]:
        source = self.source(name)
        if not isinstance(source, RemoteSource):
            raise GatewayError(404, "choose a subscription backend or cloud connection", "unknown_catalog")
        if not source.ready():
            raise GatewayError(409, f"{source.label} must be connected before refreshing models", "catalog_not_ready")
        source.models(force=True)
        return {"source": source.name, "catalog": source.describe_catalog()}

    def start_catalog_refresh(self) -> None:
        def refresh() -> None:
            while not self._catalog_stopped.is_set():
                for source in self.sources():
                    if self._catalog_stopped.is_set():
                        return
                    if isinstance(source, RemoteSource):
                        try:
                            if source.ready():
                                source.models()
                        except GatewayError as exc:
                            ERRORS.add(source.name, exc.message)
                        except OSError:
                            ERRORS.add(source.name, "the account status could not be read")
                self._catalog_stopped.wait(30)

        threading.Thread(target=refresh, daemon=True, name="model-catalog-refresh").start()

    def stop(self) -> None:
        self._catalog_stopped.set()
        self.emergency.stop()
        self.persons.flush()
        for source in self.sources():
            source.stop()


def used(found: Any) -> int:
    """The tokens an answer or the last event of a stream says it used (0 if it says nothing)."""
    usage = found.get("usage") if isinstance(found, dict) else None
    total = usage.get("total_tokens") if isinstance(usage, dict) else None
    return total if isinstance(total, int) and total > 0 else 0


def spoken(found: Any) -> int:
    """The characters a model wrote in an answer or one event of a stream."""

    def length(value: Any) -> int:
        if isinstance(value, str):
            return len(value)
        if isinstance(value, dict):
            return sum(length(v) for k, v in value.items() if k not in ("role", "type", "id"))
        return sum(map(length, value)) if isinstance(value, list) else 0

    choices = found.get("choices") if isinstance(found, dict) else None
    return sum(length(c.get("message") or c.get("delta")) for c in choices or [] if isinstance(c, dict))


def scope_of(query: dict[str, list[str]], default: str) -> str:
    wanted = (query.get("scope") or [default])[0]
    if wanted not in CLASSES:
        raise GatewayError(400, f"scope: one of {', '.join(CLASSES)}", "invalid_scope")
    return wanted


class Handler(BaseHTTPRequestHandler):
    server_version = "inference-gateway"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 330  # seconds a connection may stay silent
    gateway: Gateway
    sessions: dict[str, float]
    lock: threading.Lock
    client_name = ""  # the named client of the request being answered, for the log line
    body_read = False  # whether the request's body was taken off the connection
    tokens = 0  # what the answer being sent used, as it says
    payer: Client | None = None  # the client key with a budget whose answer is not yet counted
    asked = written = 0  # characters of the request and the answer, for an answer that says no usage

    # -- plumbing --------------------------------------------------------------------

    def parse_request(self) -> bool:
        self.body_read = False  # a connection serves several requests; every one starts unread
        return super().parse_request()

    def _body_left(self) -> bool:
        """Whether the request came with a body that is still on the connection. Such a
        connection is closed after the answer: what is left would otherwise be read as the
        next request."""
        if self.body_read:
            return False
        return "transfer-encoding" in self.headers or self.headers.get("content-length", "0").strip() not in ("", "0")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class's name
        """One line per request, written by _route, without bodies or headers."""

    def _headers(self, status: int, kind: str, size: int | None, more: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("content-type", kind)
        if size is not None:
            self.send_header("content-length", str(size))
        self.send_header("x-content-type-options", "nosniff")
        self.send_header("cache-control", "no-store")
        for name, value in (more or {}).items():
            self.send_header(name, value)
        if status >= 400 or self._body_left():
            # Every refusal and error closes the connection: nothing of the request is left on it for
            # the next one, whichever way the refusal came (an unread or half-read body, a state of the
            # connection that is wrong).
            self.send_header("connection", "close")  # also sets close_connection
        self.end_headers()

    def _send(self, status: int, body: Any, more: dict[str, str] | None = None) -> None:
        data = json.dumps(body).encode()
        self._headers(status, "application/json", len(data), more)
        self.wfile.write(data)

    def _fail(self, error: GatewayError) -> None:
        self._send(error.status, error.body(), {"retry-after": str(error.retry_after)} if error.retry_after else None)

    def _bearer(self) -> bytes:
        scheme, _, token = self.headers.get("authorization", "").partition(" ")
        return token.strip().encode() if scheme.lower() == "bearer" else b""

    def _client(self) -> Client:
        """Who the key belongs to. Every wrong key gets the same answer, whether it never
        existed, was revoked or is only close: the answer says nothing about the keys."""
        who = self.gateway.clients.identify(self._bearer())
        if who is None:
            raise GatewayError(401, "a valid API key is required (Authorization: Bearer KEY)", "invalid_api_key",
                               "authentication_error")  # fmt: skip
        self.client_name = who.name
        if who.expired:
            raise GatewayError(401, "this API key has expired", "key_expired", "authentication_error")
        return who

    def _count(self) -> None:
        """Count the answer against the key's budget, once. Before the last of the answer goes
        out, so that the client's next request already finds it.
        """
        payer, self.payer = self.payer, None
        if payer is not None:
            self.gateway.clients.spent(payer, self.tokens or max(1, (self.asked + self.written) // 4))

    def _session(self) -> str:
        for part in self.headers.get("cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == "gw_session":
                return value
        return ""

    def _admin(self, method: str) -> None:
        if hmac.compare_digest(self._bearer(), self.gateway.s.admin_password.encode()):
            return
        token = self._session()
        with self.lock:
            alive = bool(token) and self.sessions.get(token, 0) > time.time()
        if alive:
            # The page sends this header; a form of another site cannot.
            if method != "GET" and self.headers.get("x-gateway-ui") != "1":
                raise GatewayError(403, "a change from the page needs the header X-Gateway-UI: 1, which the management "
                                    "page sends: reload the page, or use Authorization: Bearer PASSWORD", "csrf")  # fmt: skip
            return
        raise GatewayError(401, "the admin password is required (Authorization: Bearer PASSWORD, or sign in at /ui/)",
                           "invalid_admin_password", "authentication_error")  # fmt: skip

    def _body(self) -> dict[str, Any]:
        if "transfer-encoding" in self.headers:
            raise GatewayError(400, "send the request with a content-length, not in chunks", "invalid_request")
        try:
            size = int(self.headers.get("content-length", "0"))
        except ValueError:
            raise GatewayError(400, "content-length is not a number", "invalid_request") from None
        if size < 0:
            raise GatewayError(400, "content-length is negative", "invalid_request")
        if size > BODY_MAX:
            raise GatewayError(413, f"the request is larger than {BODY_MAX} bytes", "request_too_large")
        raw = self.rfile.read(size) if size else b"{}"
        self.body_read = True
        try:
            body = json.loads(raw)
        except ValueError:
            raise GatewayError(400, "the request is not JSON", "invalid_json") from None
        if not isinstance(body, dict):
            raise GatewayError(400, "the request must be a JSON object", "invalid_json")
        return body

    def _route(self, method: str) -> None:
        started = time.monotonic()
        self.client_name = ""  # a connection serves several requests
        self.body_read = False
        parsed = urllib.parse.urlsplit(self.path)
        path, query = urllib.parse.unquote(parsed.path), urllib.parse.parse_qs(parsed.query)
        status = 0
        try:
            if path.startswith("/v1/") or path in ("/models", "/chat/completions"):
                status = self._api(method, path, query, self._client())
            elif path == "/health" and method == "GET":  # as llama.cpp's: up or not, and nothing else
                self._send(200, {"status": "ok"})
                status = 200
            elif path == "/admin/v1/openapi.json" and method == "GET":
                self._file(OPENAPI)
                status = 200
            elif path == "/admin/v1/session":
                status = self._sign_in_page(method)
            elif path.startswith("/admin/v1/"):
                self._admin(method)
                status = self._manage(method, path[len("/admin/v1") :], query)
            elif path in ("/", "/ui"):
                self._headers(302, "text/plain", 0, {"location": "/ui/"})
                status = 302
            elif path.startswith("/ui/") and method == "GET":
                status = self._static(path[len("/ui/") :] or "index.html")
            else:
                raise GatewayError(404, f"no such endpoint: {method} {path}", "not_found")
        except GatewayError as exc:
            status = exc.status
            if status >= 500:
                ERRORS.add(path, exc.message)
            self._fail(exc)
        except Exception as exc:  # noqa: BLE001 - the client gets an answer, the log the reason
            status = 500
            ERRORS.add(path, f"{type(exc).__name__}: {exc}")
            log(f"gateway: {method} {path} failed: {type(exc).__name__}: {exc}")
            self._fail(GatewayError(500, "the gateway failed; its log says why", "internal_error"))
        finally:
            if self._body_left():
                self.close_connection = True
            who = f" client={self.client_name}" if self.client_name else ""
            log(f"gateway: {method} {path} {status} {time.monotonic() - started:.1f}s{who}")

    def do_GET(self) -> None:  # noqa: N802 - the base class's name
        self._route("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._route("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._route("DELETE")

    # -- the model API ---------------------------------------------------------------

    def _api(self, method: str, path: str, query: dict[str, list[str]], who: Client) -> int:
        s = self.gateway.s
        if method == "GET" and path in ("/v1/models", "/models"):
            scope = scope_of(query, s.default_scope)
            if not within(scope, who.scope):
                scope = who.scope
            if who.alias:  # this key's one model, whatever scope is asked for
                scope = who.scope
                listed = [m for m in self.gateway.models("cloud", with_aliases=True)
                          if m.id == who.alias and within(m.cls, who.scope)]  # fmt: skip
            else:
                listed = self.gateway.models(scope, with_aliases=True)
            self._send(200, {"object": "list", "scope": scope, "data": [m.listed() for m in listed]})
            return 200
        if method == "POST" and path in ("/v1/chat/completions", "/chat/completions"):
            return self._chat(self._body(), who)
        raise GatewayError(404, f"no such endpoint: {method} {path}", "not_found")

    def _chat(self, body: dict[str, Any], who: Client) -> int:
        model = body.get("model")
        if not isinstance(model, str) or not model:
            raise GatewayError(400, "name a model, as GET /v1/models lists them", "model_required")
        if not isinstance(body.get("messages"), list) or not body["messages"]:
            raise GatewayError(400, "messages must be a non-empty list", "messages_required")
        if who.alias and model != who.alias:
            raise GatewayError(403, f"this key may use the model {who.alias} only", "model_not_allowed")
        self.gateway.clients.admit(who)
        self.tokens = self.written = 0
        if who.tokens is not None:
            self.asked = len(json.dumps([body["messages"], body.get("tools") or []], ensure_ascii=False))
            if body.get("stream"):  # the answer then says what it used
                options = body.get("stream_options")
                body["stream_options"] = {**(options if isinstance(options, dict) else {}), "include_usage": True}
        try:
            return self._serve(body, who, model)
        finally:
            self.payer = None  # a connection serves several requests

    def _serve(self, body: dict[str, Any], who: Client, model: str) -> int:
        if grant := self.gateway.emergency.applies(who.name, model):
            return self._emergency(body, who, model, grant)
        source, slug, resolved = self.gateway.resolve(model)
        if not within(source.cls, who.scope):
            raise GatewayError(403, f"this key may use models up to the class {who.scope}; "
                                    f"{resolved} is {source.cls}", "model_not_allowed")  # fmt: skip
        answer = self.gateway.answer(source, slug, body, time.monotonic() + self.gateway.s.timeout)
        said = {"x-model-resolved": resolved, **({"x-engine": answer.engine} if isinstance(answer, Relay) and answer.engine else {})}
        return self._paid(who, answer, resolved, bool(body.get("stream")), said)

    def _paid(self, who: Client, answer: dict[str, Any] | Relay, resolved: str, stream: bool,
              said: dict[str, str]) -> int:
        """Send the answer; one that is no error counts against the key's budget, also when the
        client hangs up in the middle of it.
        """
        if who.tokens is not None and (not isinstance(answer, Relay) or answer.status < 400):
            self.payer = who
        try:
            return self._answer(answer, resolved, stream, said)
        finally:
            self._count()

    def _emergency(self, body: dict[str, Any], who: Client, model: str, grant: dict[str, Any]) -> int:
        """Only the header that marks the data is read from the client; where the request
        goes is the grant's alone."""
        found = self.gateway.emergency.serve(who.name, model, grant, body, self.headers.get_all("x-data-class") or [],
                                             time.monotonic() + self.gateway.s.timeout)  # fmt: skip
        return self._paid(who, found.found, found.model, found.stream, found.headers)

    def _answer(self, answer: dict[str, Any] | Relay, resolved: str, stream: bool, said: dict[str, str]) -> int:
        if isinstance(answer, Relay):
            return self._relay(answer, resolved, said)
        answer["model"] = resolved
        self.tokens, self.written = used(answer), spoken(answer)
        self._count()
        if stream:
            data = chunks(answer)
            self._headers(200, "text/event-stream", len(data), said)
            self.wfile.write(data)
        else:
            self._send(200, answer, said)
        return 200

    def _relay(self, answer: Relay, model: str, said: dict[str, str]) -> int:
        """An upstream answer as it comes; its model name replaced by the gateway's id."""
        stream = answer.stream
        try:
            if "event-stream" not in answer.content_type:
                data = stream.read()
                self.written = len(data)
                try:
                    found = json.loads(data)
                    self.tokens, self.written = used(found), spoken(found)
                    if isinstance(found, dict) and "model" in found:
                        found["model"] = model
                        data = json.dumps(found).encode()
                except ValueError:
                    pass
                self._count()
                self._headers(answer.status, answer.content_type, len(data), said)
                self.wfile.write(data)
                return answer.status
            self._headers(answer.status, answer.content_type, None, {**said, "transfer-encoding": "chunked"})
            while line := stream.readline():
                if line.startswith(b"data: {"):
                    try:
                        event = json.loads(line[6:])
                        event["model"] = model
                        self.tokens = used(event) or self.tokens
                        self.written += spoken(event)
                        line = f"data: {json.dumps(event)}\n".encode()
                    except ValueError:
                        pass
                elif line.startswith(b"data: [DONE]"):
                    self._count()
                self.wfile.write(f"{len(line):x}\r\n".encode() + line + b"\r\n")
                self.wfile.flush()
            self._count()
            self.wfile.write(b"0\r\n\r\n")
            return answer.status
        finally:
            stream.close()

    # -- the management API ----------------------------------------------------------

    def _manage(self, method: str, path: str, query: dict[str, list[str]]) -> int:
        g = self.gateway
        found: Any
        if (method, path) == ("GET", "/status"):
            found = g.status()
        elif (method, path) == ("GET", "/health"):
            found = {"status": "ok", "version": inference.__version__}
        elif (method, path) == ("GET", "/models"):
            scope = scope_of(query, "cloud")
            listed = g.models(scope, with_aliases=True, hidden=True)
            found = {"scope": scope, "floor": g.catalog.floor, "models": [m.managed() for m in listed]}
        elif (method, path) == ("POST", "/models/refresh"):
            found = g.refresh_catalog((query.get("source") or [""])[0])
        elif method == "POST" and (chosen := re.fullmatch(r"/models/(.+)/settings", path)):
            found = g.catalog.choose(chosen.group(1), self._body())
        elif method == "POST" and (checked := re.fullmatch(r"/models/(.+)/check", path)):
            found = g.check(checked.group(1))
        elif method == "POST" and (switch := re.fullmatch(r"/models/(.+)/(load|unload)", path)):
            source, slug, _ = g.resolve(switch.group(1))
            if not isinstance(source, Engines) or not slug:
                raise GatewayError(400, "only local models are loaded and unloaded; others need no switching",
                                   "not_local")  # fmt: skip
            found = source.switch(slug, switch.group(2) == "load")
        elif path in ("/local/models", "/local/templates", "/local/admission") or path.startswith("/local/models/"):
            if g.engine is None:
                raise GatewayError(404, NO_ENGINE, "no_engine")
            which = (query.get("engine") or [""])[0] or None
            if (method, path) == ("GET", "/local/models"):
                found = g.engine.table(which)
            elif (method, path) == ("POST", "/local/admission"):
                status, found = g.engine.control("POST", "/admission", self._body(), name=which)
                self._send(status, found)
                return status
            elif (method, path) == ("GET", "/local/templates"):
                found = g.engine.control("GET", "/templates", name=which)[1]
            elif (method, path) == ("POST", "/local/models"):
                given = self._body()
                if given.get("repository"):  # a GGUF file of Hugging Face: the engine pins and checks it
                    keep = ("repository", "revision", "file", "template", "id", "accept_template",
                            "artifacts", "embedding_table", "tensor_placement", "quantization", "options", "context", "context_max")
                    wanted = {k: given[k] for k in keep if k in given}
                    if isinstance(wanted.get("id"), str):
                        wanted["id"] = wanted["id"].removeprefix("local:")
                    found = g.engine.control("POST", "/models", wanted, name=which)[1]
                else:
                    wanted = {"id": str(given.get("id", "")).removeprefix("local:")}
                    found = g.engine.control("POST", "/models", wanted, name=which)[1]
                found["id"] = f"local:{found.get('id', '')}"
            elif method == "DELETE" and (gone := re.fullmatch(r"/local/models/(?:local:)?([a-z0-9][a-z0-9._-]{0,63})", path)):
                found = g.engine.control("DELETE", f"/models/{gone.group(1)}", name=which)[1]
                found["id"] = f"local:{gone.group(1)}"
            else:
                raise GatewayError(404, f"no such endpoint: {method} /admin/v1{path}", "not_found")
        elif (method, path) == ("POST", "/engine/trust"):
            if g.engine is None:
                raise GatewayError(404, NO_ENGINE, "no_engine")
            found = g.engine.trust_again((query.get("engine") or [""])[0] or None)
        elif (method, path) == ("GET", "/subscriptions"):
            found = {"subscriptions": [g.describe(b) for b in g.backends.values()]}
        elif method == "POST" and (act := re.fullmatch(r"/subscriptions/([a-z]+)/(sign-in|code|sign-out)", path)):
            backend = g.backend(act.group(1))
            if act.group(2) == "sign-in":
                found = backend.sign_in()
            elif act.group(2) == "sign-out":
                found = backend.sign_out()
            else:
                found = backend.sign_in_code(str(self._body().get("code", "")))
        elif (method, path) == ("GET", "/connections"):
            found = {"connections": g.connections.describe()}
        elif (method, path) == ("GET", "/connections/presets"):
            found = {"presets": [{"preset": k, **v} for k, v in PRESETS.items()]}
        elif (method, path) == ("POST", "/connections"):
            found = g.connections.add(self._body())
        elif method == "DELETE" and (gone := re.fullmatch(r"/connections/([a-z0-9-]+)", path)):
            found = g.connections.remove(gone.group(1))
        elif (method, path) == ("GET", "/errors"):
            found = {"errors": ERRORS.list()}
        elif (method, path) == ("GET", "/clients"):
            found = g.clients.describe()
        elif (method, path) == ("POST", "/clients"):
            found = g.clients.add(self._body())
            g.emergency.revoke(found["name"])  # a new key never inherits a grant
        elif method == "DELETE" and (gone := re.fullmatch(r"/clients/([^/]+)", path)):
            found = g.clients.revoke(gone.group(1))
            g.emergency.revoke(gone.group(1))
        elif (method, path) == ("GET", "/person-keys"):
            found = g.persons.describe(query["person"][0] if query.get("person") else None)
        elif (method, path) == ("POST", "/person-keys"):
            found = g.persons.add(self._body())
            log(f"gateway: audit person-key made person={found['person']} key={found['name']} id={found['id']}")
            self._send(201, found)
            return 201
        elif method == "DELETE" and (path == "/person-keys" or path.startswith("/person-keys/")):
            if path == "/person-keys":
                person = (query.get("person") or [""])[0]
                if not person:
                    raise GatewayError(400, "DELETE /person-keys/ID switches one key off, DELETE /person-keys?person=USER "
                                            "all keys of one person", "invalid_request")  # fmt: skip
                found = {"revoked": g.persons.revoke_person(person)}
                log(f"gateway: audit person-keys revoked person={person} n={found['revoked']}")
            else:
                ident = path[len("/person-keys/") :]
                found_key = g.persons.revoke(ident) if ID.fullmatch(ident) else False
                log(f"gateway: audit person-key revoked id={re.sub(r'[^a-z0-9_]', '?', ident)[:24]} found={found_key}")
                self._headers(204, "application/json", None, {"content-length": "0"})
                return 204
        elif (method, path) == ("GET", "/emergency"):
            found = g.emergency.describe(available=True)
        elif (method, path) == ("POST", "/emergency"):
            found = g.emergency.switch(self._body())
        elif (method, path) == ("POST", "/emergency/providers"):
            found = g.emergency.approve_provider(self._body())
        elif (method, path) == ("POST", "/emergency/grants"):
            found = g.emergency.grant(self._body())
        elif method == "DELETE" and (gone := re.fullmatch(r"/emergency/grants/([a-z0-9-]+)(?:/(local:[a-z0-9._-]+))?", path)):
            found = g.emergency.revoke(gone.group(1), gone.group(2))
        elif (method, path) == ("POST", "/emergency/approve"):
            found = g.emergency.approve(self._body())
        else:
            raise GatewayError(404, f"no such endpoint: {method} /admin/v1{path}", "not_found")
        self._send(200, found)
        return 200

    # -- the page --------------------------------------------------------------------

    def _sign_in_page(self, method: str) -> int:
        """POST {"password": …} sets the page's session cookie; DELETE ends it."""
        if method == "DELETE":
            with self.lock:
                self.sessions.pop(self._session(), None)
            self._send(200, {"signed_in": False},
                       {"set-cookie": "gw_session=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Strict"})  # fmt: skip
            return 200
        if method != "POST":
            raise GatewayError(405, "/admin/v1/session takes POST {\"password\": …} to sign in and DELETE to sign out",
                               "method_not_allowed")  # fmt: skip
        given = str(self._body().get("password", "")).encode()
        if not hmac.compare_digest(given, self.gateway.s.admin_password.encode()):
            time.sleep(1)  # slows down guessing
            raise GatewayError(401, "wrong password: it is the setting admin_password (GATEWAY_ADMIN_PASSWORD)",
                               "invalid_admin_password", "authentication_error")  # fmt: skip
        token = secrets.token_urlsafe(32)
        with self.lock:
            now = time.time()
            for old in [t for t, end in self.sessions.items() if end < now]:
                del self.sessions[old]
            self.sessions[token] = now + SESSION_SECONDS
        cookie = f"gw_session={token}; Path=/; Max-Age={SESSION_SECONDS}; Secure; HttpOnly; SameSite=Strict"
        self._send(200, {"signed_in": True}, {"set-cookie": cookie})
        return 200

    def _file(self, path: Path) -> None:
        data = path.read_bytes()
        self._headers(200, TYPES.get(path.suffix, "application/octet-stream"), len(data),
                      {"content-security-policy": CSP, "x-frame-options": "DENY", "referrer-policy": "no-referrer"})  # fmt: skip
        self.wfile.write(data)

    def _static(self, name: str) -> int:
        if not re.fullmatch(r"[a-z0-9-]+\.(html|js|css|svg)", name) or not (UI / name).is_file():
            raise GatewayError(404, "no such page", "not_found")
        self._file(UI / name)
        return 200


OPEN_AI = ("/v1/models", "/models", "/v1/chat/completions", "/chat/completions")
OFFER = "a person key opens GET /v1/models and POST /v1/chat/completions of the local models, nothing else"


def clean(text: str) -> str:
    """Text of a client for a log line: no way to start a line of one's own."""
    return re.sub(r"[^A-Za-z0-9._:/@-]", "?", text)[:80]


class PublicHandler(Handler):
    """The public port: the model API for person keys, local models only.

    Everything that is not that model API is "no such endpoint", the management API and the
    page included. Whatever is wrong with a key is the same answer (401), so that the port
    says nothing about which keys exist or did.
    """

    def _person(self) -> Person:
        who = self.gateway.persons.identify(self._bearer())
        if who is None:
            raise GatewayError(401, "a valid API key is required (Authorization: Bearer KEY)", "invalid_api_key",
                               "authentication_error")  # fmt: skip
        return who

    def _route(self, method: str) -> None:
        started = time.monotonic()
        self.tokens, self.client_name = 0, ""
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        who: Person | None = None
        status = 0
        try:
            if path == "/health" and method == "GET":
                self._send(200, {"status": "ok"})
                status = 200
            elif path in OPEN_AI:
                who = self._person()
                self.gateway.persons.admit(who)
                status = self._public(method, path, who)
            else:
                raise GatewayError(404, f"no such endpoint: {method} {clean(path)}. {OFFER}", "not_found")
        except GatewayError as exc:
            status = exc.status
            if status >= 500:
                ERRORS.add(path, exc.message)
            self._fail(exc)
        except Exception as exc:  # noqa: BLE001 - the client gets an answer, the log the reason
            status = 500
            ERRORS.add(path, f"{type(exc).__name__}: {exc}")
            log(f"gateway: {method} {clean(path)} failed: {type(exc).__name__}: {exc}")
            self._fail(GatewayError(500, "the gateway failed; its log says why", "internal_error"))
        finally:
            if who is not None:
                self.gateway.persons.spent(who, self.tokens)
                log(f"gateway: audit person={who.person} key={who.name!r} model={self.client_name or '-'} "
                    f"tokens={self.tokens} status={status} {method} {clean(path)} {time.monotonic() - started:.1f}s")
            else:
                log(f"gateway: public {method} {clean(path)} {status} {time.monotonic() - started:.1f}s")

    def _public(self, method: str, path: str, who: Person) -> int:
        g = self.gateway
        if method == "GET" and path in ("/v1/models", "/models"):
            self._send(200, {"object": "list", "scope": "local",
                             "data": [m.listed() for m in g.models("local", with_aliases=True)]})  # fmt: skip
            return 200
        if method == "POST" and path in ("/v1/chat/completions", "/chat/completions"):
            body = self._body()
            model = body.get("model")
            if not isinstance(model, str) or not model:
                raise GatewayError(400, "name a model, as GET /v1/models lists them", "model_required")
            self.client_name = clean(model)  # for the audit line until the model is known
            if not isinstance(body.get("messages"), list) or not body["messages"]:
                raise GatewayError(400, "messages must be a non-empty list", "messages_required")
            if model.partition(":")[0] != "local":
                # Decided by the name alone, before anything is resolved: the answer says nothing of
                # what is signed in or connected, for an alias as for an id, existing or not.
                raise GatewayError(403, "a person key uses local models only: their ids start with local:",
                                   "model_not_allowed")  # fmt: skip
            try:
                source, slug, resolved = g.resolve(model)
            except GatewayError as exc:
                if exc.code == "model_not_found":
                    raise GatewayError(404, f"the model {clean(model)!r} does not exist here; GET /v1/models lists them",
                                       "model_not_found") from None
                if exc.code == "alias_unresolved":
                    raise GatewayError(503, f"no local model can stand for {clean(model)} now", "alias_unresolved") from None
                raise
            self.client_name = clean(resolved)
            if source.cls != "local":
                raise GatewayError(403, f"a person key uses local models only; {clean(resolved)} is {source.cls}",
                                   "model_not_allowed")  # fmt: skip
            if body.get("stream"):  # the answer then says what it used, for the day's count
                options = body.get("stream_options")
                body["stream_options"] = {**(options if isinstance(options, dict) else {}), "include_usage": True}
            answer = g.answer(source, slug, body, time.monotonic() + g.s.timeout)
            said = {"x-model-resolved": resolved,
                    **({"x-engine": answer.engine} if isinstance(answer, Relay) and answer.engine else {})}  # fmt: skip
            return self._answer(answer, resolved, bool(body.get("stream")), said)
        raise GatewayError(404, f"no such endpoint: {method} {clean(path)}. {OFFER}", "not_found")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(gateway: Gateway, cert: str, key_file: str) -> Server:
    """The HTTPS server, not yet serving: `serve_forever()` in a thread of the caller's."""
    handler = type("BoundHandler", (Handler,), {"gateway": gateway, "sessions": {}, "lock": threading.Lock()})
    server = Server((gateway.s.host, gateway.s.port), handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key_file)
    # The handshake happens in the request's thread, so a slow client holds up no other.
    server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    return server


def serve_public(gateway: Gateway, cert: str, key_file: str) -> Server:
    """The public port's HTTPS server (GATEWAY_PUBLIC_PORT), made as `serve` makes the other."""
    assert gateway.s.public_port is not None
    handler = type("BoundPublicHandler", (PublicHandler,), {"gateway": gateway, "sessions": {}, "lock": threading.Lock()})
    server = Server((gateway.s.host, gateway.s.public_port), handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key_file)
    server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    return server


def run_in_thread(server: Server) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="api")
    thread.start()
    return thread
