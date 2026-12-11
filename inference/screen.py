"""Every model file is checked before the engine may read it.

1. Before the download: only the file's first megabytes, by HTTP range requests. The
   GGUF header and tensor table must parse (gguf.py), the model data must end exactly at
   the pinned size, and the chat templates it carries are looked at. Hugging Face's own
   scan state is recorded when its API has one, and never relied on.
2. The download goes into a quarantine folder that no configuration names, and is
   kept only with its pinned size and SHA-256 (files.fetch).
3. The whole file is checked again there: the same parse, the layout, zeros in every
   padding.
4. Only if it is turned on: ClamAV scans it there (malware.py), for known malware by
   signature. A finding refuses it; a file too large for ClamAV is admitted with the
   record "not scanned by ClamAV: larger than N bytes", never called clean.

Only then is it moved to where the engine finds models.

The engine never uses a template from a file: it gets a reviewed one from templates/
(render.presets). A file whose template looks like an attack is refused all the same,
unless the configuration accepts that template's SHA-256 by name: a publisher who hides
instructions in a template is not one whose weights to trust.

What this does not find: weights trained to misbehave (a backdoor in the numbers
themselves), or a flaw in llama.cpp's own reader; the second is fixed by updating
llama.cpp. docs/model-files.md says more.
"""

from __future__ import annotations

import json
import fcntl
import os
import re
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from inference import files, gguf, malware
from inference.config import PICKLE, File

VERSION = 1  # of these checks: a file checked by an older version is checked again
HUB = os.environ.get("INFERENCE_HUB", "https://huggingface.co").rstrip("/")  # another address only in tests


class Refused(RuntimeError):
    """A model file that may not be used; the message says why."""


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(files._SameScheme)  # proxies from the environment


def remote_prefix(url: str, size: int) -> tuple[Any, list[str]]:
    """`prefix(n)` for gguf.parse over HTTP: only ranges, each asked once. The list
    records every range asked for (the tests check no whole download happened).
    """
    have = bytearray()
    asked: list[str] = []

    def prefix(n: int) -> bytes:
        n = min(n, size)
        if len(have) < n:
            wanted = f"bytes={len(have)}-{n - 1}"
            asked.append(wanted)
            request = urllib.request.Request(url, headers={"user-agent": "inference-service", "range": wanted})
            with _opener().open(request, timeout=60) as answer:
                if answer.status != 206:
                    raise Refused(f"{url} does not answer range requests, so it cannot be checked before downloading")
                block = answer.read(n - len(have) + 1)
            if len(block) != n - len(have):
                raise Refused(f"{url} answered {len(block)} bytes for {wanted}")
            have.extend(block)
        return bytes(have[:n])

    return prefix, asked


def hugging_face(url: str) -> tuple[str, str, str] | None:
    """(repository, revision, file) of a Hugging Face download address, else None."""
    found = re.fullmatch(re.escape(HUB) + r"/([\w.-]+/[\w.-]+)/resolve/([0-9a-f]{40})/(.+)", url)
    return (found.group(1), found.group(2), urllib.parse.unquote(found.group(3))) if found else None


def hub_file(repository: str, revision: str, path: str) -> dict[str, Any]:
    """What Hugging Face says about one file at one commit: size, SHA-256 and its scans."""
    request = urllib.request.Request(
        f"{HUB}/api/models/{repository}/paths-info/{revision}",
        data=json.dumps({"paths": [path], "expand": True}).encode(),
        headers={"content-type": "application/json", "user-agent": "inference-service"},
        method="POST",
    )
    try:
        with _opener().open(request, timeout=30) as answer:
            found = json.loads(answer.read(1_000_000))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Hugging Face does not describe {repository}/{path}: {exc}") from exc
    entry = next((e for e in found if isinstance(e, dict) and e.get("path") == path), None) if isinstance(found, list) else None
    if entry is None or not isinstance(entry.get("lfs"), dict):
        raise RuntimeError(f"{repository}@{revision} has no large file {path}")
    return entry


def hub_commit(repository: str, revision: str) -> str:
    """The commit a branch or tag names now (a commit stays itself)."""
    if re.fullmatch(r"[0-9a-f]{40}", revision):
        return revision
    request = urllib.request.Request(f"{HUB}/api/models/{repository}/revision/{urllib.parse.quote(revision, safe='')}",
                                     headers={"user-agent": "inference-service"})  # fmt: skip
    try:
        with _opener().open(request, timeout=30) as answer:
            found = json.loads(answer.read(5_000_000))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Hugging Face does not know {repository}@{revision}: {exc}") from exc
    sha = str(found.get("sha", "")) if isinstance(found, dict) else ""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError(f"Hugging Face gave no commit for {repository}@{revision}")
    return sha


