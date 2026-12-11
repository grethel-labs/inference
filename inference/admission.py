"""Quarantine verification of pinned artifacts with approved whole-file rules."""

from __future__ import annotations

import fcntl
import hashlib
import importlib
import importlib.metadata
import json
import os
import re
import stat
import subprocess
import sys
import sysconfig
import tempfile
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from inference import files, screen
from inference.config import SHA256, File
from inference.malware import Unavailable

ENGINE = "YARA-X"
VERSION = "1.25.0"
RECORD_VERSION = 1
RULE_MAX = 16 * 2**20
SCAN_SECONDS = 1800

# Incident disposition for the exact artifacts and rules reviewed in OpsTend #252.
REVIEW = "https://github.com/grethel-labs/opstend/issues/252#issuecomment-7635790199"
REVIEWED_RULES = "9ad9e038336ca5170d56eff1afc217fb7bd0d9a78954983161a20a9add41e3cf"
DUSTPAN = "VOLEXITY_Apt_Malware_Win_Dustpan_Apihashes"
SNAKE = "SIGNATURE_BASE_APT_MAL_RU_WIN_Snake_Malware_May23_1"
REVIEWED_FINDINGS = {
    "df7f699db92f4950ec820c89925eb40d912ea6a4c3f0388610b37ffe8a9421e6": frozenset({DUSTPAN, SNAKE}),
    "da740466adc6ca45106b7bb1612a6f47be3c0079364be382c299aa001287ba2b": frozenset({DUSTPAN}),
}


@dataclass(frozen=True)
class Rules:
    source: Path
    version: str
    published: date
    sha: str
    max_age: int

    @classmethod
    def load(cls, manifest: Path) -> Rules:
        try:
            with manifest.open("rb") as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise ValueError("the rule manifest exceeds 4 KiB")
            found = json.loads(raw)
            release, sha = found["version"], found["sha256"]
            published = date.fromisoformat(found["published"])
            max_age = found.get("max_age_days", 45)
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", release) or not SHA256.fullmatch(sha):
                raise ValueError("invalid version or SHA-256")
            if type(max_age) is not int or not 1 <= max_age <= 90:
                raise ValueError("invalid rules age")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise Unavailable("the YARA-X rules manifest is missing or invalid") from exc
        return cls(manifest.with_name("rules.yar"), release, published, sha, max_age)

    def fresh(self, now: date) -> bool:
        return 0 <= (now - self.published).days <= self.max_age

    def compile(self, yara: Any) -> Any:
        with self.source.open("rb") as rules:
            raw = rules.read(RULE_MAX + 1)
        if not raw or len(raw) > RULE_MAX or hashlib.sha256(raw).hexdigest() != self.sha:
            raise Unavailable("the rule file does not match the approved SHA-256")
        compiler = yara.Compiler(includes_enabled=False)
        compiler.add_source(raw.decode())
        prepared = compiler.build()
        if not next(iter(prepared), None):
            raise Unavailable("the approved ruleset is empty")
        return prepared


