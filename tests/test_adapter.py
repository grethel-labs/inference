"""The OpsTend adapter manifests against a copy of OpsTend's adapter schema
(`integration/opstend/adapter.schema.json`, from OpsTend 1.169.28), and against what this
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

    def test_the_clamav_scan_is_offered_and_off(self):
        for name, adapter in self.adapters.items():
            check_malware_scan(self, adapter, None)


def check_malware_scan(test, adapter, service):
    """The setting malware_scan: off unless chosen, and freshclam's one host allowed."""
    found = next(s for s in adapter["settings"] if s["name"] == "malware_scan")
    test.assertEqual((found["type"], found["options"], found["default"], found["env"], found.get("service")),
                     ("select", ["off", "on"], "off", "INFERENCE_MALWARE_SCAN", service))  # fmt: skip
    test.assertTrue(found["help"])
    test.assertIn("database.clamav.net", adapter["network"]["egress_hosts"])
    test.assertTrue(any("malware_scan" in note and "memory" in note for note in adapter["notes"]))



GATEWAYS = ("inference-gateway.yaml", "inference-gateway-vulkan.yaml", "inference-gateway-remote.yaml")
# Until a release sets digests: the image the next release builds.
NEXT = re.compile(r"ghcr\.io/grethel-labs/inference(-gateway)?:(unreleased(-vulkan)?|\d+\.\d+\.\d+(-vulkan)?@sha256:[0-9a-f]{64})")


