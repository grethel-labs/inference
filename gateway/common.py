"""What every source of models shares: errors in OpenAI's form, the model entry, the
queue, answers, and the order of the three classes.

Classes, from near to far: `local` (the engine in this application), `subscription`
(official CLIs signed in with a person's plan), `cloud` (model APIs with a key). A
scope names the farthest class a client sees; it includes the nearer ones.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

CLASSES = ("local", "subscription", "cloud")
RESERVED = frozenset({"local", "subscription", "cloud", "codex", "gemini", "google", "ollama", "admin", "v1", "ui",
                      "models", "gateway", "engine"})


QUOTA = re.compile(r"usage limit|rate.?limit|quota|too many requests|resource.?exhausted|\b429\b", re.I)


def limited(label: str, why: str) -> GatewayError:
    """The plan's or the provider's limit is reached: OpenAI's 429, so a client waits or
    takes another model.
    """
    return GatewayError(429, f"{label}: the limit of the plan or account is reached: {why}", "quota_exhausted",
                        "rate_limit_error")  # fmt: skip


def within(cls: str, scope: str) -> bool:
    """Whether a model of class `cls` is visible in `scope` (cumulative)."""
    return CLASSES.index(cls) <= CLASSES.index(scope)


class GatewayError(Exception):
    """An answer to the client: HTTP status, an OpenAI-style error type and code."""

    def __init__(self, status: int, message: str, code: str = "gateway_error", kind: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.kind = kind or ("invalid_request_error" if 400 <= status < 500 else "server_error")
        self.retry_after = 0  # seconds, for the header of a 429

    def body(self) -> dict[str, Any]:
        return {"error": {"message": self.message, "type": self.kind, "param": None, "code": self.code}}


@dataclass(frozen=True)
class Model:
    id: str
    backend: str
    cls: str
    context: int | None = None
    tools: bool = False  # native tool calling
    loaded: bool | None = None  # local models only
    available: bool = True
    default: bool = False
    performance: int | None = None  # scores, 0 to 100 (gateway/catalog.py)
    price: int | None = None
    value: int | None = None
    scored_by: str = ""
    in_aliases: bool = True
    visible: bool = True
    alias: bool = False
    resolves_to: str = ""
    size: int | None = None  # bytes on disk, local models only
    memory_mb: int | None = None  # what it needs to run, local models only

    catalog_state: str = ""
    catalog_access: str = ""
    catalog_checked_at: str | None = None

    def listed(self) -> dict[str, Any]:
        """An entry of `GET /v1/models`: OpenAI's fields, then the gateway's own."""
        found: dict[str, Any] = {
            "id": self.id,
            "object": "model",
            "created": 0,
            "owned_by": self.backend,
            "class": self.cls,
            "backend": self.backend,
            "tools": self.tools,
            "available": self.available,
        }
        if self.context:
            found["context_tokens"] = self.context
        if self.loaded is not None:
            found["loaded"] = self.loaded
        if self.size is not None:
            found["size_bytes"] = self.size
        if self.memory_mb is not None:
            found["memory_mb"] = self.memory_mb
        if self.catalog_state:
            found.update(catalog_state=self.catalog_state, catalog_access=self.catalog_access,
                         catalog_checked_at=self.catalog_checked_at)  # fmt: skip
        if self.default:
            found["default"] = True
        if self.performance is not None:
            found["scores"] = {"performance": self.performance, "price": self.price, "price_performance": self.value}
        if self.alias:
            found.update(alias=True, resolves_to=self.resolves_to)
        else:
            found["in_aliases"] = self.in_aliases
            found["visible"] = self.visible
        return found

    def managed(self) -> dict[str, Any]:
        """The entry for the management API: also hidden ones, and where scores came from."""
        return {**self.listed(), "scored_by": self.scored_by}

    def but(self, **changes: Any) -> Model:
        return Model(**{**self.__dict__, **changes})


@dataclass
class Relay:
    """An upstream answer passed on as it comes (status, type, a file-like body)."""

    status: int
    content_type: str
    stream: Any
    engine: str = ""  # which engine answered, for a local model


class Errors:
    """The last errors, for the management API and page. Never keys or prompts."""

    def __init__(self, size: int = 50) -> None:
        self.items: deque[dict[str, Any]] = deque(maxlen=size)
        self.lock = threading.Lock()
        self.quiet = threading.local()

    @contextmanager
    def hushed(self) -> Iterator[None]:
        """While open, errors of this thread are kept without their text: what a backend
        says may repeat the request."""
        before = getattr(self.quiet, "on", False)
        self.quiet.on = True
        try:
            yield
        finally:
            self.quiet.on = before

    def add(self, where: str, message: str) -> None:
        if getattr(self.quiet, "on", False):
            message = "details left out: a request of the emergency path"
        with self.lock:
            self.items.appendleft({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                   "where": where, "message": message[:400]})  # fmt: skip

    def list(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.items)


ERRORS = Errors()


def log(text: str) -> None:
    """The service's log: standard error, one line, never a key, code or prompt."""
    print(text, file=sys.stderr, flush=True)


