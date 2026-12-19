"""The emergency path: while the local engine is down, chosen requests of chosen clients
are answered by a provider a person approved for that.

Off unless a person grants it. A grant names one client (its own key, never the shared
one), one local model or alias, and a fixed chain of provider models. A request leaves
the machine only when all of this holds:

* the gateway's **own** check says the engine is down (consecutive failures); an error of
  one request never counts,
* the path is on (one switch turns every grant off), and, for a grant that asks first, a
  person approved it for this outage,
* the request says `X-Data-Class: shareable`; anything else is confidential,
* it is text only (a fixed list of fields is accepted, everything else refuses), small
  enough, and no secret is recognised in it (or, if chosen, the secrets are removed),
* the client's budget of requests, tokens and time is not used up,
* the provider is approved for emergencies, and the way to it is the outbound proxy.

What leaves is built anew from the accepted fields. Logs, the status and the error list
hold names and counts, never anything a request or a provider said.

State in `state/emergency.json` (0600): the grants, the approved providers, the switch
and what the current outage has used, so that a restart gives no new budget.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from gateway.clients import NAME as CLIENT_NAME
from gateway.common import ERRORS, GatewayError, Relay, Source, log, within
from inference.config import Invalid
from inference.files import write

if TYPE_CHECKING:
    from gateway.server import Gateway

SHAREABLE = "shareable"
CEILINGS = (SHAREABLE,)  # the highest class a grant lets out; "confidential" never leaves
SECRETS = ("refuse", "redact")
ALIAS = re.compile(r"local:[a-z0-9][a-z0-9._-]{0,63}")
# What a grant may use, and how much of it unless the person says otherwise.
DEFAULTS = {
    "requests_per_hour": 30,
    "requests_per_incident": 200,
    "tokens_per_hour": 50_000,
    "tokens_per_incident": 200_000,
    "minutes_per_incident": 120,
    "request_bytes": 32 * 1024,
    "answer_tokens": 1024,
}
MOST = {
    "requests_per_hour": 10_000,
    "requests_per_incident": 100_000,
    "tokens_per_hour": 10_000_000,
    "tokens_per_incident": 100_000_000,
    "minutes_per_incident": 7 * 24 * 60,
    "request_bytes": 256 * 1024,
    "answer_tokens": 32_768,
}
CHECK_EVERY = 5.0  # seconds between the gateway's checks of the engine
CHECK_TIMEOUT = 15.0  # a check that takes longer failed; a busy engine answers sooner
FAILS = 3  # checks in a row that fail before the engine counts as down
GOODS = 6  # checks in a row that succeed before it counts as back
MIN_DOWN = 120.0  # seconds an outage lasts at least, so that a flapping engine does not switch to and fro

# Text only: every field of a request that is accepted. What is not named here (tools,
# functions, files, audio, images, metadata, ...) keeps the whole request on this machine.
BODY = frozenset({"model", "messages", "stream", "temperature", "top_p", "max_tokens", "max_completion_tokens",
                  "stop", "n", "presence_penalty", "frequency_penalty", "seed", "user", "stream_options"})  # fmt: skip
PASSED = ("temperature", "top_p", "presence_penalty", "frequency_penalty", "seed")  # numbers, sent on
MESSAGE = frozenset({"role", "content", "name"})
ROLES = ("system", "developer", "user", "assistant")

# Shapes of secrets. Best effort, never the only control: the class mark and the grant are.
SECRET_SHAPES = tuple(re.compile(p, re.I if i else 0) for p, i in (
    (r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY( BLOCK)?-----[\s\S]*?(-----END [A-Z0-9 ]{0,40}PRIVATE KEY( BLOCK)?-----|\Z)", False),
    (r"\bbearer\s+[A-Za-z0-9._~+/=-]{16,}", True),
    (r"\bbasic\s+[A-Za-z0-9+/=]{16,}", True),
    (r"\b(AKIA|ASIA)[0-9A-Z]{16}\b", False),  # AWS
    (r"\bAIza[0-9A-Za-z_-]{30,}", False),  # Google
    (r"\bgh[pousr]_[A-Za-z0-9]{30,}", False),  # GitHub
    (r"\bgithub_pat_[A-Za-z0-9_]{20,}", False),
    (r"\bglpat-[A-Za-z0-9_-]{20,}", False),  # GitLab
    (r"\bxox[abposr]-[A-Za-z0-9-]{10,}", False),  # Slack
    (r"\bsk-[A-Za-z0-9_-]{20,}", False),  # OpenAI, Anthropic and others
    (r"\bgwk_[A-Za-z0-9_-]{20,}", False),  # this gateway's own client keys
    (r"\beyJ[A-Za-z0-9_-]{8,4096}\.[A-Za-z0-9_-]{8,4096}\.[A-Za-z0-9_-]{8,}", False),  # JSON web tokens
    (r"\b(password|passwd|passwort|pwd|secret|client[_-]?secret|api[_-]?key|access[_-]?key|access[_-]?token|"
     r"auth[_-]?token|token)\b[\"']?\s{0,4}[=:]\s{0,4}[\"']?[^\s\"',;]{4,}", True),
    (r"\b[a-z][a-z0-9+.-]{1,20}://[^/\s:@]{1,128}:[^/\s@]{1,256}@", True),  # an address with a password
))  # fmt: skip


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _refuse(status: int, message: str, code: str) -> GatewayError:
    return GatewayError(status, message, code, "rate_limit_error" if status == 429 else "")


def _content(content: Any) -> str:
    """A message's content as text, or a refusal: only text and lists of text parts."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if not (isinstance(part, dict) and set(part) == {"type", "text"} and part["type"] == "text"
                    and isinstance(part["text"], str)):  # fmt: skip
                break
            parts.append(part["text"])
        else:
            return "\n".join(parts)
    raise _refuse(422, "the local models are not available, and only text can be answered elsewhere: no images, "
                       "files, audio or tool results", "emergency_content_refused")  # fmt: skip


