"""The OpsTend adapter manifests against a copy of OpsTend's adapter schema
(`integration/opstend/adapter.schema.json`, from OpsTend 0.36.0), and against what this
repository itself says: the model table, the image name, the port and the paths.
"""

import json
import os
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from inference import container, render, table  # noqa: E402

try:
    import jsonschema
    import yaml
except ImportError:  # pragma: no cover - CI installs tests/requirements.txt
    jsonschema = yaml = None

FOLDER = ROOT / "integration/opstend"
# A released image, by tag and digest.
IMAGE = re.compile(r"ghcr\.io/grethel-labs/inference:(\d+\.\d+\.\d+)(-vulkan)?@sha256:[0-9a-f]{64}")


@unittest.skipIf(yaml is None and not os.environ.get("CI"), "needs PyYAML and jsonschema (tests/requirements.txt)")
class AdapterTest(unittest.TestCase):
    def setUp(self):
        self.schema = json.loads((FOLDER / "adapter.schema.json").read_text())
        self.adapters = {
            name: yaml.safe_load((FOLDER / name).read_text()) for name in ("adapter.yaml", "adapter-vulkan.yaml")
        }
        self.table = table.load()

    def test_they_are_valid_adapters(self):
        jsonschema.Draft202012Validator.check_schema(self.schema)
        for name, adapter in self.adapters.items():
            errors = sorted(jsonschema.Draft202012Validator(self.schema).iter_errors(adapter), key=str)
            self.assertEqual([e.message for e in errors], [], name)

    def test_the_schema_refuses_mistakes(self):
        broken = {**self.adapters["adapter.yaml"], "provides": ["no-such-slot"]}
        self.assertTrue(list(jsonschema.Draft202012Validator(self.schema).iter_errors(broken)))

    def test_they_follow_opstend_s_rules_for_adapters(self):
        for name, adapter in self.adapters.items():
            self.assertEqual(adapter["provides"], ["ai-model"], name)
            service = adapter["services"][0]
            match = IMAGE.fullmatch(service["image"])
            self.assertTrue(match, f"{name}: {service['image']}")
            self.assertEqual(bool(match.group(2)), name == "adapter-vulkan.yaml")
            self.assertTrue(service["read_only"])
            self.assertNotIn("user", service)  # the image's own user, which is not root
            self.assertEqual(adapter["network"]["egress"], "allowlist")
            self.assertFalse(adapter["network"].get("lan", False))
            for setting in adapter["settings"]:
                if setting["type"] == "secret":
                    self.assertNotIn("default", setting)
            self.assertTrue(adapter["tests"])
            self.assertEqual(bool(adapter.get("devices")), name == "adapter-vulkan.yaml")

    def test_they_agree_with_the_service(self):
        paths = container.paths_from({})
        for name, adapter in self.adapters.items():
            service = adapter["services"][0]
            self.assertEqual(service["ports"][0]["container"], container.PORT)
            volumes = {v["path"]: v["backup"] for v in service["volumes"]}
            # Models come back by downloading; keys and certificates do not.
            self.assertEqual(volumes, {str(paths.models): False, str(paths.etc): True}, name)
            env = {s["env"] for s in adapter["settings"]} | {e["name"] for e in service["env"]}
            known = set(re.findall(r'"(INFERENCE_[A-Z_]+)"', (ROOT / "inference/container.py").read_text()))
            self.assertLessEqual(env, known, name)
            model = next(s for s in adapter["settings"] if s["name"] == "model")
            self.assertLessEqual(set(model["options"]), set(self.table), name)
            chosen = self.table[model["default"]]
            self.assertGreaterEqual(adapter["resources"]["memory_mb"], chosen["needs"]["memory_mb"], name)
            self.assertGreaterEqual(service["memory_mb"], chosen["needs"]["memory_mb"], name)
            self.assertGreater(adapter["resources"]["storage_gb"] * 1e9, chosen["size"], name)
            if not adapter.get("devices"):
                self.assertFalse([m for m in model["options"] if self.table[m]["needs"]["gpu"]], name)
            # Every download of the table is covered by the hosts the adapter allows.
            self.assertIn(table.SOURCE.removeprefix("https://"), adapter["network"]["egress_hosts"])
            secret = next(s for s in adapter["settings"] if s["type"] == "secret")
            self.assertEqual((secret["env"], secret.get("generate")), ("INFERENCE_API_KEY", True))
            for action in adapter.get("actions", []):
                self.assertEqual(action["command"][0], "inference")
                self.assertIn(action["command"][1], container.OPERATIONS)
        self.assertIsInstance(paths, render.ContainerPaths)


if __name__ == "__main__":
    unittest.main()
