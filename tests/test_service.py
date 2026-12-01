import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from inference import config, host, keys, manage, render  # noqa: E402

EXAMPLE = json.loads((ROOT / "examples/config.json").read_text())


def changed(change):
    raw = json.loads(json.dumps(EXAMPLE))
    change(raw)
    return raw


class ConfigTest(unittest.TestCase):
    def test_the_example_is_valid_and_pins_every_download(self):
        found = config.parse(EXAMPLE)
        for model in found.models:
            for file in model.files():
                self.assertRegex(file.sha256, "^[0-9a-f]{64}$")
                # A revision, not a branch that may change under the checksum.
                self.assertRegex(file.url, "/resolve/[0-9a-f]{40}/")
        self.assertIn(f"/{found.engine.build}/llama-{found.engine.build}-bin-ubuntu-vulkan-x64", found.engine.url)

    def test_only_tuning_options_reach_the_server(self):
        """Nothing about where it listens, what it may read or reach, and never its
        built-in agent tools.
        """
        for name in ("tools", "host", "port", "api-key", "media-path", "slot-save-path", "props",
                     "models-dir", "model", "ssl-key-file", "slots", "log-file", "rpc"):
            with self.assertRaises(config.Invalid, msg=name):
                config.parse(changed(lambda c: c["defaults"].update({name: "x"})))

    def test_values_cannot_smuggle_lines_into_the_presets(self):
        with self.assertRaises(config.Invalid):
            config.parse(changed(lambda c: c["defaults"].update({"flash-attn": "on\ntools = all"})))
        with self.assertRaises(config.Invalid):
            config.parse(changed(lambda c: c["models"][0].update(id="a]\n[b")))
        with self.assertRaises(config.Invalid):
            config.parse(changed(lambda c: c["listen"].update(names=["a,IP:1.2.3.4"])))

    def test_mistakes_are_refused(self):
        for change in (
            lambda c: c.update(extra=1),
            lambda c: c["engine"].update(sha256="abc"),
            lambda c: c["engine"].update(build="latest"),
            lambda c: c["models"][0]["model"].update(url="http://example.org/x.gguf"),
            lambda c: c["models"].append(c["models"][0]),
            lambda c: c["models"][1].update(default=True),
            lambda c: c["listen"].update(allow_from=[]),
            lambda c: c["listen"].update(port=80),
            lambda c: c["models"][0]["options"].update({"ctx-size": "big"}),
        ):
            with self.assertRaises(config.Invalid):
                config.parse(changed(change))


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.config = config.parse(EXAMPLE)
        self.paths = render.Paths(Path("/"))

    def test_presets_name_files_by_checksum_and_load_the_default(self):
        text = render.presets(self.config, self.paths)
        first = self.config.models[0]
        self.assertIn(f"[{first.id}]\nmodel = /var/lib/inference/models/{first.model.sha256}.gguf", text)
        self.assertEqual(text.count("load-on-startup = true"), 1)
        self.assertIn("jinja = true", text)  # tool calls need the chat template
        self.assertIn("model-draft = ", text)

    def test_the_service_is_sealed_in(self):
        unit = render.unit(self.config, self.paths)
        for needed in ("--api-key-file", "--ssl-key-file", "--no-slots", "--no-ui", "NoNewPrivileges=yes",
                       "ProtectSystem=strict", "CapabilityBoundingSet=\n"):
            self.assertIn(needed, unit)
        self.assertNotIn("--tools", unit)
        fence = render.fence(self.config, 998)
        self.assertIn("meta skuid != 998 accept", fence)
        self.assertIn("counter reject", fence)  # it cannot fetch anything
        self.assertIn("ip saddr { 192.0.2.0/24 } accept", fence)
        self.assertIn("tcp dport 9444 counter drop", fence)

    def test_the_service_joins_the_groups_that_own_the_gpu(self):
        import grp
        import os

        folder = Path(tempfile.mkdtemp())
        (folder / "renderD128").touch()
        mine = grp.getgrgid(os.getgid()).gr_name
        self.assertEqual(host.gpu_groups((str(folder),)), [mine] if mine != "root" else ["render", "video"])
        self.assertEqual(host.gpu_groups(("/nonexistent",)), ["render", "video"])
        self.assertIn("SupplementaryGroups=gpu-a\n", render.unit(self.config, self.paths, ["gpu-a"]))

    def test_the_service_checks_itself_where_it_listens(self):
        """Found in the lab: bound to one address, `apply` waited on 127.0.0.1 for ever."""
        self.assertEqual(manage.local_address(self.config), "127.0.0.1")
        bound = config.parse(changed(lambda c: c["listen"].update(host="172.29.0.2")))
        self.assertEqual(manage.local_address(bound), "172.29.0.2")

    def test_the_context_of_one_request(self):
        shared = config.parse(changed(lambda c: c["models"][0]["options"].update(parallel=4)))
        self.assertEqual(manage.context_of(shared, shared.models[0]), 65536)
        unified = config.parse(changed(lambda c: c["models"][0]["options"].update({"parallel": 4, "kv-unified": True})))
        self.assertEqual(manage.context_of(unified, unified.models[0]), 262144)