def text_only(body: dict[str, Any]) -> dict[str, Any]:
    """The request built anew from what may leave; refuses anything it does not know."""
    refused = _refuse(422, "the local models are not available, and a request with tools, files or other fields "
                           f"cannot be answered elsewhere; accepted are: {', '.join(sorted(BODY))}",
                      "emergency_content_refused")  # fmt: skip
    if not set(body) <= BODY or body.get("n") not in (None, 1):
        raise refused
    messages = []
    for message in body.get("messages") or []:
        if not (isinstance(message, dict) and set(message) <= MESSAGE and message.get("role") in ROLES):
            raise refused
        messages.append({"role": message["role"], "content": _content(message.get("content"))})
    clean: dict[str, Any] = {"messages": messages}
    for field in PASSED:
        value = body.get(field)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise refused
            clean[field] = value
    stop = body.get("stop")
    if stop is not None:
        stops = [stop] if isinstance(stop, str) else stop
        if not isinstance(stops, list) or not all(isinstance(s, str) for s in stops):
            raise refused
        clean["stop"] = stops
    if body.get("stream"):
        clean["stream"] = True
    return clean


def scrub(clean: dict[str, Any], mode: str) -> int:
    """Look for secrets in every text of the request: refuse, or replace them. Returns how
    many were replaced."""
    found = 0

    def one(text: str) -> str:
        nonlocal found
        for shape in SECRET_SHAPES:
            text, count = shape.subn("[removed]", text)
            if count and mode != "redact":
                raise _refuse(422, "the local models are not available, and this request looks as if it holds a "
                                   "password, key or token: it is not sent elsewhere", "emergency_secret_found")  # fmt: skip
            found += count
        return text

    for message in clean["messages"]:
        message["content"] = one(message["content"])
    if "stop" in clean:
        clean["stop"] = [one(s) for s in clean["stop"]]
    return found