def text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
            elif isinstance(part, dict):
                parts.append(f"[{part.get('type', 'part')} left out: this backend takes text only]")
            else:
                parts.append(str(part))
        return "\n".join(parts)
    return str(content)


def completion(model: str, text: str, tool_calls: list[dict[str, Any]] | None = None,
               finish: str = "stop", usage: dict[str, int] | None = None) -> dict[str, Any]:  # fmt: skip
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if tool_calls:
        message["tool_calls"] = tool_calls
    found: dict[str, Any] = {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }
    if usage:
        found["usage"] = {**usage, "total_tokens": sum(usage.values())}
    return found


def chunks(answer: dict[str, Any]) -> bytes:
    """A whole answer as server-sent events: one chunk with everything, one that ends it."""
    base = {"id": answer["id"], "object": "chat.completion.chunk", "created": answer["created"], "model": answer["model"]}
    choice = answer["choices"][0]
    delta = {k: v for k, v in choice["message"].items() if v is not None}
    if "tool_calls" in delta:
        delta["tool_calls"] = [{"index": n, **call} for n, call in enumerate(delta["tool_calls"])]
    events = [
        {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}]},
    ]
    return b"".join(f"data: {json.dumps(e)}\n\n".encode() for e in events) + b"data: [DONE]\n\n"


class Lane:
    """One backend's queue: `parallel` runs at a time, `waiting` more may wait."""

    def __init__(self, parallel: int, waiting: int) -> None:
        self.slots = threading.BoundedSemaphore(parallel)
        self.limit = parallel + waiting
        self.lock = threading.Lock()
        self.inside = 0

    @contextmanager
    def turn(self, deadline: float, label: str) -> Iterator[None]:
        with self.lock:
            if self.inside >= self.limit:
                raise GatewayError(429, f"{label} is busy: too many requests are waiting; try again shortly "
                                        "(GATEWAY_QUEUE sets how many may wait)", "busy", "rate_limit_error")  # fmt: skip
            self.inside += 1
        try:
            if not self.slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
                raise GatewayError(504, f"{label} was busy for longer than the time limit; try again, or raise "
                                        "GATEWAY_TIMEOUT", "timeout")  # fmt: skip
            try:
                yield
            finally:
                self.slots.release()
        finally:
            with self.lock:
                self.inside -= 1


class Source:
    """A backend of the gateway: its models and its answers."""

    name = ""
    label = ""
    cls = ""

    def models(self) -> list[Model]:
        raise NotImplementedError

    def chat(self, slug: str | None, body: dict[str, Any], deadline: float) -> dict[str, Any] | Relay:
        raise NotImplementedError

    def ready(self) -> bool:
        """Signed in, configured or reachable: its models are offered."""
        raise NotImplementedError

    def offers(self, model_id: str) -> bool | None:
        """Whether the model is in the source's list now; None when the list is unknown."""
        try:
            return model_id in {m.id for m in self.models()}
        except GatewayError:
            return None

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "label": self.label, "class": self.cls, "ready": self.ready()}

    def stop(self) -> None:
        """Stop what it started."""
