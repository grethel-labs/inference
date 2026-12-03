"""The container's process 1, run for real against a stand-in for llama-server
(`tests/fake_engine`): no network, no model, no container runtime. The real engine and
a real model are tried in CI with the built image.
"""

import hashlib
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from inference import certs, container, keys, table  # noqa: E402
from inference.config import Invalid  # noqa: E402

GOOD_A = b"GGUF" + b"a" * 60
GOOD_B = b"GGUF" + b"b" * 60
BROKEN = b"this is not a model" + b"\0" * 45
KEY = "k" * 48


def entry(name, content, default=True):
    return {
        "id": name,
        "license": "apache-2.0",
        "tools": False,
        "default": default,
        "model": {
            "url": f"https://models.invalid/{name}.gguf",
            "sha256": hashlib.sha256(content).hexdigest(),
            "size": len(content),
        },
    }


class SettingsTest(unittest.TestCase):
    def test_models_come_from_the_table(self):
        given = container.settings({"INFERENCE_MODELS": "smollm2-135m-instruct, qwen3.5-4b", "INFERENCE_NAMES": "192.0.2.10"})
        engine = {"name": "llama.cpp", "build": "b12359", "backend": "cpu", "arch": "x64", "sha256": "0" * 64}
        raw = container.raw_config(given, engine, table.load())
        self.assertEqual([m["id"] for m in raw["models"]], ["smollm2-135m-instruct", "qwen3.5-4b"])
        self.assertEqual([m.get("default", False) for m in raw["models"]], [True, False])
        self.assertEqual(raw["listen"]["names"], ["192.0.2.10"])
        self.assertEqual(raw["listen"]["port"], 9444)
        container.parse(raw)

    def test_what_is_not_in_the_table_is_refused(self):
        engine = {"name": "llama.cpp", "build": "b12359", "backend": "cpu", "arch": "x64", "sha256": "0" * 64}
        for env in ({}, {"INFERENCE_MODELS": "something-else"}, {"INFERENCE_MODELS": "qwen3.5-4b,qwen3.5-4b"},
                    {"INFERENCE_MODELS": "smollm2-135m-instruct", "INFERENCE_CONTEXT": "100000"}):
            with self.assertRaises(Invalid, msg=env):
                container.raw_config(container.settings(env), engine, table.load())

    def test_mistakes_in_the_environment_are_refused(self):
        for env in (
            {"INFERENCE_PORT": "80"},
            {"INFERENCE_PORT": "abc"},
            {"INFERENCE_NAMES": "a,IP:1.2.3.4 x"},
            {"INFERENCE_API_KEY": "short"},
            {"INFERENCE_API_KEY": "with space " * 5},
            {"INFERENCE_CLIENT": "service"},
            {"INFERENCE_CLIENT": "Bad Name"},
            {"INFERENCE_TLS_CERT": "-----BEGIN CERTIFICATE-----"},
            {"INFERENCE_TLS_CERT": "x", "INFERENCE_TLS_KEY": "y"},
            {"INFERENCE_VULKAN_DEVICES": "0;rm"},
            {"INFERENCE_PRUNE": "yes"},
            {"INFERENCE_API_KEY_FILE": "/nonexistent/key"},
        ):
            with self.assertRaises(Invalid, msg=env):
                container.settings(env)

    def test_a_secret_can_be_a_mounted_file(self):
        file = Path(tempfile.mkdtemp()) / "key"
        file.write_text(KEY + "\n")
        self.assertEqual(container.settings({"INFERENCE_API_KEY_FILE": str(file)}).api_key, KEY)

    def test_the_server_sees_a_clean_environment(self):
        paths = container.paths_from({})
        given = container.settings({"INFERENCE_VULKAN_DEVICES": "0"})
        env = container.server_env(paths, given)
        self.assertEqual(env["GGML_VK_VISIBLE_DEVICES"], "0")
        self.assertFalse([k for k in env if "PROXY" in k.upper() or k.startswith("LLAMA_ARG")])

    def test_a_host_configuration_works_unchanged(self):
        """The engine is the image's, whatever the file says."""
        folder = Path(tempfile.mkdtemp())
        (folder / "c.json").write_text((ROOT / "examples/config.json").read_text())
        engine = {"name": "llama.cpp", "build": "b12359", "backend": "cpu", "arch": "x64", "sha256": "0" * 64}
        given = container.settings({"INFERENCE_CONFIG": str(folder / "c.json")})
        found = container.parse(container.raw_config(given, engine, {}))
        self.assertEqual((found.engine.build, found.engine.backend), ("b12359", "cpu"))
        self.assertEqual(found.names, ["192.0.2.10"])