@dataclass
class Answer:
    """A provider's answer, and what the client is told about it."""

    found: dict[str, Any] | Relay
    model: str  # the destination that answered
    stream: bool
    headers: dict[str, str]


class Watch:
    """Whether the engine is down, by the gateway's own checks and nothing else."""

    def __init__(self, down: bool = False) -> None:
        self.down = down
        self.fails = 0
        self.goods = 0
        self.since = 0.0

    def seen(self, ok: bool, now: float, answers: Callable[[], bool]) -> bool | None:
        """One check. True: just declared down; False: just declared back; None: no change.
        Coming back needs checks in a row, a minimum time and a real short answer."""
        if not self.down:
            self.fails = 0 if ok else self.fails + 1
            if self.fails < FAILS:
                return None
            self.down, self.since, self.goods = True, now, 0
            return True
        self.goods = self.goods + 1 if ok else 0
        if self.goods < GOODS or now - self.since < MIN_DOWN:
            return None
        if not answers():
            self.goods = 0
            return None
        self.down, self.fails = False, 0
        return False


class Emergency:
    def __init__(self, gateway: Gateway, clock: Callable[[], float] = time.time) -> None:
        self.gateway = gateway
        self.clock = clock
        self.path = gateway.s.state / "emergency.json"
        self.lock = threading.RLock()
        self.state: dict[str, Any] = {"enabled": True, "providers": [], "grants": {}, "incident": None, "last": None}
        self._load()
        incident = self.state["incident"]
        self.watch = Watch(down=incident is not None)
        if incident is not None:
            self.watch.since = incident["started"]
        self.stopping = threading.Event()
        self.thread: threading.Thread | None = None

    # -- the file ----------------------------------------------------------------------

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            found = json.loads(self.path.read_text(encoding="utf-8"))
            if not (isinstance(found["enabled"], bool) and isinstance(found["providers"], list)
                    and isinstance(found["grants"], dict)):  # fmt: skip
                raise TypeError
        except (OSError, ValueError, KeyError, TypeError):
            # Not taken for "no grants": the next change would overwrite what is left of it.
            raise Invalid(f"{self.path}: the file of the emergency path cannot be read; delete it to start with "
                          "no grants") from None  # fmt: skip
        self.state.update(found)

    def _save(self) -> None:
        write(self.path, json.dumps(self.state, indent=1, sort_keys=True), 0o600)

    # -- what a person sets ------------------------------------------------------------

    def switch(self, given: dict[str, Any]) -> dict[str, Any]:
        enabled = given.get("enabled")
        if not isinstance(enabled, bool):
            raise GatewayError(400, "enabled: true or false", "invalid_request")
        with self.lock:
            self.state["enabled"] = enabled
            self._save()
        log(f"gateway: emergency path switched {'on' if enabled else 'off'}")
        return self.describe()

    def approve_provider(self, given: dict[str, Any]) -> dict[str, Any]:
        name, approved = given.get("name"), given.get("approved", True)
        if not isinstance(name, str) or not isinstance(approved, bool):
            raise GatewayError(400, "name: a subscription backend or cloud connection; approved: true or false",
                               "invalid_request")  # fmt: skip
        source = self.gateway.source(name) if name != "local" else None
        if approved and source is None:
            raise GatewayError(404, f"no subscription backend or cloud connection {name!r}", "unknown_provider")
        with self.lock:
            names = set(self.state["providers"])
            names = names | {name} if approved else names - {name}
            self.state["providers"] = sorted(names)
            self._save()
        return self.describe()

    def grant(self, given: dict[str, Any]) -> dict[str, Any]:
        """One client may leave for one local model or alias, along a fixed chain."""
        unknown = set(given) - {"client", "alias", "chain", "ceiling", "secrets", "ask_first", "beyond_scope", "limits"}
        if unknown:
            raise GatewayError(400, f"unknown fields: {', '.join(sorted(unknown))}", "invalid_request")
        client, alias, chain = given.get("client"), given.get("alias"), given.get("chain")
        if not isinstance(client, str) or not CLIENT_NAME.fullmatch(client) or client not in self.gateway.clients.entries:
            raise GatewayError(404, "client: the name of a client with a key of its own (GET /admin/v1/clients); the "
                                    "shared key gets no grant", "unknown_client")  # fmt: skip
        if not isinstance(alias, str) or not ALIAS.fullmatch(alias):
            raise GatewayError(400, "alias: a local model or alias, such as local:high", "invalid_alias")
        if not isinstance(chain, list) or not 1 <= len(chain) <= 5 or not all(isinstance(c, str) for c in chain):
            raise GatewayError(400, "chain: one to five provider models, in the order they are tried", "invalid_chain")
        ceiling, secrets = given.get("ceiling", SHAREABLE), given.get("secrets", "refuse")
        ask_first, beyond_scope = given.get("ask_first", False), given.get("beyond_scope", False)
        if (ceiling not in CEILINGS or secrets not in SECRETS or not isinstance(ask_first, bool)
                or not isinstance(beyond_scope, bool)):
            raise GatewayError(400, f"ceiling: {', '.join(CEILINGS)}; secrets: {' or '.join(SECRETS)}; ask_first and "
                                    "beyond_scope: true or false", "invalid_request")
        for entry in chain:
            self._destination(entry, client, beyond_scope)
        limits = given.get("limits") or {}
        if not isinstance(limits, dict) or not set(limits) <= set(DEFAULTS) or not all(
            isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= MOST[k] for k, v in limits.items()
        ):
            raise GatewayError(400, "limits: whole numbers for " + ", ".join(f"{k} (1 to {v})" for k, v in MOST.items()),
                               "invalid_limits")  # fmt: skip
        entry = {"chain": chain, "ceiling": ceiling, "secrets": secrets, "ask_first": ask_first,
                 "beyond_scope": beyond_scope, "limits": {**DEFAULTS, **limits}, "created": _now()}
        with self.lock:
            self.state["grants"].setdefault(client, {})[alias] = entry
            self._forget_approval(client, alias)
            self._save()
        log(f"gateway: emergency grant for client={client} alias={alias} chain={','.join(chain)}")
        return self.describe()

    def _destination(self, entry: str, client: str, beyond_scope: bool) -> tuple[Source, str | None]:
        """A concrete model of an approved provider, within what the client's own key may
        reach, unless the grant was made explicitly beyond it (`beyond_scope`)."""
        if not re.fullmatch(r"[\x21-\x7e]{3,200}", entry):  # it goes into a response header
            raise GatewayError(400, "chain: a model id has no spaces or control characters", "invalid_chain")
        prefix, _, slug = entry.partition(":")
        source = self.gateway.source(prefix) if prefix != "local" else None
        if source is None or not slug or slug in ("high", "medium", "low"):
            raise GatewayError(400, f"chain: {entry!r} is not a model of a subscription or cloud provider; aliases "
                                    "are not accepted, name the model", "invalid_chain")  # fmt: skip
        if prefix not in self.state["providers"]:
            raise GatewayError(400, f"{prefix} is not approved for emergencies: approve the provider first",
                               "provider_not_approved")  # fmt: skip
        if not within(source.cls, self.gateway.s.key_scope):
            raise GatewayError(400, f"GATEWAY_KEY_SCOPE ({self.gateway.s.key_scope}) keeps keys from {source.cls} models",
                               "invalid_chain")
        held = self.gateway.clients.entries.get(client)
        if held is None:
            raise GatewayError(404, f"no client {client!r}", "unknown_client")
        scope = self.gateway.clients.limit(held["scope"])
        if not beyond_scope and not within(source.cls, scope):
            raise GatewayError(400, f"the key of {client} has the scope {scope}, which keeps it from {source.cls} "
                                    "models; grant it with beyond_scope (--beyond-scope) to let it leave all the same",
                               "invalid_chain")
        _, wanted, resolved = self.gateway.resolve(entry)
        if resolved != entry:
            raise GatewayError(400, f"chain: {entry!r} is an alias, name the model", "invalid_chain")
        return source, wanted

    def revoke(self, client: str, alias: str | None = None) -> dict[str, Any]:
        with self.lock:
            held = self.state["grants"].get(client, {})
            gone = [a for a in held if alias in (None, a)]
            for name in gone:
                del held[name]
                self._forget_approval(client, name)
            if not held:
                self.state["grants"].pop(client, None)
            if gone:
                self._save()
                log(f"gateway: emergency grant of client={client} removed")
        return {"client": client, "revoked": bool(gone)}

    def approve(self, given: dict[str, Any]) -> dict[str, Any]:
        """For a grant that asks first: yes, for the outage that is on now."""
        client, alias = str(given.get("client", "")), str(given.get("alias", ""))
        with self.lock:
            incident = self.state["incident"]
            if incident is None:
                raise GatewayError(409, "there is no outage to approve: the engine answers", "no_incident")
            if alias not in self.state["grants"].get(client, {}):
                raise GatewayError(404, "no such grant", "unknown_grant")
            if [client, alias] not in incident["approved"]:
                incident["approved"].append([client, alias])
                self._save()
        log(f"gateway: emergency path approved for client={client} alias={alias}")
        return self.describe()

    def _forget_approval(self, client: str, alias: str) -> None:
        if incident := self.state["incident"]:
            incident["approved"] = [a for a in incident["approved"] if a != [client, alias]]

    # -- the outage --------------------------------------------------------------------

    def engine_answers(self) -> bool:
        """Whether a local engine is there, by its own health."""
        engine = self.gateway.engine
        assert engine is not None
        return engine.answers(CHECK_TIMEOUT)

    def real_answer(self) -> bool:
        engine = self.gateway.engine
        assert engine is not None
        try:
            states = engine.states(fresh=True)
            loaded = [str(e.get("id")) for e in states if (e.get("status") or {}).get("value") == "loaded"]
            model = (loaded or [str(e.get("id")) for e in states])[0]
            relay = engine.chat(model, {"messages": [{"role": "user", "content": "Say OK."}], "max_tokens": 4},
                                time.monotonic() + 120)  # fmt: skip
            with relay.stream as stream:
                stream.read()
        except (GatewayError, IndexError, OSError):
            return False
        return relay.status < 400

    def check(self) -> None:
        """One check of the engine; opens or closes the outage. Nothing is checked while
        there is no grant and no outage."""
        if self.gateway.engine is None or not (self.state["grants"] or self.watch.down):
            return
        changed = self.watch.seen(self.engine_answers(), self.clock(), self.real_answer)
        with self.lock:
            if changed is True:
                self.state["incident"] = {"started": self.watch.since, "since": _now(), "count": 0, "tokens": 0,
                                          "by_client": {}, "to": [], "approved": [], "recent": {}}  # fmt: skip
                self._save()
                log("gateway: emergency: the engine is down")
            elif changed is False and (incident := self.state["incident"]):
                self.state["last"] = {"since": incident["since"], "until": _now(), "count": incident["count"]}
                self.state["incident"] = None
                self._save()
                log(f"gateway: emergency: the engine is back; {incident['count']} requests were answered elsewhere")

    def start(self) -> None:
        def run() -> None:
            while not self.stopping.wait(CHECK_EVERY):
                try:
                    self.check()
                except Exception as exc:  # noqa: BLE001 - the watch must not end
                    log(f"gateway: emergency: the check failed: {type(exc).__name__}")

        self.thread = threading.Thread(target=run, daemon=True, name="emergency")
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()

    # -- a request ---------------------------------------------------------------------

    def applies(self, client: str, model: str) -> dict[str, Any] | None:
        """The grant that covers this request now, or None: then it is answered as always."""
        with self.lock:
            if not (client and self.state["enabled"] and self.state["incident"] is not None):
                return None
            found = self.state["grants"].get(client, {}).get(model)
            return dict(found) if found else None

    def _spend(self, client: str, limits: dict[str, int], tokens: int) -> list[Any]:
        """Take one request and its tokens from the client's budget, or refuse."""
        now = self.clock()
        incident = self.state["incident"]
        if now - incident["started"] > limits["minutes_per_incident"] * 60:
            raise _refuse(429, "the emergency path has been on for as long as the grant allows", "emergency_budget")
        mine = incident["by_client"].get(client, {"count": 0, "tokens": 0})
        recent = [r for r in incident["recent"].get(client, []) if now - r[0] < 3600]
        if (
            len(recent) >= limits["requests_per_hour"]
            or mine["count"] >= limits["requests_per_incident"]
            or sum(r[1] for r in recent) + tokens > limits["tokens_per_hour"]
            or mine["tokens"] + tokens > limits["tokens_per_incident"]
        ):
            raise _refuse(429, "the emergency budget of this key is used up", "emergency_budget")
        spent = [now, tokens]
        recent.append(spent)
        incident["recent"][client] = recent
        incident["by_client"][client] = {"count": mine["count"] + 1, "tokens": mine["tokens"] + tokens}
        incident["count"] += 1
        self._save()
        return spent

    def _settle(self, client: str, spent: list[Any], used: int) -> None:
        """What the provider says it used replaces the estimate."""
        with self.lock:
            incident = self.state["incident"]
            if incident is None or client not in incident["by_client"]:
                return
            incident["by_client"][client]["tokens"] += used - spent[1]
            spent[1] = used
            self._save()

    def _proxied(self, source: Source) -> bool:
        """Whether the way to this provider is the outbound proxy (the application's allowlist)."""
        base = getattr(source, "base", "")
        if not base:  # a subscription's command-line tool: it gets the proxy in its environment
            env = self.gateway.s.passed_env
            return bool(env.get("HTTPS_PROXY") or env.get("https_proxy"))
        host = urllib.parse.urlsplit(base).netloc
        return bool(urllib.request.getproxies().get("https")) and not urllib.request.proxy_bypass(host)

    def serve(self, client: str, model: str, grant: dict[str, Any], body: dict[str, Any],
              classes: list[str], deadline: float) -> Answer:  # fmt: skip
        """Answer a request along the grant's chain, if everything allows it."""
        if grant["ask_first"]:
            with self.lock:
                incident = self.state["incident"]  # it may have just ended
                if incident is None or [client, model] not in incident["approved"]:
                    raise _refuse(503, "the local models are not available; a person has to approve the emergency path "
                                       "for this outage first", "emergency_waiting")  # fmt: skip
        if not classes or any(c.strip().lower() != SHAREABLE for c in classes) or grant["ceiling"] != SHAREABLE:
            raise _refuse(503, "the local models are not available, and only requests marked with the header "
                               "X-Data-Class: shareable are answered elsewhere", "emergency_not_shareable")  # fmt: skip
        limits = grant["limits"]
        clean = text_only(body)
        size = len(json.dumps(clean, ensure_ascii=False).encode())
        if size > limits["request_bytes"]:
            raise _refuse(413, f"the local models are not available, and the request is larger than the "
                               f"{limits['request_bytes']} bytes the grant lets out", "emergency_too_large")  # fmt: skip
        redacted = scrub(clean, grant["secrets"])
        wanted = body.get("max_completion_tokens") or body.get("max_tokens")
        most = limits["answer_tokens"]
        clean["max_tokens"] = min(wanted, most) if isinstance(wanted, int) and wanted > 0 else most
        with self.lock:
            if not self.state["enabled"] or self.state["incident"] is None:
                raise _refuse(503, "the local models are not available", "emergency_off")
            spent = self._spend(client, limits, size // 4 + clean["max_tokens"])
        for entry in grant["chain"]:
            with ERRORS.hushed():  # a provider may repeat the request in its error
                try:
                    source, slug = self._destination(entry, client, grant.get("beyond_scope") is True)
                    if not source.ready() or not self._proxied(source):
                        log(f"gateway: emergency: {entry} is not ready or not behind the proxy")
                        continue
                    # Looked at again for every try: the switch ends it at once.
                    if self.applies(client, model) is None:
                        raise _refuse(503, "the local models are not available", "emergency_off")
                    found = source.chat(slug, {**clean, "model": entry}, deadline)
                except GatewayError as exc:
                    if exc.code == "emergency_off":
                        raise
                    log(f"gateway: emergency: {entry} failed: {exc.status} {exc.code}")
                    continue
                except Exception as exc:  # noqa: BLE001 - its text may repeat the request
                    log(f"gateway: emergency: {entry} failed: {type(exc).__name__}")
                    continue
            if isinstance(found, Relay) and found.status >= 400:
                found.stream.close()
                log(f"gateway: emergency: {entry} answered {found.status}")
                continue
            if isinstance(found, dict) and isinstance(used := (found.get("usage") or {}).get("total_tokens"), int):
                self._settle(client, spent, used)
            with self.lock:
                if (incident := self.state["incident"]) and entry not in incident["to"]:
                    incident["to"].append(entry)
                    self._save()
            log(f"gateway: emergency client={client} alias={model} to={entry} class={SHAREABLE} bytes={size}"
                f"{f' redacted={redacted}' if redacted else ''}")  # fmt: skip
            headers = {"x-fallback": "emergency", "x-fallback-reason": "local_engine_down",
                       "x-model-requested": model, "x-model-resolved": entry}  # fmt: skip
            return Answer(found, entry, bool(clean.get("stream")), headers)
        raise GatewayError(502, "the local models are not available, and no provider of the emergency chain answered",
                           "emergency_failed")  # fmt: skip

    # -- what it says ------------------------------------------------------------------

    def available(self) -> list[dict[str, Any]]:
        """The providers a chain may name: whether each is ready, the host it is reached
        at (cloud connections; the tools of subscriptions have their own) and its models."""
        found = []
        for source in self.gateway.sources():
            if source.cls == "local":
                continue
            try:
                ready = source.ready()
                models = [m.id for m in source.models()] if ready else []
            except GatewayError:
                ready, models = False, []
            host = urllib.parse.urlsplit(getattr(source, "base", "")).hostname
            found.append({"name": source.name, "class": source.cls, "ready": ready, "host": host, "models": models})
        return found

    def describe(self, available: bool = False) -> dict[str, Any]:
        more = {"available": self.available()} if available else {}  # may ask the providers: not under the lock
        with self.lock:
            incident = self.state["incident"]
            grants = [{"client": c, "alias": a, "beyond_scope": g.get("beyond_scope") is True,
                       **{k: g[k] for k in ("chain", "ceiling", "secrets", "ask_first", "limits", "created")}}
                      for c, held in sorted(self.state["grants"].items()) for a, g in sorted(held.items())]  # fmt: skip
            active = bool(incident is not None and self.state["enabled"] and grants)
            approved = incident["approved"] if incident else []
            return {
                **more,
                "enabled": self.state["enabled"],
                "providers": list(self.state["providers"]),
                "grants": grants,
                "engine_down": incident is not None,
                "active": active,
                "since": incident["since"] if incident else None,
                "count": incident["count"] if incident else 0,
                "by_client": {c: v["count"] for c, v in incident["by_client"].items()} if incident else {},
                "to": list(incident["to"]) if incident else [],
                "waiting": [{"client": g["client"], "alias": g["alias"]} for g in grants
                            if active and g["ask_first"] and [g["client"], g["alias"]] not in approved],  # fmt: skip
                "last": self.state["last"],
            }
