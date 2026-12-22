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
* **Limited if asked.** An expiry time, a budget of tokens and one model or alias, each
  optional. A key with any of them is kept apart in the file (`limited`): a gateway from
  before knows nothing of limits and must not take it for a key without one, so there it
  does not work at all. An expired key is refused, and leaves the list after `KEEP` seconds.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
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
ALIAS = re.compile(r"[a-z0-9][a-z0-9-]{0,62}:[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}")  # a model id as listed
RFC3339 = re.compile(r"\d{4}-\d\d-\d\d[Tt ]\d\d:\d\d:\d\d(\.\d+)?([Zz]|[+-]\d\d:\d\d)")
STAMP = "%Y-%m-%dT%H:%M:%SZ"
LIMITS = ("alias", "expires", "tokens")
MAX_TOKENS = 10**12
KEEP = 7 * 86400  # how long an expired key stays in the list
clock = time.time  # the tests set it


def instant(text: str) -> float:
    """The moment an RFC 3339 time names, in seconds; ValueError if it is none."""
    if not RFC3339.fullmatch(text):
        raise ValueError(text)
    return datetime.fromisoformat(text.upper().replace("Z", "+00:00")).timestamp()


def count(value: Any, least: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= least


def left(entry: dict[str, Any]) -> float:
    """Seconds until the key expires: endless without an expiry, negative afterwards."""
    return instant(entry["expires"]) - clock() if "expires" in entry else float("inf")


def gone(entry: dict[str, Any]) -> bool:
    return left(entry) <= -KEEP


@dataclass(frozen=True)
class Client:
    """Who a key belongs to. `name` is empty for the shared key (OpsTend's own)."""

    name: str
    scope: str  # the farthest class of models the key may use
    alias: str = ""  # the one model or alias it may use; empty: every one of its scope
    expired: bool = False
    tokens: int | None = None  # its budget of tokens
    mark: str = field(default="", repr=False)  # which key of that name: its stored hash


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
        self.entries: dict[str, dict[str, Any]] = {}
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
            limited = document.get("limited", {})
            if not isinstance(check, str):
                raise TypeError
            if not isinstance(found, dict) or not isinstance(limited, dict):
                raise TypeError
            found = {**found, **limited}
            for name, entry in found.items():
                if not NAME.fullmatch(name) or entry["scope"] not in CLASSES or not isinstance(entry["created"], str):
                    raise ValueError
                bytes.fromhex(entry["hash"])  # ValueError when it is not hex
                if len(entry["hash"]) != 64:
                    raise ValueError
                if "alias" in entry and not ALIAS.fullmatch(entry["alias"]):
                    raise ValueError
                if "expires" in entry:
                    instant(entry["expires"])
                if "tokens" in entry and not (count(entry["tokens"], 1) and count(entry.get("tokens_used"), 0)):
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

    def _save(self, entries: dict[str, dict[str, Any]]) -> None:
        limited = {n: e for n, e in entries.items() if any(k in e for k in LIMITS)}
        document = {"check": self.check, "clients": {n: e for n, e in entries.items() if n not in limited}}
        if limited:
            document["limited"] = limited
        write(self.path, json.dumps(document, indent=1, sort_keys=True), 0o600)
        self.entries, self.stale = entries, False

    def _current(self) -> dict[str, dict[str, Any]]:
        """The keys that can still match: none when the secret changed (they are dropped at the next change),
        and none that expired too long ago to be kept.
        """
        return {} if self.stale else {n: e for n, e in self.entries.items() if not gone(e)}

    def identify(self, token: bytes) -> Client | None:
        """The client a presented key belongs to, or None. Compares against everything,
        always, in constant time: no early exit, no comparison of the key itself.
        """
        presented = self.digest(token)
        found: Client | None = None
        for name, entry in self.entries.items():  # a snapshot: replaced, never changed
            if hmac.compare_digest(bytes.fromhex(entry["hash"]), presented) and not gone(entry):
                found = Client(name, self.limit(entry["scope"]), entry.get("alias", ""), left(entry) <= 0,
                               entry.get("tokens"), entry["hash"])  # fmt: skip
        if hmac.compare_digest(self.shared, presented):
            found = Client("", self.s.key_scope)
        return found

    def limit(self, scope: str) -> str:
        """A client's scope, never farther than the gateway's `key_scope` is now."""
        return scope if within(scope, self.s.key_scope) else self.s.key_scope

    def admit(self, who: Client) -> None:
        """Refuse with 429 a key that has used its budget. The request that passes it still ends."""
        if who.tokens is None:
            return
        entry = self.entries.get(who.name)
        if entry is None or entry["hash"] != who.mark or entry["tokens_used"] >= who.tokens:
            raise GatewayError(429, f"this key has used its {who.tokens} tokens", "tokens_exhausted")

    def spent(self, who: Client, tokens: int) -> None:
        """What an answer used, counted against the key's budget and written at once."""
        with self.lock:
            entry = self.entries.get(who.name)
            if tokens > 0 and entry is not None and entry["hash"] == who.mark and not self.stale:
                self._save({**self.entries, who.name: {**entry, "tokens_used": entry["tokens_used"] + tokens}})

    def describe(self) -> dict[str, Any]:
        """For the management API: names, scopes, times and limits, never a key or a hash."""
        with self.lock:
            if not self.stale and any(gone(e) for e in self.entries.values()):
                self._save(self._current())
            entries = self.entries
        found: dict[str, Any] = {"clients": [
            {"name": n, "scope": e["scope"], "created": e["created"], "alias": e.get("alias"),
             "expires": e.get("expires"), "tokens": e.get("tokens"), "tokens_used": e.get("tokens_used"),
             "expired": left(e) <= 0}
            for n, e in sorted(entries.items())]}  # fmt: skip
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
        limits = self._limits(given)
        key = PREFIX + secrets.token_urlsafe(32)
        entry = {"hash": self.digest(key.encode()).hex(), "scope": scope,
                 "created": time.strftime(STAMP, time.gmtime()), **limits}  # fmt: skip
        if "tokens" in limits:
            entry["tokens_used"] = 0
        with self.lock:
            held = self._current()
            if name in held:
                raise GatewayError(409, f"there is already a client key named {name}; revoke it to make another",
                                   "client_exists")  # fmt: skip
            if len(held) >= MAX:
                raise GatewayError(400, f"there are {MAX} client keys; revoke some first", "too_many_clients")
            self._save({**held, name: entry})
        return {"name": name, "scope": scope, "created": entry["created"], **limits, "key": key}

    def _limits(self, given: dict[str, Any]) -> dict[str, Any]:
        """The limits asked for. A field that is there must be good: `null` is not "no limit".
        What was given is never repeated in the refusal.
        """
        found: dict[str, Any] = {}
        if "alias" in given:
            alias = given["alias"]
            if not isinstance(alias, str) or not ALIAS.fullmatch(alias):
                raise GatewayError(400, "alias: a model id or alias as GET /v1/models lists it, like local:low",
                                   "invalid_alias")  # fmt: skip
            found["alias"] = alias
        if "expires" in given:
            try:
                ends = int(instant(given["expires"]))
                if ends <= clock():
                    raise ValueError
                found["expires"] = time.strftime(STAMP, time.gmtime(ends))
            except (TypeError, ValueError, OverflowError, OSError):
                raise GatewayError(400, "expires: a time to come in RFC 3339 form with its zone, like "
                                        "2030-01-31T12:00:00Z", "invalid_expires") from None  # fmt: skip
        if "tokens" in given:
            tokens = given["tokens"]
            if not count(tokens, 1) or tokens > MAX_TOKENS:
                raise GatewayError(400, f"tokens: a whole number from 1 to {MAX_TOKENS}", "invalid_tokens")
            found["tokens"] = tokens
        return found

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