class SupervisorTest(unittest.TestCase):
    def setUp(self):
        self.top = Path(tempfile.mkdtemp())
        engine = self.top / "engine"
        engine.mkdir()
        (engine / "current").symlink_to(ROOT / "tests/fake_engine")
        (engine / "engine.json").write_text(json.dumps(
            {"name": "llama.cpp", "build": "b1", "backend": "cpu", "arch": "x64", "sha256": "0" * 64}))
        (self.top / "data/models").mkdir(parents=True)
        for content in (GOOD_A, GOOD_B, BROKEN):
            (self.top / "data/models" / (hashlib.sha256(content).hexdigest() + ".gguf")).write_bytes(content)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.env = {
            "PATH": os.environ["PATH"],
            "INFERENCE_DATA": str(self.top / "data"),
            "INFERENCE_ENGINE": str(engine),
            "INFERENCE_RUN": str(self.top / "run"),
            "INFERENCE_CONFIG": str(self.top / "config.json"),
            "INFERENCE_HOST": "127.0.0.1",
            "INFERENCE_PORT": str(self.port),
            "INFERENCE_NAMES": "192.0.2.10",
            "INFERENCE_CLIENT": "opstend",
            "INFERENCE_API_KEY": KEY,
            "INFERENCE_START_SECONDS": "30",
            # None of these may reach the server; the stand-in refuses to start if one does.
            "LLAMA_ARG_TOOLS": "all",
            "HTTPS_PROXY": "http://proxy.invalid:3128",
        }
        self.state = self.top / "data/state"
        self.trust = self.state / "ca.crt"
        self.process = None
        self.configure(entry("a", GOOD_A))

    def tearDown(self):
        self.stop()

    def configure(self, *models):
        (self.top / "config.json").write_text(json.dumps({"service": "inference", "models": list(models)}))

    def start(self, wait="running", **more):
        self.process = subprocess.Popen(
            [sys.executable, str(ROOT / "bin/container")], env={**self.env, **more},
            stderr=subprocess.PIPE, text=True,
        )  # fmt: skip
        end = time.monotonic() + 30
        while time.monotonic() < end:
            if self.process.poll() is not None:
                break
            if self.status().get("result") == wait and self.answers():
                return
            time.sleep(0.1)
        if wait != "exit":
            self.fail(f"not {wait}: {self.status()} {self.process.stderr.read() if self.process.poll() is not None else ''}")

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            self.process.wait(20)
        code = self.process.returncode if self.process else None
        if self.process and self.process.stderr:
            self.process.stderr.close()
        (self.state / "status.json").unlink(missing_ok=True)
        return code

    def status(self):
        try:
            return json.loads((self.state / "status.json").read_text())
        except (OSError, ValueError):
            return {}

    def call(self, path, key=KEY, body=None, trust=None):
        context = ssl.create_default_context(cafile=str(trust or self.trust))
        request = urllib.request.Request(
            f"https://127.0.0.1:{self.port}{path}", data=json.dumps(body).encode() if body else None,
            headers={"authorization": f"Bearer {key}"},
        )  # fmt: skip
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
        with opener.open(request, timeout=10) as answer:
            return json.loads(answer.read())

    def answers(self):
        try:
            return self.call("/health")["status"] == "ok"
        except (OSError, ValueError):
            return False

    def tool(self, *args, **more):
        done = subprocess.run(
            [sys.executable, str(ROOT / "bin/container"), *args, "--format", "json"],
            env={**self.env, **more}, capture_output=True, text=True,
        )  # fmt: skip
        return done.returncode, (json.loads(done.stdout) if done.stdout.strip().startswith("{") else done.stdout)

    def served(self):
        return [m["id"] for m in self.call("/v1/models")["data"]]

    def test_first_start_serves_with_the_given_key_and_its_own_authority(self):
        self.start()
        self.assertEqual(self.served(), ["a"])
        chat = self.call("/v1/chat/completions", body={"model": "a", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(chat["choices"][0]["message"]["content"], "OK")
        with self.assertRaises(urllib.error.HTTPError) as refused:
            self.call("/v1/models", key="wrong" * 10)
        self.assertEqual(refused.exception.code, 401)
        self.assertEqual(sorted(keys.read(self.state / "api-keys")), ["opstend", "service"])
        self.assertEqual((self.state / "api-keys").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        # What an orchestrator reads: no key unless it asks for a client's.
        code, found = self.tool("connect")
        self.assertEqual(code, 0)
        self.assertEqual(found["url"], f"https://192.0.2.10:{self.port}/v1")
        self.assertEqual(found["ca_pem"], (self.state / "ca.crt").read_text())
        self.assertIsNone(found["api_key"])
        self.assertEqual(self.tool("connect", "--client", "opstend")[1]["api_key"], KEY)
        self.assertEqual(self.tool("health")[1]["result"], "healthy")
        self.assertEqual(self.tool("status")[1]["last_start"]["result"], "running")
        self.assertEqual(self.stop(), 0)

    def test_a_new_key_works_after_the_server_was_told(self):
        self.start()
        code, added = self.tool("key", "--add", "second")
        self.assertEqual((code, added["server"]), (0, "restarted"))
        end = time.monotonic() + 20
        while time.monotonic() < end:
            try:
                if self.call("/v1/models", key=added["api_key"]):
                    break
            except (OSError, ValueError):
                time.sleep(0.2)
        self.assertEqual(self.call("/v1/models", key=added["api_key"])["data"][0]["id"], "a")
        self.assertEqual(self.call("/v1/models")["data"][0]["id"], "a")  # the first key still works

    def test_other_models_are_taken_and_a_broken_one_goes_back(self):
        self.start()
        self.stop()
        self.configure(entry("b", GOOD_B))
        self.start()
        self.assertEqual(self.served(), ["b"])
        self.stop()
        self.configure(entry("c", BROKEN))
        self.start(wait="rolled_back")
        self.assertEqual(self.served(), ["b"])
        status = self.status()
        self.assertEqual(status["models"], ["b"])
        self.assertIn("c does not answer", status["reason"])
        self.assertEqual(self.tool("health")[0], 1)  # the wanted model is not what runs: say so
        self.assertEqual(self.stop(), 0)
        # An orchestrator that goes back by itself wants the failure instead.
        self.start(wait="exit", INFERENCE_GO_BACK="0")
        self.assertEqual(self.process.wait(30), 1)
        self.assertEqual(self.status()["result"], "failed")

    def test_a_first_start_that_is_not_healthy_fails(self):
        self.configure(entry("c", BROKEN))
        self.start(wait="exit")
        self.assertEqual(self.process.wait(30), 1)
        self.assertIn("c does not answer", self.process.stderr.read())

    def test_an_invalid_configuration_exits_2_and_starts_nothing(self):
        self.configure({**entry("a", GOOD_A), "options": {"tools": "all"}})
        self.start(wait="exit")
        self.assertEqual(self.process.wait(30), 2)
        self.assertFalse((self.state / "api-keys").exists())

    def test_the_certificate_is_renewed_at_start_and_clients_keep_working(self):
        self.start()
        self.stop()
        store = certs.Store(self.state)
        authority = store.ca.read_bytes()
        certs.issue(store, store.names.read_text(), days=certs.RENEW_BEFORE_DAYS - 1)
        short = store.cert.read_bytes()
        self.start()
        self.assertNotEqual(store.cert.read_bytes(), short)
        self.assertEqual(store.ca.read_bytes(), authority)
        saved = self.top / "authority-a-client-kept.pem"
        saved.write_bytes(authority)
        self.assertEqual(self.call("/v1/models", trust=saved)["data"][0]["id"], "a")

    def test_a_provided_certificate_is_used_and_no_authority_is_made(self):
        other = certs.Store(self.top / "elsewhere")
        certs.ensure(other, ["127.0.0.1"])
        self.trust = other.ca
        self.start(INFERENCE_TLS_CERT=other.cert.read_text(), INFERENCE_TLS_KEY=other.key.read_text())
        self.assertFalse((self.state / "ca.crt").exists())
        self.assertEqual(self.call("/v1/models", trust=other.ca)["data"][0]["id"], "a")
        more = {"INFERENCE_TLS_CERT": other.cert.read_text(), "INFERENCE_TLS_KEY": other.key.read_text()}
        self.assertIsNone(self.tool("connect", **more)[1]["ca_pem"])
        self.assertEqual(self.tool("status", **more)[1]["certificate"]["kind"], "provided")

    def test_backup_and_restore_bring_keys_and_authority_back(self):
        self.start()
        saved = self.top / "backup.tar.gz"
        self.assertEqual(self.tool("backup", "--to", str(saved))[0], 0)
        authority = (self.state / "ca.crt").read_bytes()
        self.stop()
        for file in self.state.iterdir():
            file.unlink()
        code, found = self.tool("restore", "--from", str(saved))
        self.assertEqual((code, found["server"]), (0, "restart the container to use it"))
        self.start()
        self.assertEqual((self.state / "ca.crt").read_bytes(), authority)
        self.assertEqual(self.served(), ["a"])

    def test_prune_keeps_what_is_configured(self):
        self.start(INFERENCE_PRUNE="1")
        left = sorted(p.name for p in (self.top / "data/models").glob("*.gguf"))
        self.assertEqual(left, [hashlib.sha256(GOOD_A).hexdigest() + ".gguf"])
        self.assertEqual(len(self.status()["removed"]), 2)


if __name__ == "__main__":
    unittest.main()
