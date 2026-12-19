"""Person keys: the keys of people for the public port of the gateway.

A person key belongs to one person (the user name in the Directory) and is made and
revoked by OpsTend through the management API (`/admin/v1/person-keys`); the gateway does
not know the Directory. It follows gateway/clients.py, and differs where the use does:

* **One kind of key on one port.** `gwp_` and 256 random bits. A person key opens the
  public port (`GATEWAY_PUBLIC_PORT`) and nothing else; the shared key and the keys of
  applications do not open that port, a person key does not open the internal one.
* **Slow hash, constant time.** As for client keys: PBKDF2-HMAC-SHA256 salted from
  `GATEWAY_SECRET_KEY`, only the hash is kept (`state/persons.json`, mode 0600), a presented
  key is hashed and compared with every stored hash, always all of them, with
  `hmac.compare_digest`. Whether a key never existed, was revoked or is only close is not
  to be told from the answer.
* **Switched off at once.** The list is held in memory and replaced as a whole on every
  change; the server that answers the public port is the one that changes it.
* **Limited.** Per key: requests per minute (`GATEWAY_PERSON_RATE`) and tokens per day
  (`GATEWAY_PERSON_TOKENS_DAY`, UTC day). Past either the answer is 429 with `Retry-After`.
* **Counted.** Last use, requests today and tokens today are kept per key (never what was
  asked) and written to the file at most every `FLUSH` seconds and when the gateway stops.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from gateway.clients import CHECK, ROUNDS, pepper
from gateway.common import GatewayError, log
from gateway.settings import Settings
from inference.config import Invalid
from inference.files import write

PERSON = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,62}")
ID = re.compile(r"pk_[0-9a-f]{16}")
PREFIX = "gwp_"
MAX = 5000  # keys in all
MAX_PERSON = 20  # keys of one person
FLUSH = 30  # seconds between writes of the counters
RULES = "1 to 64 letters, digits, '.', '_', '@' or '-', not starting with a symbol"
STAMP = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class Person:
    """Whose key it was: what the audit line and the limits go by."""

    id: str
    person: str
    name: str


def now() -> str:
    return time.strftime(STAMP, time.gmtime())


def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


class Persons:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.path = settings.state / "persons.json"
        self.lock = threading.Lock()
        self.pepper = pepper(settings.secret_key)
        self.check = hashlib.pbkdf2_hmac("sha256", CHECK + b" persons", self.pepper, ROUNDS).hex()
        self.entries: dict[str, dict[str, Any]] = {}  # replaced as a whole, never changed in place
        self.used: dict[str, dict[str, Any]] = {}  # id: last_used, day, requests, tokens
        self.recent: dict[str, deque[float]] = {}  # id: the times of the requests of the last minute
        self.stale = False
        self.flushed = 0.0
        self.dirty = False
        self._load()

    def digest(self, token: bytes) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", token, self.pepper, ROUNDS)

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
            found, check, used = document["keys"], document["check"], document.get("usage", {})
            if not isinstance(check, str) or not isinstance(found, dict) or not isinstance(used, dict):
                raise TypeError
            for ident, entry in found.items():
                if (not ID.fullmatch(ident) or not PERSON.fullmatch(entry["person"]) or not LABEL.fullmatch(entry["name"])
                        or not isinstance(entry["created"], str)):  # fmt: skip
                    raise ValueError
                bytes.fromhex(entry["hash"])
                if len(entry["hash"]) != 64:
                    raise ValueError
            for ident, count in used.items():
                if not isinstance(count["last_used"], str) or not isinstance(count["day"], str) \
                        or not isinstance(count["requests"], int) or not isinstance(count["tokens"], int):  # fmt: skip
                    raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            raise Invalid(f"{self.path}: the file of person keys cannot be read; restore it from the backup "
                          "or delete it (every person key is then gone)") from None
        self.entries = {i: dict(e) for i, e in found.items()}
        self.used = {i: dict(u) for i, u in used.items() if i in found}
        if not hmac.compare_digest(check.encode(), self.check.encode()):
            self.stale = True
            log("gateway: the person keys in persons.json were made under another GATEWAY_SECRET_KEY and no "
                "longer match; make them again (the list shows them until then)")

    def _save(self, entries: dict[str, dict[str, Any]]) -> None:
        """Called with the lock held."""
        used = {i: u for i, u in self.used.items() if i in entries}
        write(self.path, json.dumps({"check": self.check, "keys": entries, "usage": used}, indent=1, sort_keys=True), 0o600)
        self.entries, self.used, self.stale = entries, used, False
        self.flushed, self.dirty = time.monotonic(), False

    def flush(self) -> None:
        with self.lock:
            if self.dirty:
                self._save(self.entries)

    def identify(self, token: bytes) -> Person | None:
        """The person a presented key belongs to, or None; compares against everything, always."""
        presented = self.digest(token)
        found: Person | None = None
        for ident, entry in self.entries.items():  # a snapshot: replaced, never changed
            if hmac.compare_digest(bytes.fromhex(entry["hash"]), presented):
                found = Person(ident, entry["person"], entry["name"])
        return found

    # -- the limits ------------------------------------------------------------------

    def _count(self, ident: str) -> dict[str, Any]:
        """The counters of a key, for today. The lock is held."""
        found = self.used.get(ident)
        if found is None:
            found = self.used[ident] = {"last_used": "", "day": today(), "requests": 0, "tokens": 0}
        if found["day"] != today():
            found.update(day=today(), requests=0, tokens=0)
        return found

    def admit(self, who: Person) -> None:
        """Count a request, or refuse it with 429 when the key has used its minute or its day."""
        moment = time.monotonic()
        with self.lock:
            if who.id not in self.entries:  # revoked while the request was on its way
                raise GatewayError(401, "a valid API key is required (Authorization: Bearer KEY)", "invalid_api_key",
                                   "authentication_error")  # fmt: skip
            count = self._count(who.id)
            if count["tokens"] >= self.s.person_tokens_day:
                late = GatewayError(429, f"this key has used its {self.s.person_tokens_day} tokens of the day; "
                                         "it can be used again after midnight UTC", "tokens_exhausted")  # fmt: skip
                gone = time.gmtime()
                late.retry_after = 86400 - (gone.tm_hour * 3600 + gone.tm_min * 60 + gone.tm_sec)
                raise late
            window = self.recent.setdefault(who.id, deque())
            while window and moment - window[0] >= 60:
                window.popleft()
            if len(window) >= self.s.person_rate:
                busy = GatewayError(429, f"this key may make {self.s.person_rate} requests a minute; try again shortly",
                                    "rate_limited")  # fmt: skip
                busy.retry_after = max(1, int(60 - (moment - window[0])) + 1)
                raise busy
            window.append(moment)
            count["requests"] += 1
            count["last_used"] = now()
            self._touched()

    def spent(self, who: Person, tokens: int) -> None:
        """What an answer used, counted against the day."""
        if tokens <= 0:
            return
        with self.lock:
            if who.id in self.entries:
                self._count(who.id)["tokens"] += tokens
                self._touched()

    def _touched(self) -> None:
        self.dirty = True
        if time.monotonic() - self.flushed > FLUSH:
            self._save(self.entries)

    # -- the management API ----------------------------------------------------------

    def describe(self, person: str | None = None) -> dict[str, Any]:
        """Names, owners and use, never a key or a hash."""
        with self.lock:
            listed = []
            for ident, entry in sorted(self.entries.items(), key=lambda kv: (kv[1]["person"], kv[1]["created"], kv[0])):
                if person is not None and entry["person"] != person:
                    continue
                count = self._count(ident)
                listed.append({"id": ident, "person": entry["person"], "name": entry["name"], "created": entry["created"],
                               "last_used": count["last_used"] or None, "requests_today": count["requests"],
                               "tokens_today": count["tokens"]})  # fmt: skip
        found: dict[str, Any] = {"keys": listed}
        if self.stale:
            found["error"] = ("these keys were made under another GATEWAY_SECRET_KEY and no longer match: "
                              "make them again")  # fmt: skip
        return found

    def add(self, given: dict[str, Any]) -> dict[str, Any]:
        person, name = given.get("person"), given.get("name")
        if not isinstance(person, str) or not PERSON.fullmatch(person):
            raise GatewayError(400, f"person: {RULES}", "invalid_person")
        if not isinstance(name, str) or not LABEL.fullmatch(name):
            raise GatewayError(400, "name: 1 to 63 letters, digits, spaces, '.', '_' or '-', starting with a letter or digit",
                               "invalid_name")  # fmt: skip
        key = PREFIX + secrets.token_urlsafe(32)
        ident = "pk_" + secrets.token_hex(8)
        entry = {"hash": self.digest(key.encode()).hex(), "person": person, "name": name, "created": now()}
        with self.lock:
            held = {} if self.stale else self.entries
            mine = [e for e in held.values() if e["person"] == person]
            if any(e["name"] == name for e in mine):
                raise GatewayError(409, f"{person} has a key named {name}; revoke it to make another", "key_exists")
            if len(mine) >= MAX_PERSON:
                raise GatewayError(400, f"{person} has {MAX_PERSON} keys; revoke some first", "too_many_keys")
            if len(held) >= MAX:
                raise GatewayError(400, f"there are {MAX} person keys; revoke some first", "too_many_keys")
            self._save({**held, ident: entry})
        return {"id": ident, "person": person, "name": name, "key": key, "created": entry["created"]}

    def revoke(self, ident: str) -> bool:
        """Switch a key off. A key that is not there is no error: the result is the same."""
        with self.lock:
            if ident not in self.entries:
                return False
            self._save({i: e for i, e in self.entries.items() if i != ident})
            self.recent.pop(ident, None)
        return True

    def revoke_person(self, person: str) -> int:
        if not PERSON.fullmatch(person):
            raise GatewayError(400, f"person: {RULES}", "invalid_person")
        with self.lock:
            gone = [i for i, e in self.entries.items() if e["person"] == person]
            if gone:
                self._save({i: e for i, e in self.entries.items() if e["person"] != person})
                for ident in gone:
                    self.recent.pop(ident, None)
        return len(gone)
