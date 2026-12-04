"""The local class: the engine of this application (this repository's inference image,
llama.cpp in router mode), reached over the application's internal network.

The engine speaks HTTPS with an authority of its own that the gateway cannot read. The
gateway therefore trusts the engine's certificate on first use and keeps it in its
state (`engine.pem`). A different certificate is refused, except when the kept one is
near its end (the engine renews it 60 days before), and can be trusted again through
the management API after the engine's state was reset.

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
from gateway.settings import Settings
from inference import certs, table


class Engine(Source):
    name = "engine"
    label = "Local engine (llama.cpp)"
    cls = "local"

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        parsed = urllib.parse.urlsplit(settings.engine_url)
        self.host = parsed.hostname or ""
        self.port = parsed.port or 443
        self.pin = settings.state / "engine.pem"
        self.lane = Lane(4, settings.queue + 4)
        self.known = {m["id"]: m for m in table.load().values()} if settings.engine_url else {}
        self.lock = threading.Lock()
        self._state: tuple[float, list[dict[str, Any]]] | None = None
        self._added: tuple[float, dict[str, dict[str, Any]]] = (0.0, {})

    # -- the connection ------------------------------------------------------------------

    def _context(self) -> ssl.SSLContext:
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
            with tempfile.NamedTemporaryFile("w", suffix=".pem") as fh:
                fh.write(pem)
                fh.flush()
                renewed = certs.days_left(self.pin) < certs.RENEW_BEFORE_DAYS and certs.days_left(Path(fh.name)) > 0
            if renewed:
                self.pin.write_text(pem)
                log("gateway: the engine renewed its certificate; the new one is trusted")
                return
        raise GatewayError(502, "the engine shows another certificate than the one the gateway trusts; if its state "
                                "was reset, trust it again: POST /admin/v1/engine/trust", "engine_untrusted")  # fmt: skip

    def trust_again(self) -> dict[str, Any]:
        with self.lock:
            self.pin.unlink(missing_ok=True)
        self.request("GET", "/health", timeout=15)
        return {"trusted": True}

    def connect(self, timeout: float, port: int | None = None) -> http.client.HTTPSConnection:
        connection = http.client.HTTPSConnection(self.host, port or self.port, timeout=timeout, context=self._context())
        try:
            for attempt in range(3):  # a container network's name server sometimes misses one lookup
                try:
                    connection.connect()
                    break
                except socket.gaierror:
                    if attempt == 2:
                        raise
                    time.sleep(0.5)
            assert connection.sock is not None
            shown = connection.sock.getpeercert(binary_form=True)
            if not shown:
                raise GatewayError(502, "the engine showed no certificate", "engine_untrusted")
            self._check(shown)
        except (OSError, ssl.SSLError) as exc:
            connection.close()
            raise GatewayError(502, f"the engine does not answer at {self.s.engine_url}: {exc}", "engine_down") from exc
        except GatewayError:
            connection.close()
            raise
        return connection

    def open(self, method: str, path: str, body: Any = None, timeout: float = 30,
             port: int | None = None) -> http.client.HTTPResponse:  # fmt: skip
        connection = self.connect(timeout, port)
        try:
            connection.request(method, path, body=json.dumps(body).encode() if body is not None else None,
                               headers={"authorization": f"Bearer {self.s.engine_key}",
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
        answer = self.open(method, "/control/v1" + path, body, timeout=30, port=self.s.engine_control)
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

    def ready(self) -> bool:
        if not self.s.engine_url:
            return False
        try:
            self.states()
            return True
        except GatewayError:
            return False

    def describe(self) -> dict[str, Any]:
        found = super().describe()
        found["url"] = self.s.engine_url
        if self.s.engine_url and not found["ready"]:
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
            return Relay(answer.status, answer.getheader("content-type") or "application/json", answer)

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