@unittest.skipIf(yaml is None and not os.environ.get("CI"), "needs PyYAML and jsonschema (tests/requirements.txt)")
class GatewayAdapterTest(unittest.TestCase):
    """The gateway as an application: the gateway service, and the engine unless remote."""

    def setUp(self):
        self.schema = json.loads((FOLDER / "adapter.schema.json").read_text())
        self.adapters = {name: yaml.safe_load((FOLDER / name).read_text()) for name in GATEWAYS}
        self.table = table.load()

    def test_they_are_valid_adapters(self):
        for name, adapter in self.adapters.items():
            errors = sorted(jsonschema.Draft202012Validator(self.schema).iter_errors(adapter), key=str)
            self.assertEqual([e.message for e in errors], [], name)

    def test_they_follow_the_ai_model_contract(self):
        from gateway import cli, settings as gateway_settings

        known = set(re.findall(r'"(GATEWAY_[A-Z_]+)"', (ROOT / "gateway/settings.py").read_text()))
        engine_known = set(re.findall(r'"(INFERENCE_[A-Z_]+)"', (ROOT / "inference/container.py").read_text()))
        for name, adapter in self.adapters.items():
            self.assertEqual(adapter["provides"], ["ai-model"], name)
            services = {s["name"]: s for s in adapter["services"]}
            self.assertEqual(set(services), {"gateway"} if "remote" in name else {"gateway", "engine"}, name)
            published = [(s["name"], p["container"]) for s in adapter["services"] for p in s["ports"]
                         if p.get("exposure") == "lan"]  # fmt: skip
            self.assertEqual(published, [("gateway", gateway_settings.PORT)], name)  # exactly one port on the LAN
            # The public port (person keys, local models only) is declared without a hostname: nothing is published by itself.
            public = [(s["name"], p["container"], p.get("hostname")) for s in adapter["services"] for p in s["ports"]
                      if p.get("exposure") == "public"]  # fmt: skip
            self.assertEqual(public, [("gateway", 9447, None)], name)
            gateway_env = {e["name"]: e.get("value") for e in services["gateway"].get("env", [])}
            self.assertEqual(gateway_env.get("GATEWAY_PUBLIC_PORT"), "9447", name)
            wired = {s["env"] for s in adapter["settings"] if s.get("service") == "gateway"}
            self.assertLessEqual({"GATEWAY_PERSON_RATE", "GATEWAY_PERSON_TOKENS_DAY"}, wired, name)
            for service in adapter["services"]:
                self.assertTrue(NEXT.fullmatch(service["image"]), f"{name}: {service['image']}")
                self.assertEqual("-gateway" in service["image"], service["name"] == "gateway")
                self.assertEqual(service["image"].endswith("-vulkan") or "-vulkan@" in service["image"],
                                 service["name"] == "engine" and "vulkan" in name)  # fmt: skip
                self.assertTrue(service["read_only"])
                self.assertNotIn("user", service)
            settings = {s["name"]: s for s in adapter["settings"]}
            # OpsTend fills names, context, the key and a setting called model; the
            # gateway's ids carry a prefix, so a setting "model" would not match them.
            self.assertNotIn("model", settings)
            self.assertEqual((settings["api_key"]["type"], settings["api_key"].get("generate")), ("secret", True))
            for secret in ("admin_password", "secret_key"):
                self.assertEqual(settings[secret]["service"], "gateway")
                self.assertTrue(settings[secret]["generate"])
            for setting in settings.values():
                if setting["type"] == "secret":
                    self.assertNotIn("default", setting)
                if setting.get("required"):
                    self.assertTrue("default" in setting or setting["name"] == "names", setting["name"])
                targets = [(setting.get("service"), setting.get("env")), *((a["service"], a["env"]) for a in setting.get("also", []))]
                for service, env in targets:
                    self.assertIn(service, services, setting["name"])
                    self.assertIn(env, known if service == "gateway" else engine_known, setting["name"])
            for service in adapter["services"]:
                for env in service.get("env", []):
                    self.assertIn(env["name"], known if service["name"] == "gateway" else engine_known, name)
            for action in adapter["actions"]:
                self.assertEqual(action["command"][0], "gateway")
                self.assertIn(action["command"][1], cli.OPERATIONS, action["id"])
                if len(action["command"]) > 2:
                    self.assertIn(action["command"][2], gateway_settings.BACKENDS)
            self.assertIn("connection", {a["id"] for a in adapter["actions"]})
            # What OpsTend's adapter field `uses` needs of a service: two actions that take the
            # client's name as their last argument (OpsTend appends it), docs/gateway.md.
            actions = {a["id"]: a for a in adapter["actions"]}
            for action, command in (("client-key-add", "client-key-add"), ("client-key-revoke", "client-key-revoke")):
                self.assertEqual((actions[action]["service"], actions[action]["command"]), ("gateway", ["gateway", command]),
                                 f"{name}: {action}")  # fmt: skip
                self.assertTrue(actions[action]["help"])
            hosts = adapter["network"]["egress_hosts"]
            self.assertEqual(adapter["network"]["egress"], "allowlist")
            from gateway.cloud import PRESETS

            for preset in PRESETS.values():
                self.assertIn(preset["base_url"].split("/")[2], hosts, name)
            # The subscriptions' sign-ins and answers, and nothing the documentation does not name.
            for host in ("auth.openai.com", "chatgpt.com", "ollama.com", "accounts.google.com",
                         "oauth2.googleapis.com", "cloudcode-pa.googleapis.com"):  # fmt: skip
                self.assertIn(host, hosts, name)
            documented = (ROOT / "docs/gateway.md").read_text()
            for host in hosts:
                self.assertIn(f"`{host}`", documented, f"{name}: {host} is not in docs/gateway.md")
            for pin in json.loads((ROOT / "container/gateway-tools.json").read_text()).values():
                if pin.get("when") == "sign-in":  # downloaded at run time
                    self.assertIn("github.com", hosts)
            if "engine" in services:
                self.assertIn(table.SOURCE.removeprefix("https://"), hosts)
                engine = services["engine"]
                env = {e["name"]: e.get("value") for e in engine["env"]}
                self.assertEqual(env["INFERENCE_NAMES"], "engine")
                self.assertEqual(env["INFERENCE_CONTROL_PORT"], "9446")
                gateway_env = {e["name"]: e.get("value") for e in services["gateway"]["env"]}
                self.assertEqual(gateway_env["GATEWAY_ENGINE_URL"], "https://engine:9444")
                key = settings["engine_key"]
                self.assertEqual((key["env"], key["service"], key["also"]),
                                 ("INFERENCE_API_KEY", "engine", [{"env": "GATEWAY_ENGINE_KEY", "service": "gateway"}]))
                chosen = self.table[settings["local_model"]["default"]]
                self.assertGreaterEqual(engine["memory_mb"], chosen["needs"]["memory_mb"], name)
                self.assertLessEqual(set(settings["local_model"]["options"]), set(self.table))
                self.assertGreater(adapter["resources"]["storage_gb"] * 1e9, chosen["size"], name)
                self.assertEqual(bool(adapter.get("devices")), "vulkan" in name)
                check_malware_scan(self, adapter, "engine")
            else:
                self.assertNotIn("malware_scan", settings)
                self.assertNotIn("database.clamav.net", hosts)
                # Local models only from engines of the fleet (EngineAdapterTest).
                self.assertEqual(settings["default_scope"]["default"], "cloud")


ENGINES = {"inference-engine.yaml": False, "inference-engine-vulkan.yaml": True}