class KeysTest(unittest.TestCase):
    def test_a_key_per_client_and_never_none(self):
        path = Path(tempfile.mkdtemp()) / "api-keys"
        first = keys.add(path, "opstend")
        keys.add(path, "other")
        self.assertEqual(len(first), 64)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        keys.revoke(path, "other")
        self.assertEqual(path.with_name("api-keys.plain").read_text(), first + "\n")
        with self.assertRaises(ValueError):
            keys.revoke(path, "opstend")
        with self.assertRaises(ValueError):
            keys.add(path, "opstend")


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.served = Path(tempfile.mkdtemp())
        self.content = b"model" * 1000
        (self.served / "m.gguf").write_bytes(self.content)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(self.served)))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/m.gguf"
        self.target = Path(tempfile.mkdtemp()) / "x.gguf"

    def tearDown(self):
        self.server.shutdown()

    def file(self, digest=None):
        return config.File(self.url, digest or hashlib.sha256(self.content).hexdigest(), len(self.content))

    def test_a_download_is_kept_only_if_it_matches(self):
        with self.assertRaises(RuntimeError):
            host.fetch(self.file("0" * 64), self.target)
        self.assertEqual(list(self.target.parent.iterdir()), [])
        host.fetch(self.file(), self.target)
        self.assertEqual(self.target.read_bytes(), self.content)

    def test_a_file_that_is_there_is_checked_not_trusted(self):
        self.target.write_bytes(b"x" * len(self.content))
        host.fetch(self.file(), self.target)
        self.assertEqual(self.target.read_bytes(), self.content)

    def test_an_engine_archive_cannot_write_outside(self):
        evil = io.BytesIO()
        with tarfile.open(fileobj=evil, mode="w:gz") as tar:
            info = tarfile.TarInfo("../../outside")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        (self.served / "engine.tar.gz").write_bytes(evil.getvalue())
        raw = changed(lambda c: c["engine"].update(sha256=hashlib.sha256(evil.getvalue()).hexdigest()))
        found = config.parse(raw)
        engine = type("E", (), {**found.engine.__dict__, "url": self.url.replace("m.gguf", "engine.tar.gz")})()
        cfg = type("C", (), {"engine": engine})()
        root = Path(tempfile.mkdtemp())
        with self.assertRaises(tarfile.TarError):
            host.install_engine(cfg, render.Paths(root))


class ContractTest(unittest.TestCase):
    def run_service(self, *args, path=ROOT / "examples/config.json"):
        return subprocess.run(
            [sys.executable, str(ROOT / "bin/service"), *args, "--config", str(path), "--format", "json"],
            capture_output=True,
            text=True,
        )

    def test_validate_and_plan_change_nothing(self):
        root = Path(tempfile.mkdtemp())
        for operation, result in (("validate", "valid"), ("plan", "planned")):
            done = self.run_service(operation, "--root", str(root))
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(json.loads(done.stdout)["result"], result)
        self.assertEqual(list(root.iterdir()), [])

    def test_what_does_not_apply_says_so_and_bad_input_exits_2(self):
        self.assertEqual(self.run_service("backup").returncode, 3)
        self.assertEqual(self.run_service("validate", path=Path("missing.json")).returncode, 2)
        bad = Path(tempfile.mkdtemp()) / "c.json"
        bad.write_text(json.dumps(changed(lambda c: c.update(service="other"))))
        self.assertEqual(self.run_service("validate", path=bad).returncode, 2)


if __name__ == "__main__":
    unittest.main()
