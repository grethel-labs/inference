"""The cloud class: model APIs reached with a key, configured through the management
API and kept in the gateway's state volume.

Kinds of connection:

- `openai`: any OpenAI-compatible API (OpenAI, Gemini's OpenAI endpoint, Mistral,
  OpenRouter, a server of one's own). Requests and answers are passed on as they are.
- `anthropic`: Anthropic's Messages API. Requests are translated from OpenAI's chat
  format and back, tool calls included.
- `ollama-cloud`: Ollama's cloud API with a key (https://ollama.com, native `/api/chat`),
  translated the same way.

Model ids: `<connection id>:<the provider's model id>`, e.g. `anthropic:claude-…`.

API keys are encrypted at rest (AES-256-GCM, the key derived with HKDF-SHA256 from the
generated secret `GATEWAY_SECRET_KEY`, the connection id as associated data). No API
answer and no page ever contains one again; they can only be replaced.
"""

from __future__ import annotations

import base64
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from gateway.common import ERRORS, RESERVED, GatewayError, Lane, Model, Relay, completion, text_of
from gateway.discovery import RemoteSource
from gateway.settings import Settings
from inference.files import write

ID = re.compile(r"[a-z][a-z0-9-]{1,30}")
KINDS = ("openai", "anthropic", "ollama-cloud")
# Presets: a kind and its address. The adapter's outbound allowlist names these hosts.
PRESETS: dict[str, dict[str, str]] = {
    "openai": {"kind": "openai", "base_url": "https://api.openai.com/v1", "label": "OpenAI"},
    "anthropic": {"kind": "anthropic", "base_url": "https://api.anthropic.com", "label": "Anthropic"},
    "gemini": {"kind": "openai", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
               "label": "Google Gemini API"},
    "mistral": {"kind": "openai", "base_url": "https://api.mistral.ai/v1", "label": "Mistral"},
    "openrouter": {"kind": "openai", "base_url": "https://openrouter.ai/api/v1", "label": "OpenRouter"},
    "ollama-cloud": {"kind": "ollama-cloud", "base_url": "https://ollama.com", "label": "Ollama Cloud"},
}  # fmt: skip
ANTHROPIC_VERSION = "2023-06-01"
FINISH = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "tool_use": "tool_calls",
          "refusal": "content_filter", "stop": "stop", "length": "length"}  # fmt: skip


class Sealed:
    """Encryption of the API keys at rest."""

    def __init__(self, secret: str) -> None:
        hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"inference-gateway", info=b"cloud connection keys v1")
        self.aead = AESGCM(hkdf.derive(secret.encode()))

    def seal(self, value: str, bound: str) -> str:
        nonce = os.urandom(12)
        return "v1:" + base64.b64encode(nonce + self.aead.encrypt(nonce, value.encode(), bound.encode())).decode()

    def open(self, sealed: str, bound: str) -> str:
        if not sealed.startswith("v1:"):
            raise ValueError("not a sealed value")
        raw = base64.b64decode(sealed[3:])
        try:
            return self.aead.decrypt(raw[:12], raw[12:], bound.encode()).decode()
        except InvalidTag:
            raise ValueError("the key cannot be decrypted: the gateway's secret changed; add the key again") from None


def _context(ca_pem: str) -> ssl.SSLContext:
    """The system's authorities, or only the one given for this connection."""
    context = ssl.create_default_context(cadata=ca_pem) if ca_pem else ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _json(url: str, headers: dict[str, str], body: Any = None, timeout: float = 30,
          context: ssl.SSLContext | None = None) -> tuple[int, Any]:  # fmt: skip
    request = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,  # noqa: S310
                                     headers={**headers, "content-type": "application/json"},
                                     method="POST" if body is not None else "GET")  # fmt: skip
    try:
        with _opener(context).open(request, timeout=timeout) as answer:
            return answer.status, json.loads(answer.read() or b"{}")
    except Redirected as exc:
        raise _redirect_refused(exc, str(urllib.parse.urlsplit(url).hostname)) from None
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except (OSError, ValueError) as exc:
        raise GatewayError(502, f"{urllib.parse.urlsplit(url).hostname} did not answer: {exc}", "upstream_down") from exc


