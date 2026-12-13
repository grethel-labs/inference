"""Model registry metadata, separate from the installed model table."""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from inference import malware, screen
from inference.config import File, Invalid

POLL_SECONDS = 900
RETRY_SECONDS = 120
FORCE_SECONDS = 30  # an explicit refresh does not read one source more often
METADATA_MAX = 4 * 2**20
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
ARTIFACT = re.compile(r"[\w./+-]{1,255}\.(?:gguf|gguf_file)", re.IGNORECASE)
SHA256 = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class Source:
    repository: str
    reference: str
    registry: str = "huggingface"


def sources(entries: list[str]) -> tuple[Source, ...]:
    found = []
    for entry in entries:
        repository, _, reference = entry.partition("@")
        reference = reference or "main"
        if not REPOSITORY.fullmatch(repository) or ".." in repository or not REVISION.fullmatch(reference):
            raise Invalid("INFERENCE_HUB_CATALOG: use OWNER/REPOSITORY or OWNER/REPOSITORY@REVISION")
        found.append(Source(repository, reference))
    if len(found) > 10 or len(set(found)) != len(found):
        raise Invalid("INFERENCE_HUB_CATALOG: up to ten distinct repository references")
    return tuple(found)


def huggingface(source: Source) -> dict[str, Any]:
    """Get repository metadata, including Git LFS pins, through the registry API."""
    repository, reference = source.repository, urllib.parse.quote(source.reference, safe="")
    request = urllib.request.Request(f"{screen.HUB}/api/models/{repository}/revision/{reference}?blobs=true",
                                     headers={"user-agent": "inference-service"})  # fmt: skip
    try:
        with screen._opener().open(request, timeout=20) as answer:
            raw = answer.read(METADATA_MAX + 1)
        if len(raw) > METADATA_MAX:
            raise ValueError("metadata exceeds 4 MiB")
        document = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Hugging Face metadata unavailable for {repository}") from exc
    identity = document.get("id") if isinstance(document, dict) else None
    if not isinstance(identity, str) or identity.casefold() != repository.casefold():
        raise RuntimeError("Hugging Face did not confirm the approved repository")
    revision = document.get("sha")
    if not isinstance(revision, str) or not COMMIT.fullmatch(revision):
        raise RuntimeError("Hugging Face returned no immutable revision")
    if not isinstance(siblings := document.get("siblings"), list):
        raise RuntimeError("Hugging Face returned no file inventory")

    artifacts: list[dict[str, Any]] = []
    for sibling in siblings:
        path = sibling.get("rfilename") if isinstance(sibling, dict) else None
        if not isinstance(path, str) or not ARTIFACT.fullmatch(path) or path.startswith("/") or ".." in path.split("/"):
            continue
        lfs = sibling.get("lfs")
        size = lfs.get("size") if isinstance(lfs, dict) else None
        digest = lfs.get("sha256") if isinstance(lfs, dict) else None
        valid = type(size) is int and size > 0 and isinstance(digest, str) and SHA256.fullmatch(digest)
        artifacts.append({"file": path, "size_bytes": size if valid else None, "sha256": digest if valid else None,
                          "pin_state": "pinned" if valid else "missing"})  # fmt: skip

    card = document.get("cardData")
    gguf = document.get("gguf")
    license_name = card.get("license") if isinstance(card, dict) else None
    architecture = gguf.get("architecture") if isinstance(gguf, dict) else None
    context = gguf.get("context_length") if isinstance(gguf, dict) else None
    return {"revision": revision, "publisher": repository.split("/", 1)[0], "artifacts": artifacts,
            "license": license_name if isinstance(license_name, str) else None,
            "requirements": {"architecture": architecture if isinstance(architecture, str) else None,
                             "context_tokens": context if type(context) is int and context > 0 else None,
                             "cpu": None, "gpu": None, "memory_mb": None, "runtime": None}}  # fmt: skip


PROVIDERS = {"huggingface": huggingface}


