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

from inference import admission, control, discovery, gguf, screen
from inference.config import File
from inference.render import ContainerPaths

RULE = b"""
rule metadata_marker {
    strings: $marker = "inference fixture marker"
    condition: $marker
}

rule short_pattern_overlap {
    strings:
        $first = { 41 42 43 44 }
        $second = { 54 45 53 54 }
    condition: all of them
}
"""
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
        self.assertEqual(blocked["malware_scan"]["findings"], ["metadata_marker"])
        self.assertTrue(saved.exists())
        self.assertTrue(existing.exists())
        self.assertFalse((self.owner.quarantine / existing.name).exists())
        with (patch.object(self.owner.scanner, "scan", side_effect=AssertionError("fresh evidence was not reused")),
              patch.object(screen, "precheck", side_effect=AssertionError("unexpected Hub download"))):
            self.assertTrue(self.owner.verify([safe])["artifacts_verified"])

    def test_short_pattern_overlap_in_weights_requires_review(self) -> None:
        content = bytearray(ggufmake.make(tensors=((32,),), plain=True))
        header = gguf.parse(lambda size: bytes(content[:size]))
        # Inert bytes inside the tensor. The GGUF structure remains valid.
        start = header.data_start
        content[start : start + 12] = b"ABCD\0\0\0\0TEST"
        file, existing = self.local("tensor-match.gguf", bytes(content))
        self.assertEqual(gguf.check_file(existing)[1], [])

        outcome = self.owner.verify([file])

        self.assertFalse(outcome["artifacts_verified"])
        artifact = outcome["artifacts"][0]
        self.assertEqual(artifact["state"], "findings")
        self.assertEqual(artifact["malware_scan"]["findings"], ["short_pattern_overlap"])
        self.assertEqual(artifact["malware_scan"]["covered_bytes"], file.size)
        self.assertFalse((self.owner.quarantine / existing.name).exists())

    def test_unsafe_structure_is_refused_even_with_a_pinned_digest(self) -> None:
        cases = {
            "padding": (ggufmake.make(dirty_padding=True), "should be padding"),
            "trailing": (ggufmake.make(trailing=b"inert appended data"), "after the end"),
            "template": (ggufmake.make(template="{{ 'powershell -enc TEST' }}"), "chat template"),
        }
        for name, (content, reason) in cases.items():
            with self.subTest(name=name):
                file, existing = self.local(f"{name}.gguf", content)
                with patch.object(self.owner.scanner, "scan", side_effect=AssertionError("structural check skipped")):
                    outcome = self.owner.verify([file])

                self.assertFalse(outcome["artifacts_verified"])
                artifact = outcome["artifacts"][0]
                self.assertEqual(artifact["state"], "refused")
                self.assertIn(reason, artifact["reason"])
                self.assertNotIn("malware_scan", artifact)
                self.assertFalse((self.owner.quarantine / existing.name).exists())

    def test_review_matches_only_the_complete_pinned_scan(self) -> None:
        reviewed, _ = self.local("reviewed.gguf", ggufmake.make("inference fixture marker"))
        other, _ = self.local("other.gguf", ggufmake.make("more inference fixture marker"))
        with (
            patch.object(admission, "REVIEWED_RULES", self.owner.scanner.rules.sha),
            patch.dict(admission.REVIEWED_FINDINGS, {reviewed.sha256: frozenset({"metadata_marker"})}, clear=True),
        ):
            result = self.owner.verify([reviewed, other])
            self.assertFalse(result["artifacts_verified"])
            accepted, blocked = result["artifacts"]
            self.assertEqual(accepted["state"], "passed")
            self.assertEqual(accepted["findings_review"], admission.REVIEW)
            scan = accepted["malware_scan"]
            self.assertEqual(scan["state"], "findings")
            self.assertEqual(blocked["state"], "findings")
            self.assertFalse(self.owner._reviewed(reviewed, {**scan, "covered_bytes": reviewed.size - 1}))
            self.assertFalse(self.owner._reviewed(reviewed, {**scan, "rules_sha256": "0" * 64}))
            self.assertFalse(self.owner._reviewed(reviewed, {**scan, "findings": ["metadata_marker", "new_rule"]}))
        self.assertFalse(self.owner.verify([reviewed])["artifacts_verified"])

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
        # The candidate of that very revision shows the outcome; installable stays false.
        self.assertEqual(result["discovery"][0]["admission"], "verified")
        self.assertIn("weight.gguf", result["discovery"][0]["admission_reason"])
        self.assertEqual(result["models"], [])
        # Another revision is not covered by it.
        own.discovery._data[own.discovery.approved[0]]["revision"] = "b" * 40
        self.assertEqual(own.models()["discovery"][0]["admission"], "pending")