class Redirected(urllib.error.HTTPError):
    """A provider answered with a redirect. It is not followed: the request carries the
    connection's key, which goes to the address that was configured and nowhere else."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any,
                         newurl: str) -> urllib.request.Request | None:  # fmt: skip
        raise Redirected(req.full_url, code, "redirect not followed", headers, fp)


def _redirect_refused(exc: Redirected, name: str) -> GatewayError:
    exc.close()
    message = f"{name} answered with a redirect ({exc.code}), which is not followed with the key: check its base_url"
    return GatewayError(502, message, "upstream_error")


def _opener(context: ssl.SSLContext | None) -> urllib.request.OpenerDirector:
    """Proxies from the environment (the egress allowlist); the connection's authorities;
    no redirects."""
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=context or _context("")), _NoRedirect)


def _reason(found: Any) -> str:
    if isinstance(found, dict):
        error = found.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error)[:300]
        if error:
            return str(error)[:300]
    return ""


# -- translation: OpenAI chat <-> Anthropic Messages -------------------------------------------


def _arguments(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw) if raw.strip() else {}
        except ValueError:
            return {"_raw": raw}
    return raw if raw is not None else {}


def to_anthropic(body: dict[str, Any], model: str) -> dict[str, Any]:
    system: list[str] = []
    messages: list[dict[str, Any]] = []

    def add(role: str, blocks: list[dict[str, Any]]) -> None:
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"] += blocks
        else:
            messages.append({"role": role, "content": blocks})

    for m in body.get("messages") or []:
        role = m.get("role")
        if role in ("system", "developer"):
            system.append(text_of(m.get("content")))
        elif role == "tool":
            add("user", [{"type": "tool_result", "tool_use_id": str(m.get("tool_call_id", "")),
                          "content": text_of(m.get("content"))}])  # fmt: skip
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            if text_of(m.get("content")).strip():
                blocks.append({"type": "text", "text": text_of(m.get("content"))})
            for call in m.get("tool_calls") or []:
                function = call.get("function") or {}
                blocks.append({"type": "tool_use", "id": str(call.get("id", "")), "name": str(function.get("name", "")),
                               "input": _arguments(function.get("arguments"))})  # fmt: skip
            add("assistant", blocks or [{"type": "text", "text": ""}])
        else:
            add("user", [{"type": "text", "text": text_of(m.get("content"))}])
    found: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": int(body.get("max_completion_tokens") or body.get("max_tokens") or 4096),
    }
    if system:
        found["system"] = "\n\n".join(system)
    for key in ("temperature", "top_p"):
        if body.get(key) is not None:
            found[key] = body[key]
    if body.get("stop"):
        found["stop_sequences"] = body["stop"] if isinstance(body["stop"], list) else [body["stop"]]
    if body.get("tools"):
        found["tools"] = [
            {"name": t["function"]["name"], "description": t["function"].get("description", ""),
             "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}}
            for t in body["tools"] if isinstance(t, dict) and t.get("type") == "function"
        ]  # fmt: skip
        choice = body.get("tool_choice")
        if choice == "required":
            found["tool_choice"] = {"type": "any"}
        elif choice == "none":
            found["tool_choice"] = {"type": "none"}
        elif isinstance(choice, dict) and choice.get("type") == "function":
            found["tool_choice"] = {"type": "tool", "name": choice["function"]["name"]}
    return found


def from_anthropic(found: dict[str, Any], model: str) -> dict[str, Any]:
    text = "".join(b.get("text", "") for b in found.get("content", []) if b.get("type") == "text")
    calls = [{"id": b.get("id"), "type": "function",
              "function": {"name": b.get("name"), "arguments": json.dumps(b.get("input") or {})}}
             for b in found.get("content", []) if b.get("type") == "tool_use"]  # fmt: skip
    usage = found.get("usage") or {}
    return completion(model, text, calls, FINISH.get(str(found.get("stop_reason")), "stop"),
                      {"prompt_tokens": int(usage.get("input_tokens") or 0),
                       "completion_tokens": int(usage.get("output_tokens") or 0)})  # fmt: skip


# -- translation: OpenAI chat <-> Ollama /api/chat ---------------------------------------------


def to_ollama(body: dict[str, Any], model: str) -> dict[str, Any]:
    messages = []
    names = {}
    for m in body.get("messages") or []:
        entry: dict[str, Any] = {"role": m.get("role", "user"), "content": text_of(m.get("content"))}
        if m.get("tool_calls"):
            entry["tool_calls"] = [{"function": {"name": c["function"]["name"],
                                                 "arguments": _arguments(c["function"].get("arguments"))}}
                                   for c in m["tool_calls"]]  # fmt: skip
            names.update({c.get("id"): c["function"]["name"] for c in m["tool_calls"]})
        if m.get("role") == "tool" and m.get("tool_call_id") in names:
            entry["tool_name"] = names[m["tool_call_id"]]
        messages.append(entry)
    found: dict[str, Any] = {"model": model, "messages": messages, "stream": False}
    options = {}
    if body.get("temperature") is not None:
        options["temperature"] = body["temperature"]
    if body.get("max_tokens") or body.get("max_completion_tokens"):
        options["num_predict"] = int(body.get("max_completion_tokens") or body["max_tokens"])
    if options:
        found["options"] = options
    if body.get("tools"):
        found["tools"] = body["tools"]
    return found


def from_ollama(found: dict[str, Any], model: str) -> dict[str, Any]:
    message = found.get("message") or {}
    calls = [{"id": f"call_{n}", "type": "function",
              "function": {"name": (c.get("function") or {}).get("name"),
                           "arguments": json.dumps((c.get("function") or {}).get("arguments") or {})}}
             for n, c in enumerate(message.get("tool_calls") or [])]  # fmt: skip
    finish = "tool_calls" if calls else FINISH.get(str(found.get("done_reason")), "stop")
    return completion(model, str(message.get("content") or ""), calls, finish,
                      {"prompt_tokens": int(found.get("prompt_eval_count") or 0),
                       "completion_tokens": int(found.get("eval_count") or 0)})  # fmt: skip


# -- connections -------------------------------------------------------------------------------


class Connection(RemoteSource):
    cls = "cloud"

    def __init__(self, entry: dict[str, Any], key: str, settings: Settings) -> None:
        super().__init__()
        self.entry = entry
        self.name = entry["id"]
        self.kind = entry["kind"]
        self.label = entry.get("label") or entry["id"]
        self.base = entry["base_url"].rstrip("/")
        self.only = list(entry.get("models") or [])
        self.key = key
        self.context = _context(entry.get("ca_pem") or "")
        self.lane = Lane(4, settings.queue + 4)
        # Arbitrary compatible endpoints and Ollama tags may report a generic list
        # even when the request uses the connection's key.
        hostname = urllib.parse.urlsplit(self.base).hostname
        account_catalogs = {"api.anthropic.com", "api.openai.com", "api.mistral.ai", "openrouter.ai", "eu.openrouter.ai"}
        self.router_catalog = self.kind == "openai" and hostname in {"openrouter.ai", "eu.openrouter.ai"}
        self.catalog_access = "account" if hostname in account_catalogs and self.kind != "ollama-cloud" else "unconfirmed"

    def headers(self) -> dict[str, str]:
        if self.kind == "anthropic":
            return {"x-api-key": self.key, "anthropic-version": ANTHROPIC_VERSION}
        return {"authorization": f"Bearer {self.key}"}

    def ready(self) -> bool:
        return bool(self.key)

    def describe(self) -> dict[str, Any]:
        catalog = self.describe_catalog()
        found = {**super().describe(), "kind": self.kind, "base_url": self.base, "models": self.only or None,
                 "catalog": catalog}  # fmt: skip
        if catalog.get("error"):
            found["error"] = catalog["error"]
        return found

    def _models_for(self, ids: list[str]) -> list[Model]:
        return [Model(f"{self.name}:{i}", self.name, self.cls, tools=True) for i in dict.fromkeys(ids)]

    def configured_models(self) -> list[Model]:
        return self._models_for(self.only)

    def discover(self) -> list[Model]:
        route = {"openai": "/models", "anthropic": "/v1/models?limit=1000", "ollama-cloud": "/api/tags"}[self.kind]
        if self.router_catalog:
            route = "/models/user"
        entries_key = "models" if self.kind == "ollama-cloud" else "data"
        models: dict[str, Model] = {}
        cursors: set[str] = set()
        path = route
        while True:
            try:
                status, found = _json(self.base + path, self.headers(), timeout=20, context=self.context)
            except GatewayError as exc:
                raise GatewayError(502, "the provider's model listing did not answer", "catalog_unavailable") from exc
            if status != 200:
                raise GatewayError(502, f"listing models answered {status}", "catalog_unavailable")
            entries = found.get(entries_key) if isinstance(found, dict) else None
            if not isinstance(entries, list):
                raise GatewayError(502, "the provider returned an invalid model listing", "catalog_unavailable")
            for entry in entries:
                model_id = (entry.get("id") or entry.get("name")) if isinstance(entry, dict) else None
                if not isinstance(model_id, str) or not model_id:
                    raise GatewayError(502, "the provider returned an invalid model id", "catalog_unavailable")
                context = entry.get("context_length") or entry.get("max_context_length")
                supported = entry.get("supported_parameters")
                model_tools = "tools" in supported if isinstance(supported, list) else True
                features = entry.get("capabilities")
                if isinstance(features, dict) and isinstance(features.get("function_calling"), bool):
                    model_tools = features["function_calling"]
                models[model_id] = Model(f"{self.name}:{model_id}", self.name, self.cls,
                                         context if isinstance(context, int) and not isinstance(context, bool)
                                         and context > 0 else None, tools=model_tools)  # fmt: skip
            if self.kind != "anthropic" or not found.get("has_more"):
                break
            cursor = found.get("last_id")
            if not isinstance(cursor, str) or not cursor or cursor in cursors or len(cursors) >= 9:
                raise GatewayError(502, "the provider's model listing did not finish paging", "catalog_unavailable")
            cursors.add(cursor)
            path = route + "&" + urllib.parse.urlencode({"after_id": cursor})
        if not self.only:
            return list(models.values())
        return [models.get(i) or Model(f"{self.name}:{i}", self.name, self.cls, tools=True)
                for i in dict.fromkeys(self.only) if i in models or self.catalog_access == "unconfirmed"]

    def chat(self, slug: str | None, body: dict[str, Any], deadline: float) -> dict[str, Any] | Relay:
        if not slug:
            raise GatewayError(404, f"name a model: {self.name}:MODEL, as GET /v1/models lists them", "model_not_found")
        if self.only and slug not in self.only:
            raise GatewayError(404, f"the connection {self.name} offers only: {', '.join(self.only)}", "model_not_found")
        model = f"{self.name}:{slug}"
        with self.lane.turn(deadline, self.label):
            left = max(1.0, deadline - time.monotonic())
            if self.kind == "openai":
                return self._pass_on({**body, "model": slug}, left)
            if self.kind == "anthropic":
                status, found = _json(self.base + "/v1/messages", self.headers(), to_anthropic(body, slug), left,
                                      self.context)
                translate = from_anthropic
            else:
                status, found = _json(self.base + "/api/chat", self.headers(), to_ollama(body, slug), left, self.context)
                translate = from_ollama
        if status != 200 or not isinstance(found, dict):
            message = f"{self.label} answered {status}: {_reason(found) or 'no reason given'}"
            ERRORS.add(self.name, message)
            raise GatewayError(status if status in (400, 404, 413, 422, 429) else 502, message, "upstream_error")
        return translate(found, model)

    def _pass_on(self, body: dict[str, Any], timeout: float) -> Relay:
        request = urllib.request.Request(self.base + "/chat/completions", data=json.dumps(body).encode(),  # noqa: S310
                                         headers={**self.headers(), "content-type": "application/json"},
                                         method="POST")  # fmt: skip
        try:
            answer = _opener(self.context).open(request, timeout=timeout)
        except Redirected as exc:
            error = _redirect_refused(exc, self.label)
            ERRORS.add(self.name, error.message)
            raise error from None
        except urllib.error.HTTPError as exc:
            ERRORS.add(self.name, f"chat answered {exc.code}")
            return Relay(exc.code, exc.headers.get("content-type", "application/json"), exc)
        except OSError as exc:
            raise GatewayError(502, f"{self.label} did not answer: {exc}", "upstream_down") from exc
        return Relay(answer.status, answer.headers.get("content-type", "application/json"), answer)


class Connections:
    """The configured connections, in `state/connections.json`, keys sealed."""

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.path = settings.state / "connections.json"
        self.sealed = Sealed(settings.secret_key)
        self.lock = threading.Lock()
        self.live: dict[str, Connection] = {}
        self.broken: dict[str, str] = {}
        self.reload()

    def _entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return list(json.loads(self.path.read_text()).get("connections", []))

    def reload(self) -> None:
        live, broken = {}, {}
        for entry in self._entries():
            try:
                key = self.sealed.open(entry["key"], entry["id"])
            except (ValueError, KeyError) as exc:
                broken[entry["id"]] = str(exc)
                continue
            current = self.live.get(entry["id"])
            live[entry["id"]] = current if current is not None and current.entry == entry else (
                Connection(entry, key, self.s))
        self.live, self.broken = live, broken

    def describe(self) -> list[dict[str, Any]]:
        """For the management API: everything but the keys."""
        found = [c.describe() for c in self.live.values()]
        found += [{"name": n, "class": "cloud", "ready": False, "error": why} for n, why in self.broken.items()]
        return found

    def add(self, given: dict[str, Any]) -> dict[str, Any]:
        cid = str(given.get("id") or given.get("preset") or "")
        preset = PRESETS.get(str(given.get("preset") or ""), {})
        kind = str(given.get("kind") or preset.get("kind") or "")
        base = str(given.get("base_url") or preset.get("base_url") or "").rstrip("/")
        key = str(given.get("api_key") or "")
        if not ID.fullmatch(cid) or cid in RESERVED:
            raise GatewayError(400, "id: 2 to 31 small letters, digits or '-', starting with a letter, and not one of "
                                    + ", ".join(sorted(RESERVED)), "invalid_id")  # fmt: skip
        if kind not in KINDS:
            raise GatewayError(400, f"kind: one of {', '.join(KINDS)} (or a preset: {', '.join(PRESETS)})", "invalid_kind")
        parsed = urllib.parse.urlsplit(base)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.query:
            raise GatewayError(400, "base_url: an https:// address without user or query", "invalid_url")
        if not 8 <= len(key) <= 4096 or any(c.isspace() for c in key):
            raise GatewayError(400, "api_key: the provider's key, without spaces", "invalid_key")
        ca_pem = str(given.get("ca_pem") or "")
        if ca_pem:
            try:
                _context(ca_pem)
            except (ssl.SSLError, ValueError):
                raise GatewayError(400, "ca_pem: a PEM certificate authority", "invalid_ca") from None
        models = given.get("models") or []
        if not isinstance(models, list) or not all(isinstance(m, str) and m for m in models):
            raise GatewayError(400, "models: a list of the provider's model ids, or nothing for all", "invalid_models")
        entry = {"id": cid, "kind": kind, "label": str(given.get("label") or preset.get("label") or cid)[:80],
                 "base_url": base, "models": models, "ca_pem": ca_pem or None, "key": self.sealed.seal(key, cid),
                 "added": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}  # fmt: skip
        with self.lock:
            entries = [e for e in self._entries() if e["id"] != cid] + [entry]
            write(self.path, json.dumps({"connections": entries}, indent=1), 0o600)
            self.reload()
        return {k: v for k, v in entry.items() if k != "key"}

    def remove(self, cid: str) -> dict[str, Any]:
        with self.lock:
            entries = self._entries()
            if cid not in {e["id"] for e in entries}:
                raise GatewayError(404, f"no connection {cid}; GET /admin/v1/connections lists them", "not_found")
            write(self.path, json.dumps({"connections": [e for e in entries if e["id"] != cid]}, indent=1), 0o600)
            self.reload()
        return {"removed": cid}