class Scanner:
    def __init__(self, rules: Rules) -> None:
        self.rules = rules

    def policy(self) -> dict[str, Any]:
        return {"scanner": ENGINE, "scanner_version": VERSION, "rules_version": self.rules.version,
                "rules_sha256": self.rules.sha, "rules_published_at": self.rules.published.isoformat(),
                "policy_version": RECORD_VERSION}

    def reusable(self, evidence: dict[str, Any], file: File) -> bool:
        now = datetime.now(UTC)
        try:
            when = datetime.fromisoformat(evidence["scanned_at"])
            valid = self.rules.published <= when.date() and when <= now
        except (KeyError, TypeError, ValueError):
            return False
        return (valid and self.rules.fresh(now.date())
                and all(evidence.get(k) == v for k, v in self.policy().items())
                and evidence.get("state") == "no_findings" and evidence.get("covered_bytes") == file.size
                and evidence.get("artifact_sha256") == file.sha256)

    def scan(self, target: Path, file: File) -> dict[str, Any]:
        task = {"source": str(self.rules.source), "version": self.rules.version,
                "published": self.rules.published.isoformat(), "sha": self.rules.sha,
                "max_age": self.rules.max_age, "target": str(target.absolute()), "url": file.url,
                "expected_sha": file.sha256, "size": file.size}
        failed = {**self.policy(), "artifact_sha256": file.sha256, "covered_bytes": 0}
        try:
            done = subprocess.run(  # noqa: S603 - fixed invocation, data travels over stdin
                [sys.executable, "-m", "inference.admission"], input=json.dumps(task), capture_output=True, text=True,
                timeout=SCAN_SECONDS + 300, cwd=Path(__file__).resolve().parents[1], env={"LC_ALL": "C"},
            )
            if done.returncode:
                raise Unavailable("the scan worker failed")
            decoded = json.loads(done.stdout)
            if not isinstance(decoded, dict) or "state" not in decoded:
                raise Unavailable("the scan worker returned invalid evidence")
        except subprocess.TimeoutExpired:
            return {**failed, "state": "incomplete_coverage", "reason": "the scan worker timed out"}
        except (OSError, ValueError, Unavailable):
            return {**failed, "state": "scanner_error", "reason": "the scan worker failed"}
        return decoded

    def _scan(self, target: Path, file: File) -> dict[str, Any]:
        now = datetime.now(UTC)
        evidence = {**self.policy(), "artifact_sha256": file.sha256, "scanned_at": now.isoformat(), "covered_bytes": 0}
        if not self.rules.fresh(now.date()):
            return {**evidence, "state": "scanner_error", "reason": "the approved rules are expired or future-dated"}
        try:
            yara = importlib.import_module("yara_x")
            if importlib.metadata.version("yara-x") != VERSION:
                raise Unavailable("unexpected YARA-X version")
        except (ImportError, Unavailable):
            return {**evidence, "state": "scanner_error", "reason": "the required YARA-X version is unavailable"}
        try:
            scanner = yara.Scanner(self.rules.compile(yara))
            scanner.set_timeout(SCAN_SECONDS)
            names = self._scan_pinned(scanner, target, file)
        except yara.TimeoutError:
            return {**evidence, "state": "incomplete_coverage", "reason": "the whole-file scan timed out"}
        except (OSError, ValueError, Unavailable, yara.CompileError, yara.ScanError):
            return {**evidence, "state": "scanner_error", "reason": "verified whole-file evidence is unavailable"}
        return {**evidence, "state": "findings" if names else "no_findings", "findings": names, "covered_bytes": file.size}

    @staticmethod
    def _scan_pinned(scanner: Any, target: Path, file: File) -> list[str]:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_size != file.size:
                raise Unavailable("the file does not match the expected size")
            with os.fdopen(os.dup(fd), "rb") as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != file.sha256:
                    raise Unavailable("the file does not match the expected SHA-256")
            os.lseek(fd, 0, os.SEEK_SET)
            access = Path("/proc/self/fd") if Path("/proc/self/fd").is_dir() else Path("/dev/fd")
            result = scanner.scan_file(str(access / str(fd)))
            after = os.fstat(fd)
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns,
            ):
                raise Unavailable("the file changed during the scan")
            return [r.identifier for r in result.matching_rules[:100]]
        finally:
            os.close(fd)


