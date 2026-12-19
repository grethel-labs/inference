"""The local class: one or more engines (this repository's inference image, llama.cpp
in router mode): the one of this application, reached over its internal network, and
engines that run as services of their own, which OpsTend connects (settings.py).

An engine speaks HTTPS with an authority of its own. Where the gateway is given that
authority, certificate and name are verified against it. The engine of the application
is not: the gateway cannot read its authority, so it trusts its certificate on first use
and keeps it in its state (`engine.pem`). Over a connection that showed the kept
certificate it then asks the engine's control API for the authority that signed it
(`GET /control/v1/authority`) and keeps that too (`engine-ca.pem`). A different
certificate is taken only when that authority signed it, which is how the engine's
renewals (60 days before the end) reach the gateway; any other is refused, and can be
trusted again through the management API after the engine's state was reset.

A model is answered by an engine that has it, one with it loaded first; when that one
does not answer, the next. The answer's `x-engine` header names it. An engine that
shows a certificate that does not verify is never passed over silently into another
class: it is an error, not an outage.

Model ids: `local:<id of the model table>`. The router loads a model when it is asked
for; with `INFERENCE_MODELS_MAX=1` loading one unloads the other.

More models of the table are downloaded through the engine's control API (its own
port, the same certificate and key; inference/control.py): the gateway cannot write
the engine's volume.
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from gateway.common import ERRORS, GatewayError, Lane, Model, Relay, Source, log
from gateway.settings import EngineAt, Settings
from inference import certs, table


AUTHORITY_RETRY_SECONDS = 600


def _signed_by(pem: str, authority: Path) -> bool:
    """Whether `authority` signed the certificate `pem`, and it is valid now."""
    with tempfile.TemporaryDirectory() as folder:
        shown = Path(folder) / "shown.pem"
        shown.write_text(pem)
        return certs.signed_by(shown, authority)


class Engine(Source):
    name = "engine"
    label = "Local engine (llama.cpp)"
    cls = "local"

    def __init__(self, settings: Settings, at: EngineAt) -> None:
        self.s = settings
        self.at = at
        parsed = urllib.parse.urlsplit(at.url)
        self.host = parsed.hostname or ""
        self.port = parsed.port or 443
        # Keep the existing pin for a bundled engine. Each separately wired engine
        # must retain its own trust decision.
        filename = "engine" if at.name == "engine" else f"engine-{at.name}"
        self.pin = settings.state / f"{filename}.pem"
        self.authority = settings.state / f"{filename}-ca.pem"
        self._ask_authority_after = 0.0  # monotonic time; an engine without the route is asked again later
        self.lane = Lane(4, settings.queue + 4)
        self.known = {m["id"]: m for m in table.load().values()}
        self.lock = threading.Lock()
        self._state: tuple[float, list[dict[str, Any]]] | None = None
        self._added: tuple[float, dict[str, dict[str, Any]]] = (0.0, {})

    # -- the connection ------------------------------------------------------------------

    def _context(self) -> ssl.SSLContext:
        if self.at.ca_file:
            # Only the engine's own authority, and its name or address must match.
            verified = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            verified.minimum_version = ssl.TLSVersion.TLSv1_2
            verified.load_verify_locations(cafile=self.at.ca_file)
            return verified
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # the certificate is compared with the kept one below
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return context

    def _check(self, shown: bytes) -> None:
        pem = ssl.DER_cert_to_PEM_cert(shown)
        with self.lock:
            if not self.pin.exists():
                self.pin.write_text(pem)
                log(f"gateway: the engine's certificate is trusted from now on (first use, {self.host})")
                return
            kept = self.pin.read_text()
            if kept == pem:
                return
            if self.authority.exists() and _signed_by(pem, self.authority):
                self.pin.write_text(pem)
                log("gateway: the engine renewed its certificate; its authority signed the new one")
                return
        raise GatewayError(502, "the engine shows another certificate than the one the gateway trusts; if its state "
                                "was reset, trust it again: POST /admin/v1/engine/trust", "engine_untrusted")  # fmt: skip

    def _learn_authority(self) -> None:
        """Keep the authority that signed the kept certificate, so that the engine's
        renewed ones are taken. It is asked for over a connection that showed the kept
        certificate, and kept only when it signed that one."""
        if self.at.ca_file or self.at.control is None or self.authority.exists():
            return
        if time.monotonic() < self._ask_authority_after:
            return
        self._ask_authority_after = time.monotonic() + AUTHORITY_RETRY_SECONDS
        try:
            answer = self.open("GET", "/control/v1/authority", timeout=15, port=self.at.control)
            with answer:
                data = answer.read()
            found = json.loads(data) if answer.status == 200 else {}
        except (GatewayError, OSError, http.client.HTTPException, ValueError):
            return  # an engine without the route: its certificate stays pinned as it is
        ca_pem = found.get("ca_pem") if isinstance(found, dict) else None
        if not isinstance(ca_pem, str) or "-----BEGIN CERTIFICATE-----" not in ca_pem:
            return
        with self.lock:
            if not self.pin.exists() or self.authority.exists():
                return
            with tempfile.TemporaryDirectory() as folder:
                candidate = Path(folder) / "ca.pem"
                candidate.write_text(ca_pem)
                if not certs.signed_by(self.pin, candidate):
                    log(f"gateway: the engine {self.at.name} named an authority that did not sign its certificate")
                    return
            self.authority.write_text(ca_pem)
        log(f"gateway: the authority of the engine {self.at.name} is kept; its renewed certificates are trusted")

    def trust_again(self) -> dict[str, Any]:
        if self.at.ca_file:
            return {"trusted": True}  # its authority is given; nothing is remembered
        with self.lock:
            self.pin.unlink(missing_ok=True)
            self.authority.unlink(missing_ok=True)
        self._ask_authority_after = 0.0
        self.request("GET", "/health", timeout=15)
        return {"trusted": True}

    def connect(self, timeout: float, port: int | None = None) -> http.client.HTTPSConnection:
        connection = None
        try:
            target_port = port or self.port
            host, destination = self.at.proxy or (self.host, target_port)
            connection = http.client.HTTPSConnection(
                host, destination, timeout=timeout, context=self._context())  # fmt: skip
            if self.at.proxy:
                connection.set_tunnel(self.host, target_port)
            for attempt in range(3):  # a container network's name server sometimes misses one lookup
                try:
                    connection.connect()
                    break
                except socket.gaierror:
                    if attempt == 2:
                        raise
                    time.sleep(0.5)
            assert connection.sock is not None
            if not self.at.ca_file:
                shown = connection.sock.getpeercert(binary_form=True)
                if not shown:
                    raise GatewayError(502, "the engine showed no certificate", "engine_untrusted")
                self._check(shown)
        except ssl.SSLCertVerificationError as exc:
            if connection:
                connection.close()
            raise GatewayError(502, f"the certificate of the engine {self.at.name} does not verify against its "
                                    f"authority: {exc.verify_message}", "engine_untrusted") from exc  # fmt: skip
        except (OSError, ssl.SSLError) as exc:
            if connection:
                connection.close()
            raise GatewayError(502, f"the engine does not answer at {self.at.url}: {exc}", "engine_down") from exc
        except GatewayError:
            if connection:
                connection.close()
            raise
        return connection

    def open(self, method: str, path: str, body: Any = None, timeout: float = 30,
             port: int | None = None) -> http.client.HTTPResponse:  # fmt: skip
        connection = self.connect(timeout, port)
        if port is None:
            self._learn_authority()
        try:
            connection.request(method, path, body=json.dumps(body).encode() if body is not None else None,
                               headers={"authorization": f"Bearer {self.at.key}",
                                        "content-type": "application/json"})  # fmt: skip
            return connection.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            connection.close()
            raise GatewayError(502, f"the engine did not answer {path}: {exc}", "engine_down") from exc

    def request(self, method: str, path: str, body: Any = None, timeout: float = 30) -> Any:
        answer = self.open(method, path, body, timeout)
        with answer:
            data = answer.read()
        if answer.status >= 400:
            try:
                reason = json.loads(data).get("error", {}).get("message", "")
            except (ValueError, AttributeError):
                reason = ""
            raise GatewayError(502 if answer.status >= 500 else answer.status,
                               f"the engine answered {answer.status} to {path}: {reason}".strip(": "), "engine_error")  # fmt: skip
        return json.loads(data or b"{}")

    def control(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        """The engine's control API: status and answer as it gave them."""
        if self.at.control is None:
            raise GatewayError(404, f"the engine {self.at.name} has no control API", "engine_control")
        answer = self.open(method, "/control/v1" + path, body, timeout=30, port=self.at.control)
        with answer:
            data = answer.read()
        try:
            found = json.loads(data or b"{}")
        except ValueError:
            found = {}
        if answer.status >= 400:
            reason = found.get("error") if isinstance(found, dict) else ""
            raise GatewayError(answer.status if answer.status < 500 else 502, f"the engine: {reason or answer.status}",
                               "engine_control")  # fmt: skip
        self._state = None
        return answer.status, found

    def table(self) -> dict[str, Any]:
        """The model table as the engine sees it, with each model's load state."""
        _, found = self.control("GET", "/models")
        try:
            loaded = {str(e.get("id")): (e.get("status") or {}).get("value") for e in self.states(fresh=True)}
        except GatewayError:
            loaded = {}
        for entry in found.get("models", []):
            entry["id"] = f"local:{entry['id']}"
            entry["state"] = loaded.get(entry["id"][len("local:") :], "not offered")
        found["refused"] = {f"local:{k}": v for k, v in (found.get("refused") or {}).items()}
        self._added = (time.monotonic(), {e["id"][len("local:") :]: e for e in found.get("models", [])})
        return dict(found)

    def _known(self, mid: str) -> dict[str, Any]:
        """What the table says of a model; for one added on the management page, what the
        engine says (kept for a minute).
        """
        if mid in self.known:
            return self.known[mid]
        if time.monotonic() - self._added[0] > 60:
            try:
                self.table()
            except GatewayError:
                self._added = (time.monotonic(), self._added[1])
        entry = self._added[1].get(mid)
        if not entry:
            return {}
        return {"size": entry.get("size_bytes"), "context": entry.get("context"), "tools": entry.get("tools"),
                "needs": {"memory_mb": entry.get("memory_mb")}}  # fmt: skip

    # -- models --------------------------------------------------------------------------

    def states(self, fresh: bool = False) -> list[dict[str, Any]]:
        """The router's own list: `id` and `status.value` (loaded, loading, unloaded)."""
        cached = self._state
        if not fresh and cached and time.monotonic() - cached[0] < 5:
            return cached[1]
        found = list(self.request("GET", "/models", timeout=15).get("data", []))
        self._state = (time.monotonic(), found)
        return found

    def answers(self, timeout: float) -> bool:
        """The engine's own health: reachable and not failing. A certificate that does not
        match is not taken for an outage (somebody may stand in between)."""
        try:
            answer = self.open("GET", "/health", timeout=timeout)
            with answer:
                answer.read()
        except GatewayError as exc:
            return exc.code != "engine_down"
        return answer.status < 500

    def ready(self) -> bool:
        try:
            self.states()
            return True
        except GatewayError:
            return False

    def describe(self) -> dict[str, Any]:
        found = super().describe()
        found["url"] = self.at.url
        if not found["ready"]:
            try:
                self.states(fresh=True)
            except GatewayError as exc:
                found["error"] = exc.message
        return found

    def models(self) -> list[Model]:
        found = []
        for entry in self.states():
            mid = str(entry.get("id", ""))
            state = (entry.get("status") or {}).get("value")
            known = self._known(mid)
            size = (known["size"] + known.get("draft", {}).get("size", 0)) if known.get("size") else None
            found.append(Model(f"local:{mid}", self.name, self.cls, context=known.get("context"),
                               tools=bool(known.get("tools")), loaded=state == "loaded", size=size,
                               memory_mb=(known.get("needs") or {}).get("memory_mb")))  # fmt: skip
        return found

    def chat(self, slug: str | None, body: dict[str, Any], deadline: float) -> Relay:
        if not slug:
            raise GatewayError(404, "name a local model: local:ID, as GET /v1/models lists them", "model_not_found")
        with self.lane.turn(deadline, self.label):
            answer = self.open("POST", "/v1/chat/completions", {**body, "model": slug},
                               timeout=max(1.0, deadline - time.monotonic()))  # fmt: skip
            if answer.status >= 500:
                ERRORS.add("engine", f"chat answered {answer.status}")
            return Relay(answer.status, answer.getheader("content-type") or "application/json", answer, self.at.name)

    def switch(self, slug: str, load: bool) -> dict[str, Any]:
        """Load or unload a model of the engine. Loading one the engine has not got is an
        error; with one model at a time, loading it unloads the other.
        """
        known = {str(e.get("id")): (e.get("status") or {}).get("value") for e in self.states(fresh=True)}
        if slug not in known:
            raise GatewayError(404, f"the engine has no model {slug}; it has: {', '.join(known) or '–'}", "model_not_found")
        wanted = ("loaded", "loading") if load else ("unloaded",)
        if known[slug] not in wanted:
            self.request("POST", "/models/load" if load else "/models/unload", {"model": slug}, timeout=60)
        self._state = None
        return {"id": f"local:{slug}", "state": dict((str(e.get("id")), (e.get("status") or {}).get("value"))
                                                     for e in self.states(fresh=True)).get(slug)}  # fmt: skip