def hub_scan(entry: dict[str, Any]) -> dict[str, Any]:
    """Hugging Face's scan state of a file, as its API gives it: shown, never relied on."""
    status = entry.get("securityFileStatus")
    if not isinstance(status, dict):
        return {"status": "not given"}
    found: dict[str, Any] = {"status": str(status.get("status", "unknown"))}
    for name, scan in status.items():
        if isinstance(scan, dict) and "status" in scan:
            found[name] = {k: str(scan[k])[:300] for k in ("status", "message") if k in scan}
    return found


def _templates(header: gguf.Header, accept: Iterable[str]) -> tuple[dict[str, Any], list[str]]:
    report = gguf.template_report(header)
    accepted = set(accept)
    problems = [f"the chat template {name!r} ({t['sha256'][:12]}…) shows {', '.join(f['flag'] for f in t['flags'])}"
                for name, t in report.items() if t["flags"] and t["sha256"] not in accepted]  # fmt: skip
    return report, problems


def precheck(file: File, accept: Iterable[str] = ()) -> dict[str, Any]:
    """Before the download: header, layout and templates from the first megabytes."""
    if PICKLE.search(urllib.parse.urlsplit(file.url).path):
        raise Refused(f"{file.url}: only GGUF model files are used; this format can run code when it is loaded")
    prefix, asked = remote_prefix(file.url, file.size)
    try:
        header = gguf.parse(prefix, first=min(file.size, 4 * 2**20))
    except gguf.Bad as exc:
        raise Refused(f"{file.url}: {exc}") from None
    problems = gguf.layout(header, file.size)
    templates, flagged = _templates(header, accept)
    report: dict[str, Any] = {"read_before_download": sum(_span(a) for a in asked), "templates": templates}
    where = hugging_face(file.url)
    if where:
        try:
            report["hugging_face_scan"] = hub_scan(hub_file(*where))
        except RuntimeError as exc:
            report["hugging_face_scan"] = {"status": f"not available: {exc}"}
    if problems or flagged:
        raise Refused(f"{file.url}: {'; '.join(problems + flagged)}")
    return report


def _span(asked: str) -> int:
    a, b = asked.removeprefix("bytes=").split("-")
    return int(b) - int(a) + 1


def check(path: Path, file: File, accept: Iterable[str] = ()) -> dict[str, Any]:
    """The whole file, after the download: size, SHA-256, header, layout, padding, templates."""
    size = path.stat().st_size
    if size != file.size:
        raise Refused(f"{path.name}: {size} bytes, pinned are {file.size}")
    try:
        header, problems = gguf.check_file(path)
    except gguf.Bad as exc:
        raise Refused(f"{file.url}: {exc}") from None
    templates, flagged = _templates(header, accept)
    if problems or flagged:
        raise Refused(f"{file.url}: {'; '.join(problems + flagged)}")
    if files.sha256(path) != file.sha256:
        raise Refused(f"{file.url}: the SHA-256 is not the pinned one")
    return {"tensors": len(header.tensors), "data_end": header.data_end, "templates": templates,
            "architecture": header.metadata.get("general.architecture")}  # fmt: skip