class Admission:
    def __init__(self, models: Path, scanner: Scanner) -> None:
        self.models = models
        self.quarantine = models / ".quarantine" / "admission"
        self.scanner = scanner

    def verify(self, manifest: list[File]) -> dict[str, Any]:
        if not manifest or any(not SHA256.fullmatch(f.sha256) or type(f.size) is not int or f.size <= 0 for f in manifest):
            return {"artifacts_verified": False, "error": "the artifact manifest has missing or invalid pins"}
        self.quarantine.mkdir(mode=0o700, parents=True, exist_ok=True)
        results = [self._verify(file) for file in manifest]
        return {"artifacts_verified": all(result["state"] == "passed" for result in results), "artifacts": results}

    def _verify(self, file: File) -> dict[str, Any]:
        held = self.quarantine / f"{file.sha256}.gguf"
        artifact = {"url": file.url, "sha256": file.sha256, "size_bytes": file.size}
        with held.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                artifact["origin"] = self._hold(file, held)
            except screen.Refused as exc:
                return {**artifact, "state": "refused", "reason": str(exc)[:500]}
            except (OSError, RuntimeError) as exc:
                return {**artifact, "state": "unavailable", "reason": str(exc)[:500]}
            try:
                checks = screen.check(held, file)
            except (OSError, RuntimeError, ValueError) as exc:
                self._discard(held)
                return {**artifact, "state": "refused", "reason": str(exc)[:500]}
            record = held.with_suffix(".json")
            try:
                evidence = json.loads(record.read_text())
            except (OSError, ValueError):
                evidence = {}
            if not isinstance(evidence, dict) or not self.scanner.reusable(evidence, file):
                evidence = self.scanner.scan(held, file)
                files.write(record, json.dumps(evidence) + "\n", 0o600)
            state = evidence["state"]
            result = {**artifact, "state": "passed" if state == "no_findings" else state,
                      "checks": checks, "malware_scan": evidence}
            if state == "findings":
                if self._reviewed(file, evidence):
                    return {**result, "state": "passed", "findings_review": REVIEW}
                self._discard(held)
            return result

    def _reviewed(self, file: File, evidence: dict[str, Any]) -> bool:
        findings = evidence.get("findings")
        return (isinstance(findings, list) and all(isinstance(name, str) for name in findings)
                and self.scanner.rules.sha == REVIEWED_RULES
                and all(evidence.get(k) == v for k, v in self.scanner.policy().items())
                and evidence.get("artifact_sha256") == file.sha256
                and evidence.get("covered_bytes") == file.size
                and frozenset(findings) == REVIEWED_FINDINGS.get(file.sha256))

    def _hold(self, file: File, held: Path) -> str:
        for local in (held, self.models / held.name):
            stat_before = local.lstat() if local.exists() else None
            if (stat_before and stat.S_ISREG(stat_before.st_mode) and stat_before.st_size == file.size
                    and files.sha256(local) == file.sha256):
                if local != held:
                    os.link(local, held, follow_symlinks=False)
                return "local"
            if local == held:
                self._discard(held)
        screen.precheck(file)
        files.fetch(file, held)
        return "registry"

    @staticmethod
    def _discard(held: Path) -> None:
        held.unlink(missing_ok=True)
        held.with_name(held.name + ".verified").unlink(missing_ok=True)


def install(arch: str) -> None:
    pins_path = Path(__file__).resolve().parents[1] / "container" / "yara-x.json"
    pins = json.loads(pins_path.read_text())
    if pins["version"] != VERSION or arch not in pins["wheels"]:
        raise ValueError(f"no YARA-X {VERSION} wheel is pinned for {arch}")
    destination = Path(sysconfig.get_paths()["purelib"])
    with tempfile.TemporaryDirectory() as temporary:
        package = Path(temporary) / "yara-x.whl"
        files.fetch(File(**pins["wheels"][arch]), package)
        with ZipFile(package) as wheel:
            wheel.extractall(destination)


def _worker() -> None:
    task = json.load(sys.stdin)
    rules = Rules(Path(task["source"]), task["version"], date.fromisoformat(task["published"]), task["sha"], task["max_age"])
    file = File(task["url"], task["expected_sha"], task["size"])
    os.nice(10)
    try:
        Path("/proc/self/oom_score_adj").write_text("1000")
    except OSError:
        pass
    print(json.dumps(Scanner(rules)._scan(Path(task["target"]), file)))


if __name__ == "__main__":
    _worker()