@unittest.skipIf(yaml is None and not os.environ.get("CI"), "needs PyYAML and jsonschema (tests/requirements.txt)")
class EngineAdapterTest(unittest.TestCase):
    """An engine as a service of its own, and the gateway that is given every engine."""

    def setUp(self):
        self.schema = json.loads((FOLDER / "adapter.schema.json").read_text())

    def load(self, name):
        found = yaml.safe_load((FOLDER / name).read_text())
        errors = sorted(jsonschema.Draft202012Validator(self.schema).iter_errors(found), key=str)
        self.assertEqual([e.message for e in errors], [], name)
        return found

    def test_the_engines(self):
        for name, gpu in ENGINES.items():
            adapter = self.load(name)
            self.assertEqual((adapter["provides"], adapter["id"]), (["ai-engine"], name.removesuffix(".yaml")))
            service = adapter["services"][0]
            # The API first, the control API second: OpsTend reads them in this order.
            self.assertEqual([(p["container"], p["exposure"]) for p in service["ports"]], [(9444, "lan"), (9446, "lan")])
            env = {e["name"]: e["value"] for e in service["env"]}
            self.assertEqual(env["INFERENCE_CONTROL_PORT"], "9446")
            commands = {a["id"]: a["command"] for a in adapter["actions"]}
            for action in ("client-key-add", "client-key-revoke"):
                self.assertEqual(commands[action], ["inference", action])
                self.assertIn(action, container.OPERATIONS)
            self.assertEqual(commands["connection"][:2], ["inference", "connect"])
            clients = next(s for s in adapter["settings"] if s["env"] == "INFERENCE_CONTROL_CLIENTS")
            self.assertEqual(clients["default"], "0")
            self.assertEqual(bool(adapter.get("devices")), gpu)
            self.assertEqual(adapter["network"]["egress_hosts"], ["huggingface.co", "*.hf.co", "database.clamav.net"])

    def test_the_gateway_uses_every_engine(self):
        adapter = self.load("inference-gateway-remote.yaml")
        self.assertEqual(adapter["uses"], [{"slot": "ai-engine", "required": False, "many": True, "service": "gateway"}])


ORDER = {
    "inference-gateway-vulkan.yaml": (10, False),
    "inference-gateway.yaml": (20, False),
    "inference-gateway-remote.yaml": (30, False),
    "adapter-vulkan.yaml": (40, False),
    "adapter.yaml": (50, False),
    "inference-engine-vulkan.yaml": (60, True),
    "inference-engine.yaml": (70, True),
}


@unittest.skipIf(yaml is None and not os.environ.get("CI"), "needs PyYAML and jsonschema (tests/requirements.txt)")
class ProgramTest(unittest.TestCase):
    """All seven adapters are variants of one OpsTend program (docs/design-app-shop.md)."""

    def setUp(self):
        self.schema = json.loads((FOLDER / "adapter.schema.json").read_text())
        self.adapters = {name: yaml.safe_load((FOLDER / name).read_text()) for name in ORDER}

    def test_every_adapter_is_a_variant_of_the_inference_program(self):
        for name, (order, part) in ORDER.items():
            block = self.adapters[name]["program"]
            self.assertEqual(block["id"], "inference", name)
            self.assertEqual(block["order"], order, name)
            self.assertEqual(block.get("part", False), part, name)
            self.assertRegex(block["id"], r"^[a-z0-9][a-z0-9-]{0,39}$")
            self.assertTrue(1 <= len(block["variant"]) <= 40, name)
            self.assertTrue(0 < len(block["summary"]) <= 160 and "\n" not in block["summary"], name)
            self.assertLessEqual(set(block), {"id", "name", "description", "variant", "summary", "order", "part"}, name)
            errors = list(jsonschema.Draft202012Validator(self.schema).iter_errors(self.adapters[name]))
            self.assertEqual([e.message for e in errors], [], name)

    def test_variants_are_distinct_and_the_program_is_named_by_the_first(self):
        labels = [a["program"]["variant"] for a in self.adapters.values()]
        self.assertEqual(len(set(labels)), len(labels))
        self.assertEqual(len({a["program"]["order"] for a in self.adapters.values()}), len(self.adapters))
        first = self.adapters["inference-gateway-vulkan.yaml"]["program"]
        self.assertEqual(first["name"], "Inference")
        self.assertEqual(
            first["description"], "Local models, subscriptions and cloud providers through one AI gateway."
        )


if __name__ == "__main__":
    unittest.main()