class Screen:
    """The checks for one models folder: its quarantine and its record of results.
    With a `scanner` (inference/malware.py) ClamAV scans every file too, last, while it is
    still in quarantine.
    """

    def __init__(self, models: Path, scanner: malware.Scanner | None = None) -> None:
        self.models = models
        self.quarantine = models / ".quarantine"
        self.record = models / ".screening.json"
        self.scanner = scanner

    def results(self) -> dict[str, Any]:
        try:
            found = json.loads(self.record.read_text())
        except (OSError, ValueError):
            return {}
        return found if isinstance(found, dict) else {}

    def _note(self, sha: str, **result: Any) -> None:
        found = self.results()
        found[sha] = {"version": VERSION, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **result}
        files.write(self.record, json.dumps(found, indent=1, sort_keys=True) + "\n", 0o644)

    @staticmethod
    def _identity(path: Path) -> list[int]:
        found = path.lstat()
        if not stat.S_ISREG(found.st_mode):
            raise Refused(f"{path.name}: expected a regular managed file")
        return [found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns]

    def _checked(self, file: File, target: Path) -> dict[str, Any] | None:
        """Reuse a verification only for the same unchanged regular file."""
        try:
            identity = self._identity(target)
        except FileNotFoundError:
            return None
        entry = self.results().get(file.sha256, {})
        ok = (identity[2] == file.size and entry.get("identity") == identity
              and entry.get("result") == "passed" and entry.get("version") == VERSION)
        return entry if ok else None

    def passed(self, file: File, target: Path) -> bool:
        entry = self._checked(file, target)
        if entry is None:
            return False
        # With the scan on, a file admitted before it was on is scanned once too.
        return self.scanner is None or (entry.get("clamav") or {}).get("result") in ("clean", "not_scanned")

    def _scan(self, held: Path, file: File) -> dict[str, Any]:
        """ClamAV on the file in quarantine. Raises `Refused` for a finding, or when it
        cannot scan a file it should.
        """
        assert self.scanner is not None  # noqa: S101 - only called with one
        try:
            found = self.scanner.scan(held, self.quarantine / ".clamav")
        except malware.Unavailable as exc:
            raise Refused(f"{file.url}: {exc}") from None
        if found["result"] == "found":
            raise _Found(f"{file.url}: ClamAV found {found['signature']}", found)
        return found

    def admit(self, file: File, target: Path, accept: Iterable[str] = ()) -> bool:
        """Make `target` the checked file. Returns whether it was downloaded now. Raises
        `Refused` (and keeps nothing of the file) if a check fails.
        """
        self.models.mkdir(parents=True, exist_ok=True)
        with (self.models / ".screening.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._admit(file, target, list(accept))

    def _admit(self, file: File, target: Path, accept: list[str]) -> bool:
        before = self._checked(file, target)
        if before is not None:
            reported = before.get("after", {}).get("templates", {})
            if any(t["flags"] and t["sha256"] not in accept for t in reported.values()):
                raise Refused(f"{file.url}: a flagged chat template was not accepted for this model")
            if self.scanner is None or (before.get("clamav") or {}).get("result") in ("clean", "not_scanned"):
                return False
            return self._scan_admitted(file, target, before)
        if self.scanner is not None and file.size <= malware.MAX_FILE and (why := self.scanner.problem()):
            reason = f"{file.url}: not downloaded: the ClamAV scan is on, and {why}"
            self._note(file.sha256, result="refused", reason=reason, url=file.url)
            files.say(f"refused: {reason}")
            raise Refused(reason)
        self.quarantine.mkdir(mode=0o700, parents=True, exist_ok=True)
        held = self.quarantine / target.name
        report: dict[str, Any] = {}
        try:
            if target.exists():  # there from before these checks: checked where it is, once
                os.replace(target, held)
                for stale in (target.with_name(target.name + ".verified"),):
                    stale.unlink(missing_ok=True)
                downloaded = False
            else:
                report["before"] = precheck(file, accept)
                try:
                    files.fetch(file, held)
                except RuntimeError as exc:
                    if "does not match" in str(exc):  # not the pinned size or SHA-256: deleted already
                        raise Refused(str(exc)) from None
                    self._note(file.sha256, result="failed", reason=str(exc)[:500], url=file.url, **report)
                    raise  # a broken connection: the part is kept and the next try goes on from it
                downloaded = True
            report["after"] = check(held, file, accept)
            if self.scanner is not None:
                try:
                    report["clamav"] = self._scan(held, file)
                except _Found as found:
                    report["clamav"] = found.result
                    raise
        except Refused as exc:
            for leftover in self.quarantine.glob(target.name + "*"):
                leftover.unlink(missing_ok=True)
            self._note(file.sha256, result="refused", reason=str(exc), url=file.url, **report)
            files.say(f"refused: {exc}")
            raise
        os.replace(held, target)
        held.with_name(held.name + ".verified").unlink(missing_ok=True)
        self._note(file.sha256, result="passed", url=file.url, identity=self._identity(target), **report)
        scanned = f"; {_said(report['clamav'])}" if "clamav" in report else ""
        files.say(f"{target.name}: checked (GGUF layout, padding, templates, SHA-256) and admitted{scanned}")
        return downloaded

    def _scan_admitted(self, file: File, target: Path, before: dict[str, Any]) -> bool:
        """A file the other checks admitted before ClamAV was on: scanned where it is (an
        engine may be reading it). If ClamAV cannot scan now, the file stays as it was and
        is tried at the next start; its record says so.
        """
        kept = {k: v for k, v in before.items() if k not in ("version", "at", "result", "clamav")}
        try:
            found = self._scan(target, file)
        except _Found as exc:
            for path in (target, target.with_name(target.name + ".verified")):
                path.unlink(missing_ok=True)
            self._note(file.sha256, result="refused", reason=str(exc), **{**kept, "clamav": exc.result})
            files.say(f"refused: {exc}")
            raise
        except Refused as exc:
            pending = {"result": "pending", "reason": f"not scanned by ClamAV yet: {str(exc).split(': ', 1)[-1]}"}
            self._note(file.sha256, result="passed", **{**kept, "clamav": pending})
            files.say(f"{target.name}: {pending['reason']}; it stays, as it was admitted before the scan was on")
            return False
        self._note(file.sha256, result="passed", **{**kept, "clamav": found})
        files.say(f"{target.name}: {_said(found)}")
        return False


class _Found(Refused):
    """ClamAV found something; carries its result for the record."""

    def __init__(self, message: str, result: dict[str, Any]) -> None:
        super().__init__(message)
        self.result = result


def _said(found: dict[str, Any]) -> str:
    if found["result"] == "found":
        return f"ClamAV found {found.get('signature')}"
    return "scanned by ClamAV: clean" if found["result"] == "clean" else str(found.get("reason", found["result"]))
