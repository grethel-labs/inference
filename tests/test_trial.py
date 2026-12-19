"""INFERENCE_TRIAL=1: a copy of an engine (OpsTend's trial of an update) starts, checks its
configuration, table, TLS and API, and loads, downloads and changes nothing.
"""

import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from inference import container  # noqa: E402
from inference.config import Invalid  # noqa: E402

import test_container  # noqa: E402


class SettingsTest(unittest.TestCase):
    def test_the_switch_is_zero_or_one(self):
        self.assertTrue(container.settings({"INFERENCE_TRIAL": "1"}).trial)
        self.assertFalse(container.settings({}).trial)
        with self.assertRaises(Invalid):
            container.settings({"INFERENCE_TRIAL": "yes"})


class TrialTest(test_container.Running):
    setUp = test_container.ControlTest.setUp
    control = test_container.ControlTest.control

    def state_files(self):
        return {p.name: p.read_bytes() for p in self.state.iterdir()
                if p.is_file() and p.name not in ("status.json",)}  # fmt: skip

    def models_files(self):
        return sorted(p.name for p in (self.top / "data/models").glob("*.gguf"))

    def test_starts_without_a_model_and_changes_nothing(self):
        self.start()  # a first, ordinary start: keys, certificate, applied.json
        (self.state / "active.json").write_text(json.dumps({"id": "b", "profile": "long"}))
        self.stop()
        before, files = self.state_files(), self.models_files()
        # Another name, as a copy has another host name: its certificate must not reach the state.
        self.start(wait="trial", INFERENCE_TRIAL="1", INFERENCE_PRUNE="1", INFERENCE_MODELS="missing",
                   INFERENCE_NAMES="192.0.2.99")
        self.assertEqual(self.call("/v1/models")["data"], [])  # nothing loaded, not even active.json's
        self.assertEqual(self.status()["result"], "trial")
        status, found = self.control("GET")
        self.assertEqual(status, 200)
        self.assertTrue(found["trial"])
        for method, path, body in (("POST", "/control/v1/models", {"id": "b"}),
                                   ("POST", "/control/v1/active", {"id": "b", "profile": "long"}),
                                   ("DELETE", "/control/v1/models/b", None),
                                   ("POST", "/control/v1/discovery/refresh", {})):  # fmt: skip
            status, found = self.control(method, path, body)
            self.assertEqual(status, 409, (method, path))
            self.assertIn("trial", found["error"])
        self.assertEqual(self.stop(), 0)
        self.assertEqual(self.state_files(), before)  # applied.json, active.json, keys: as they were
        self.assertEqual(self.models_files(), files)  # no prune, no download
        # "missing" is not downloaded although INFERENCE_MODELS names it.
        self.assertNotIn(hashlib.sha256(b"not there").hexdigest() + ".gguf", self.models_files())

    def test_a_configuration_error_still_fails(self):
        self.start(wait="exit", INFERENCE_TRIAL="1", INFERENCE_MODELS="not-in-the-table")
        self.assertEqual(self.process.wait(20), 2)


if __name__ == "__main__":
    unittest.main()


class AdapterTest(unittest.TestCase):
    """Each engine adapter says what a sealed copy gets; a gateway has no model cache."""

    def test_engines_declare_the_trial_and_gateways_do_not(self):
        yaml = __import__("yaml")
        folder = ROOT / "integration/opstend"
        for path in sorted(folder.glob("*.yaml")):
            adapter = yaml.safe_load(path.read_text())
            for service in adapter.get("services", []):
                env = {e["name"]: e for e in service.get("env", [])}
                volumes = {v["name"]: v for v in service.get("volumes", [])}
                if "gateway" in path.name:
                    self.assertNotIn("INFERENCE_TRIAL", env, path.name)
                    continue
                self.assertEqual((env["INFERENCE_TRIAL"]["value"], env["INFERENCE_TRIAL"]["trial"]), ("0", "1"), path.name)
                self.assertEqual(volumes["models"].get("trial"), "empty", path.name)
                self.assertNotIn("trial", volumes["state"], path.name)  # keys and certificate are copied