class Engines(Source):
    """Every engine of the gateway as the one source `local`."""

    name = "engine"
    label = "Local engine (llama.cpp)"
    cls = "local"

    def __init__(self, settings: Settings) -> None:
        self.members = [Engine(settings, at) for at in settings.engines]

    def member(self, name: str | None) -> Engine:
        """The engine of that name; without a name, the first."""
        if not name:
            return self.members[0]
        for engine in self.members:
            if engine.at.name == name:
                return engine
        raise GatewayError(404, f"no engine {name!r}; there are: {', '.join(e.at.name for e in self.members)}",
                           "unknown_engine")  # fmt: skip

    def _each(self, fresh: bool) -> list[tuple[Engine, dict[str, str | None]]]:
        """Every engine that answers, with the load state of its models. Raises what the
        first one said when none answers."""
        found: list[tuple[Engine, dict[str, str | None]]] = []
        failed: GatewayError | None = None
        for engine in self.members:
            try:
                states = engine.states(fresh)
            except GatewayError as exc:
                failed = failed or exc
                continue
            found.append((engine, {str(e.get("id")): (e.get("status") or {}).get("value") for e in states}))
        if not found and failed:
            raise failed
        return found

    def states(self, fresh: bool = False) -> list[dict[str, Any]]:
        merged: dict[str, str | None] = {}
        for _, models in self._each(fresh):
            for mid, state in models.items():
                if mid not in merged or state == "loaded":
                    merged[mid] = state
        return [{"id": mid, "status": {"value": state}} for mid, state in merged.items()]

    def holders(self, slug: str, fresh: bool = False) -> list[Engine]:
        """The engines that answer and have the model, those with it loaded first."""
        have = [(models[slug] != "loaded", n, engine) for n, (engine, models) in enumerate(self._each(fresh))
                if slug in models]  # fmt: skip
        return [engine for *_, engine in sorted(have, key=lambda x: x[:2])]

    def models(self) -> list[Model]:
        found: dict[str, Model] = {}
        failed: GatewayError | None = None
        for engine in self.members:
            try:
                for model in engine.models():
                    if model.id not in found or model.loaded:
                        found[model.id] = model
            except GatewayError as exc:
                failed = failed or exc
        if not found and failed:
            raise failed
        return list(found.values())

    def chat(self, slug: str | None, body: dict[str, Any], deadline: float) -> Relay:
        if len(self.members) == 1 or not slug:
            return self.members[0].chat(slug, body, deadline)
        # Nobody has the model: the first that answers says so, as one engine would.
        holders = self.holders(slug) or [engine for engine, _ in self._each(False)]
        for engine in holders[:-1]:
            try:
                return engine.chat(slug, body, deadline)
            except GatewayError as exc:
                if exc.code != "engine_down":
                    raise
                engine._state = None
        return holders[-1].chat(slug, body, deadline)

    def switch(self, slug: str, load: bool) -> dict[str, Any]:
        if len(self.members) == 1:
            return self.members[0].switch(slug, load)
        holders = self.holders(slug, fresh=True)
        if not holders:
            raise GatewayError(404, f"no engine has the model {slug}", "model_not_found")
        # Loading it once is enough; unloading means everywhere.
        done = [engine.switch(slug, load) for engine in (holders[:1] if load else holders)]
        return done[0]

    def answers(self, timeout: float) -> bool:
        """Whether any engine is there: the local class is down only when none is."""
        return any(engine.answers(timeout) for engine in self.members)

    def table(self, name: str | None = None) -> dict[str, Any]:
        return self.member(name).table()

    def control(self, method: str, path: str, body: Any = None, name: str | None = None) -> tuple[int, Any]:
        return self.member(name).control(method, path, body)

    def trust_again(self, name: str | None = None) -> dict[str, Any]:
        for engine in [self.member(name)] if name else self.members:
            engine.trust_again()
        return {"trusted": True}

    def ready(self) -> bool:
        return any(engine.ready() for engine in self.members)

    def describe(self) -> dict[str, Any]:
        described = [{**engine.describe(), "name": engine.at.name} for engine in self.members]
        first = next((d for d in described if not d["ready"]), described[0])
        return {**first, "name": self.name, "ready": any(d["ready"] for d in described), "engines": described}
