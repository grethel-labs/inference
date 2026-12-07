"""Client keys: one key per client of the model API.

The gateway has always had one shared key (`GATEWAY_API_KEY`, the setting `api_key`);
OpsTend's own connection uses it, and it stays. Beside it, every client can have a key of
its own, so that an application is given one without anybody typing it, and the key is
switched off when the application goes, without touching another client:

* **Named.** `[a-z0-9][a-z0-9-]{0,62}`, one key per name. The name is no secret: it is in
  the list and in the log line of every request the key makes.
* **Made here, shown once.** `gwk_` and 256 random bits. Only a salted, slow hash of the
  key is kept (`state/clients.json`, mode 0600, in the volume that is backed up):
  PBKDF2-HMAC-SHA256, `ROUNDS` rounds, the salt derived from `GATEWAY_SECRET_KEY`, which
  is not in that volume. A key is random and long, so there is nothing to search for; and
  the file alone (a backup, a copied volume) cannot even be used to test a guess. A
  request costs one hash, about two milliseconds. The price: a changed
  `GATEWAY_SECRET_KEY` makes every client key stop matching, as it does for the stored
  keys of cloud connections; the start says so and the list shows it.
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

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from gateway.common import CLASSES, GatewayError, log, within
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


CHECK = b"client keys v1"  # what is hashed to tell that the secret changed
ROUNDS = 20_000  # about 2 ms a request: the key is random, so this is for form, not for the margin


def pepper(secret: str) -> bytes:
    """The salt of the hashes: derived from the gateway's secret, never stored beside them."""
    hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"inference-gateway", info=b"client key hashes v1")
    return hkdf.derive(secret.encode())


class Clients:
    """The clients' keys, in `state/clients.json`: name, scope, creation time and the hash."""

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.path = settings.state / "clients.json"
        self.lock = threading.Lock()
        self.pepper = pepper(settings.secret_key)
        self.check = self.digest(CHECK).hex()
        # Replaced as a whole on every change, so that a request reads a consistent list
        # without waiting for one that changes it.
        self.entries: dict[str, dict[str, str]] = {}
        self.stale = False  # the file was made under another GATEWAY_SECRET_KEY: no key in it matches
        self._load()
        self.shared = self.digest(settings.api_key.encode())

    def digest(self, token: bytes) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", token, self.pepper, ROUNDS)

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
            found, check = document["clients"], document["check"]
            if not isinstance(check, str):
                raise TypeError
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
        self.entries = {n: dict(e) for n, e in found.items()}
        if not hmac.compare_digest(check.encode(), self.check.encode()):
            self.stale = True
            log("gateway: the client keys in clients.json were made under another GATEWAY_SECRET_KEY and no "
                "longer match; make them again (the list shows them until then)")

    def _save(self, entries: dict[str, dict[str, str]]) -> None:
        write(self.path, json.dumps({"check": self.check, "clients": entries}, indent=1, sort_keys=True), 0o600)
        self.entries, self.stale = entries, False

    def _current(self) -> dict[str, dict[str, str]]:
        """The keys that can still match: none when the secret changed (they are dropped at the next change)."""
        return {} if self.stale else self.entries

    def identify(self, token: bytes) -> Client | None:
        """The client a presented key belongs to, or None. Compares against everything,
        always, in constant time: no early exit, no comparison of the key itself.
        """
        presented = self.digest(token)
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

    def describe(self) -> dict[str, Any]:
        """For the management API: names, scopes and times, never a key or a hash."""
        found: dict[str, Any] = {"clients": [{"name": n, "scope": e["scope"], "created": e["created"]}
                                             for n, e in sorted(self.entries.items())]}  # fmt: skip
        if self.stale:
            found["error"] = ("these keys were made under another GATEWAY_SECRET_KEY and no longer match: "
                              "make them again")  # fmt: skip
        return found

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
        entry = {"hash": self.digest(key.encode()).hex(), "scope": scope,
                 "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}  # fmt: skip
        with self.lock:
            held = self._current()
            if name in held:
                raise GatewayError(409, f"there is already a client key named {name}; revoke it to make another",
                                   "client_exists")  # fmt: skip
            if len(held) >= MAX:
                raise GatewayError(400, f"there are {MAX} client keys; revoke some first", "too_many_clients")
            self._save({**held, name: entry})
        return {"name": name, "scope": scope, "created": entry["created"], "key": key}

    def revoke(self, name: str) -> dict[str, Any]:
        """Switch a key off. A key that is not there is no error: the result is the same."""
        if not NAME.fullmatch(name):
            raise GatewayError(400, "name: 1 to 63 small letters, digits or '-', not starting with '-'", "invalid_name")
        with self.lock:
            held = self._current()
            if name not in held:
                return {"name": name, "revoked": False}
            self._save({n: e for n, e in held.items() if n != name})
        return {"name": name, "revoked": True}

