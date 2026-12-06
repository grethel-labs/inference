"""Client keys: one key per client of the model API.

The gateway has always had one shared key (`GATEWAY_API_KEY`, the setting `api_key`);
OpsTend's own connection uses it, and it stays. Beside it, every client can have a key of
its own, so that an application is given one without anybody typing it, and the key is
switched off when the application goes, without touching another client:

* **Named.** `[a-z0-9][a-z0-9-]{0,62}`, one key per name. The name is no secret: it is in
  the list and in the log line of every request the key makes.
* **Made here, shown once.** `gwk_` and 256 random bits. Only the SHA-256 of the key is
  kept (`state/clients.json`, mode 0600, in the volume that is backed up): a key is
  random and long, so its hash cannot be searched for, and the file opens nothing.
* **Constant time.** A presented key is hashed and the hash is compared with every stored
  hash and with the shared key's, always all of them, always with `hmac.compare_digest`:
  neither the time nor the answer says which key was near, or whether one exists.
* **Switched off at once.** The server holds the list in memory and is the only one
  that changes it (the management API; the commands `gateway client-key-add` and
  `client-key-revoke` call it). A revoked key is refused by the next request, no restart.
* **The model API only.** A client key is read in `Handler._client` and nowhere else; the
  management API takes the admin password alone. A key may be limited to a class of
  models (`scope`), never to a farther one than `GATEWAY_KEY_SCOPE`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any

from gateway.common import CLASSES, GatewayError, within
from gateway.settings import Settings
from inference.config import Invalid
from inference.files import write

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
PREFIX = "gwk_"
MAX = 500  # clients with a key; far more than a fleet has applications


@dataclass(frozen=True)
class Client:
    """Who a key belongs to. `name` is empty for the shared key (OpsTend's own)."""

    name: str
    scope: str  # the farthest class of models the key may use


def _digest(token: bytes) -> bytes:
    return hashlib.sha256(token).digest()


class Clients:
    """The clients' keys, in `state/clients.json`: name, scope, creation time and the hash."""

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.path = settings.state / "clients.json"
        self.lock = threading.Lock()
        # Replaced as a whole on every change, so that a request reads a consistent list
        # without waiting for one that changes it.
        self.entries: dict[str, dict[str, str]] = self._read()
        self.shared = _digest(settings.api_key.encode())

    def _read(self) -> dict[str, dict[str, str]]:
        if not self.path.exists():
            return {}
        try:
            found = json.loads(self.path.read_text(encoding="utf-8"))["clients"]
            if not isinstance(found, dict):
                raise TypeError
            for name, entry in found.items():
                if not NAME.fullmatch(name) or entry["scope"] not in CLASSES or not isinstance(entry["created"], str):
                    raise ValueError
                bytes.fromhex(entry["hash"])  # ValueError when it is not hex
                if len(entry["hash"]) != 64:
                    raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            # Not taken for "no keys": the next change would overwrite what is left of the file.
            raise Invalid(f"{self.path}: the file of client keys cannot be read; restore it from the backup "
                          "or delete it (every client key is then gone)") from None
        return {n: dict(e) for n, e in found.items()}

    def _save(self, entries: dict[str, dict[str, str]]) -> None:
        write(self.path, json.dumps({"clients": entries}, indent=1, sort_keys=True), 0o600)
        self.entries = entries

    def identify(self, token: bytes) -> Client | None:
        """The client a presented key belongs to, or None. Compares against everything,
        always, in constant time: no early exit, no comparison of the key itself.
        """
        presented = _digest(token)
        found: Client | None = None
        for name, entry in self.entries.items():  # a snapshot: replaced, never changed
            if hmac.compare_digest(bytes.fromhex(entry["hash"]), presented):
                found = Client(name, self.limit(entry["scope"]))
        if hmac.compare_digest(self.shared, presented):
            found = Client("", self.s.key_scope)
        return found

    def limit(self, scope: str) -> str:
        """A client's scope, never farther than the gateway's `key_scope` is now."""
        return scope if within(scope, self.s.key_scope) else self.s.key_scope

    def describe(self) -> list[dict[str, str]]:
        """For the management API: names, scopes and times, never a key or a hash."""
        return [{"name": n, "scope": e["scope"], "created": e["created"]} for n, e in sorted(self.entries.items())]

    def add(self, given: dict[str, Any]) -> dict[str, Any]:
        name = given.get("name")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise GatewayError(400, "name: 1 to 63 small letters, digits or '-', not starting with '-'", "invalid_name")
        scope = given.get("scope", self.s.key_scope)
        if scope not in CLASSES:
            raise GatewayError(400, f"scope: one of {', '.join(CLASSES)}", "invalid_scope")
        if not within(scope, self.s.key_scope):
            raise GatewayError(400, f"scope: a client key goes no farther than GATEWAY_KEY_SCOPE ({self.s.key_scope})",
                               "invalid_scope")  # fmt: skip
        key = PREFIX + secrets.token_urlsafe(32)
        entry = {"hash": _digest(key.encode()).hex(), "scope": scope,
                 "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}  # fmt: skip
        with self.lock:
            if name in self.entries:
                raise GatewayError(409, f"there is already a client key named {name}; revoke it to make another",
                                   "client_exists")  # fmt: skip
            if len(self.entries) >= MAX:
                raise GatewayError(400, f"there are {MAX} client keys; revoke some first", "too_many_clients")
            self._save({**self.entries, name: entry})
        return {"name": name, "scope": scope, "created": entry["created"], "key": key}

    def revoke(self, name: str) -> dict[str, Any]:
        """Switch a key off. A key that is not there is no error: the result is the same."""
        if not NAME.fullmatch(name):
            raise GatewayError(400, "name: 1 to 63 small letters, digits or '-', not starting with '-'", "invalid_name")
        with self.lock:
            if name not in self.entries:
                return {"name": name, "revoked": False}
            self._save({n: e for n, e in self.entries.items() if n != name})
        return {"name": name, "revoked": True}

