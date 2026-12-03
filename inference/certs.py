"""TLS: a small certificate authority of this installation and the server certificate
it signs. Clients trust the authority (`connect` gives it out), so the server
certificate can be renewed without touching them.

The authority's key stays next to the API keys and is read only when a certificate is
made. `openssl` does the work; nothing here implements cryptography.
"""

from __future__ import annotations

import ipaddress
import os
import ssl
import tempfile
import time
from pathlib import Path
from typing import Any

from inference.files import run

CA_DAYS = 3650
SERVER_DAYS = 825
RENEW_BEFORE_DAYS = 60  # a server certificate with less left is renewed
CA_WARN_DAYS = 365  # the authority cannot be renewed without the clients: warn early
DAY = 86400


class Store:
    """Where the files are. `ca` and `ca_key` are absent in installations that still run
    the self-signed certificate of earlier versions, and when a certificate is provided.
    """

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.ca = folder / "ca.crt"
        self.ca_key = folder / "ca.key"
        self.cert = folder / "tls.crt"
        self.key = folder / "tls.key"
        self.names = folder / "tls.names"

    def trust(self) -> Path:
        """What a client must trust: the authority, or the old self-signed certificate."""
        return self.ca if self.ca.exists() else self.cert


def san(names: list[str]) -> str:
    entries = []
    for name in names:
        try:
            entries.append(f"IP:{ipaddress.ip_address(name)}")
        except ValueError:
            entries.append(f"DNS:{name}")
    return ",".join(dict.fromkeys(entries))


def expires(cert: Path) -> float:
    """Seconds since the epoch at which the certificate ends."""
    shown = run("openssl", "x509", "-in", str(cert), "-noout", "-enddate").stdout.strip()
    return float(ssl.cert_time_to_seconds(shown.split("=", 1)[1]))


def days_left(cert: Path, now: float | None = None) -> int:
    return int((expires(cert) - (time.time() if now is None else now)) // DAY)


def signed_by(cert: Path, ca: Path) -> bool:
    return run("openssl", "verify", "-CAfile", str(ca), str(cert), check=False).returncode == 0


def _private(path: Path) -> None:
    path.chmod(0o600)


def make_ca(store: Store, days: int = CA_DAYS) -> None:
    store.folder.mkdir(parents=True, exist_ok=True)
    old = os.umask(0o077)
    try:
        run(
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-nodes", "-days", str(days), "-subj", f"/CN=inference authority {os.urandom(4).hex()}",
            "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            "-keyout", str(store.ca_key), "-out", str(store.ca),
        )  # fmt: skip
    finally:
        os.umask(old)
    _private(store.ca_key)
    store.ca.chmod(0o644)


def issue(store: Store, wanted: str, days: int = SERVER_DAYS) -> None:
    """A new key and a certificate for `wanted` (a subjectAltName value), signed by the
    authority. The old pair stays in place until the new one is complete.
    """
    old = os.umask(0o077)
    try:
        with tempfile.TemporaryDirectory(dir=store.folder) as tmp:
            work = Path(tmp)
            (work / "ext").write_text(
                f"subjectAltName={wanted}\n"
                "basicConstraints=critical,CA:FALSE\n"
                "keyUsage=critical,digitalSignature\n"
                "extendedKeyUsage=serverAuth\n"
                "subjectKeyIdentifier=hash\n"
                "authorityKeyIdentifier=keyid\n"
            )
            run(
                "openssl", "req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                "-nodes", "-subj", "/CN=inference", "-keyout", str(work / "key"), "-out", str(work / "csr"),
            )  # fmt: skip
            run(
                "openssl", "x509", "-req", "-in", str(work / "csr"), "-CA", str(store.ca),
                "-CAkey", str(store.ca_key), "-set_serial", f"0x{os.urandom(16).hex()}",
                "-days", str(days), "-extfile", str(work / "ext"), "-out", str(work / "crt"),
            )  # fmt: skip
            _private(work / "key")
            (work / "crt").chmod(0o644)
            (work / "key").replace(store.key)
            (work / "crt").replace(store.cert)
    finally:
        os.umask(old)
    store.names.write_text(wanted)
    store.names.chmod(0o644)


def ensure(
    store: Store,
    names: list[str],
    *,
    renew: bool = False,
    days: int = SERVER_DAYS,
    now: float | None = None,
) -> list[str]:
    """Make what is missing and renew what is due. Returns what changed:
    `authority` (clients need the new one from `connect`) and/or `certificate`.

    A self-signed certificate from an earlier version is kept while it is valid for the
    names and not close to its end, because its clients trust exactly that certificate.
    When it is replaced, clients need the authority once.
    """
    wanted = san(names)
    changed: list[str] = []
    have = store.cert.exists() and store.key.exists()
    same_names = store.names.exists() and store.names.read_text() == wanted
    due = have and days_left(store.cert, now) < RENEW_BEFORE_DAYS
    if not store.ca.exists() and have and same_names and not due and not renew:
        return changed  # the earlier self-signed certificate, still good
    if not (store.ca.exists() and store.ca_key.exists()):
        make_ca(store)
        changed.append("authority")
        have = False
    if not have or not same_names or due or renew or not signed_by(store.cert, store.ca):
        issue(store, wanted, days)
        changed.append("certificate")
    return changed


def new_authority(store: Store, names: list[str]) -> list[str]:
    """Replace the authority, e.g. before it ends. Every client needs the new one."""
    store.ca.unlink(missing_ok=True)
    store.ca_key.unlink(missing_ok=True)
    return ensure(store, names, renew=True)


def describe(store: Store, now: float | None = None) -> dict[str, Any]:
    """For `status` and `certificate`: what is in use and how long it lasts."""
    if not store.cert.exists():
        return {"kind": "none"}
    found: dict[str, Any] = {
        "kind": "authority" if store.ca.exists() else "self-signed",
        "names": store.names.read_text() if store.names.exists() else "",
        "certificate_days_left": days_left(store.cert, now),
    }
    if store.ca.exists():
        found["authority_days_left"] = days_left(store.ca, now)
        if found["authority_days_left"] < CA_WARN_DAYS:
            found["warning"] = "the authority ends within a year: certificate --new-authority, then give clients the new one"
    else:
        found["note"] = "clients trust this one certificate; when it is renewed they need the authority once"
    return found
