"""Verification follows owner-approved pins and leaves the runtime alone."""

from __future__ import annotations

import hashlib
import json
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import ggufmake

from inference import admission, control, discovery, screen
from inference.config import File
from inference.render import ContainerPaths

RULE = b'rule local_test { strings: $word = "inference fixture marker" condition: $word }'
REPO = "example/models"
REVISION = "a" * 40


class AdmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.paths = ContainerPaths(self.root / "data", self.root / "engine", self.root / "run")
        self.paths.models.mkdir(parents=True)
        self.manifest = self.root / "rules.json"
        self.manifest.write_text(json.dumps({"version": "fixture", "sha256": hashlib.sha256(RULE).hexdigest(),
                                            "published": datetime.now(UTC).date().isoformat()}))
        self.manifest.with_name("rules.yar").write_bytes(RULE)
        self.owner = admission.Admission(self.paths.models, admission.Scanner(admission.Rules.load(self.manifest)))

    def local(self, name: str, content: bytes) -> tuple[File, Path]:
        digest = hashlib.sha256(content).hexdigest()
        file = File(f"{screen.HUB}/{REPO}/resolve/{REVISION}/{name}", digest, len(content))
        path = self.paths.model_file(digest)
        path.write_bytes(content)
        return file, path

    def test_findings_block_one_pinned_manifest_and_evidence_reuses_safe_bytes(self) -> None:
        safe, saved = self.local("safe.gguf", ggufmake.make("benign"))
        bad, existing = self.local("finding.gguf", ggufmake.make("inference fixture marker"))
        with patch.object(screen, "precheck", side_effect=AssertionError("unexpected Hub download")):
            result = self.owner.verify([safe, bad])
        self.assertFalse(result["artifacts_verified"])
        verified, blocked = result["artifacts"]
        self.assertEqual((verified["origin"], blocked["origin"]), ("local", "local"))
        self.assertEqual(verified["malware_scan"]["state"], "no_findings")
        self.assertEqual(verified["malware_scan"]["covered_bytes"], safe.size)
        self.assertEqual(blocked["malware_scan"]["state"], "findings")
        self.assertEqual(blocked["malware_scan"]["findings"], ["local_test"])
        self.assertTrue(saved.exists())
        self.assertTrue(existing.exists())
        self.assertFalse((self.owner.quarantine / existing.name).exists())
        with (patch.object(self.owner.scanner, "scan", side_effect=AssertionError("fresh evidence was not reused")),
              patch.object(screen, "precheck", side_effect=AssertionError("unexpected Hub download"))):
            self.assertTrue(self.owner.verify([safe])["artifacts_verified"])

    def test_wrong_rule_digest_blocks_verification(self) -> None:
        file, existing = self.local("safe.gguf", ggufmake.make("benign"))
        self.manifest.with_name("rules.yar").write_bytes(b"changed rules")
        outcome = self.owner.verify([file])
        self.assertFalse(outcome["artifacts_verified"])
        self.assertEqual(outcome["artifacts"][0]["malware_scan"]["state"], "scanner_error")
        self.assertTrue(existing.exists())

    def test_control_verifies_selected_pins_and_keeps_discovery_uninstallable(self) -> None:
        file, _ = self.local("weight.gguf", ggufmake.make("benign"))
        own = control.Control(self.paths, {}, [], False, False, lambda: None,
                              hub_catalog=discovery.sources([REPO]), hub_ruleset=self.manifest)
        snapshot = {"revision": REVISION, "artifacts": [
            {"file": "weight.gguf", "size_bytes": file.size, "sha256": file.sha256, "pin_state": "pinned"},
        ]}
        with patch.dict(discovery.PROVIDERS, {"huggingface": lambda _: snapshot}):
            own.discovery.refresh()
        chosen = {"repository": REPO, "revision": REVISION, "files": ["weight.gguf"]}
        self.assertEqual(own.verify_discovered({**chosen, "files": ["unlisted.gguf"]})[0], 400)
        self.assertEqual(own.verify_discovered(chosen)[0], 202)
        end = time.monotonic() + 10
        result = own.models()
        while result["discovery_verification"]["state"] == "checking" and time.monotonic() < end:
            time.sleep(0.05)
            result = own.models()
        self.assertTrue(result["discovery_verification"]["artifacts_verified"])
        self.assertFalse(result["discovery_verification"]["installable"])
        self.assertFalse(result["discovery"][0]["installable"])
        self.assertEqual(result["models"], [])