class Catalog:
    def __init__(self, approved: tuple[Source, ...], scanner: malware.Scanner | None) -> None:
        self.approved = approved
        self.scanner = scanner
        self._data: dict[Source, dict[str, Any]] = {}
        self._due: dict[Source, float] = {}
        self._last: dict[Source, float] = {}
        self._lock = threading.Lock()
        self._stopping = threading.Event()

    def refresh(self, *, force: bool = False) -> None:
        """Read every approved source that is due. `force` (an explicit request) ignores the
        schedule, but a source is not read again within `FORCE_SECONDS`."""
        for source in self.approved:
            now = time.monotonic()
            if self._stopping.is_set():
                continue
            if now < self._due.get(source, 0) and not (force and now - self._last.get(source, -1e9) >= FORCE_SECONDS):
                continue
            self._last[source] = now
            try:
                entry = PROVIDERS[source.registry](source)
            except RuntimeError as exc:
                with self._lock:
                    old = self._data.get(source)
                    self._data[source] = {**(old or {}), "state": "stale" if old and old.get("checked_at")
                                          else "unavailable", "error": str(exc)}  # fmt: skip
                self._due[source] = time.monotonic() + RETRY_SECONDS
            else:
                with self._lock:
                    self._data[source] = {**entry, "state": "fresh",
                                          "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}  # fmt: skip
                self._due[source] = time.monotonic() + POLL_SECONDS

    def start(self) -> None:
        if not self.approved:
            return

        def poll() -> None:
            while not self._stopping.is_set():
                self.refresh()
                self._stopping.wait(30)

        threading.Thread(target=poll, daemon=True, name="local-model-discovery").start()

    def stop(self) -> None:
        self._stopping.set()

    def listed(self, verification: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """The candidates. `verification` is the engine's last admission check: the candidate
        of that repository and revision shows its outcome. `installable` stays false: whether
        the runtime can use the set needs a reviewed manifest. A verified set may be added
        through the Hub form, which pins, quarantines and checks it again."""
        with self._lock:
            snapshots = [(source, self._data.get(source, {"state": "pending"})) for source in self.approved]
        found = []
        for source, snapshot in snapshots:
            admission, reason = self._admission(source, snapshot, verification or {})
            found.append({"registry": source.registry, "repository": source.repository,
                          "reference": source.reference, **snapshot, "installable": False,
                          "admission": admission, "admission_reason": reason,
                          "artifacts": [self._artifact(f) for f in snapshot.get("artifacts", [])]})  # fmt: skip
        return found

    @staticmethod
    def _admission(source: Source, snapshot: dict[str, Any], verification: dict[str, Any]) -> tuple[str, str]:
        revision = snapshot.get("revision")
        if not revision or verification.get("revision") != revision or verification.get("repository") != source.repository:
            return "pending", "Complete artifact set and engine compatibility await verification."
        files = ", ".join(verification.get("files") or [])
        if verification.get("state") == "checking":
            return "checking", f"The engine is verifying {files} in quarantine."
        if verification.get("artifacts_verified") is True:
            return "verified", (f"Verified in quarantine: {files}. Adding the model checks the pins again; "
                                "the runtime can still refuse a set it cannot load.")
        return "blocked", "The last verification found problems or could not finish; see discovery_verification."

    def manifest(self, repository: str, revision: str, names: list[str]) -> list[File]:
        """Resolve only files named in a current, approved and pinned inventory."""
        with self._lock:
            matches = [snapshot for source, snapshot in self._data.items() if source.repository == repository
                       and snapshot["state"] == "fresh" and snapshot.get("revision") == revision]
        if not matches:
            raise Invalid("choose an immutable revision of an approved, fresh repository listing")
        pins = {f["file"]: f for f in matches[0]["artifacts"] if f["pin_state"] == "pinned"}
        if not names or len(set(names)) != len(names) or any(name not in pins for name in names):
            raise Invalid("choose distinct GGUF-family artifacts with size and SHA-256 pins")
        return [File(f"{screen.HUB}/{repository}/resolve/{revision}/{urllib.parse.quote(name, safe='/')}",
                     pins[name]["sha256"], pins[name]["size_bytes"]) for name in names]

    def _artifact(self, artifact: dict[str, Any]) -> dict[str, Any]:
        size = artifact["size_bytes"]
        result = "pending"
        if size is not None and size > malware.MAX_FILE:
            result = "incomplete_coverage"
        elif not self.scanner:
            result = "scanner_disabled"
        return {**artifact, "malware_scan": {"state": result, "scanner": "ClamAV" if self.scanner else None}}
