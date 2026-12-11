from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import ggufmake

from inference import artifacts, config, container, gguf, memory, render, screen, table

ROOT = Path(__file__).resolve().parents[1]


class Artifacts(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.paths = render.Paths(Path(temp.name))
        self.paths.models.mkdir(parents=True)
        self.screen = screen.Screen(self.paths.models)
        self.raw = json.loads((ROOT / "examples/config.json").read_text())
        self.model = {
            "id": "split", "template": "qwen3", "license": "apache-2.0",
            "model": self.put("model-00001-of-00002.gguf", "main", "token_embd.weight",
                              {"split.count": 2, "split.no": 0, "split.tensors.count": 2}),
            "artifacts": [],
        }
        self.raw["models"] = [self.model]

    def put(self, name: str, label: str, tensor: str, extra: dict | None = None) -> dict:
        data = ggufmake.make(label, template=None, tensors=((32, 2),), names=[tensor], extra=extra)
        sha = hashlib.sha256(data).hexdigest()
        self.paths.model_file(sha).write_bytes(data)
        return {"repository": "test/model", "revision": "a" * 40, "file": name, "sha256": sha, "size": len(data)}

    def test_numbered_shards_are_linked_from_the_verified_store(self) -> None:
        part = self.put("model-00002-of-00002.gguf", "shard", "blk.0.weight",
                        {"split.count": 2, "split.no": 1, "split.tensors.count": 2})
        self.model["artifacts"] = [{"type": "shard", "required": True, **part}]
        found = config.parse(self.raw)
        artifacts.prepare(found, self.paths, self.screen)
        link = artifacts.model_path(found.models[0], self.paths)
        self.assertEqual(link.with_name(part["file"]).resolve(), self.paths.model_file(part["sha256"]).resolve())
        self.assertIn(f"model = {link}", render.presets(found, self.paths))
        # A later startup refuses a replaced file instead of trusting an old record.
        self.paths.model_file(part["sha256"]).write_bytes(b"\0" * part["size"])
        with self.assertRaisesRegex(screen.Refused, "no GGUF magic"):
            artifacts.prepare(found, self.paths, self.screen)

    def test_external_ple_can_replace_one_numbered_shard(self) -> None:
        part = self.put("table.gguf_file", "table", gguf.PLE_TENSOR)
        self.model["artifacts"] = [{"type": "ple", "required": True, "quantization": "F32", **part}]
        self.model["embedding_table"] = {"placement": "cpu", "load_mode": "mmap", "lazy_mode": "on"}
        found = config.parse(self.raw)
        _, estimated = artifacts.prepare(found, self.paths, self.screen)
        lines = render.presets(found, self.paths)
        self.assertIn(f"shard = {self.paths.model_file(part['sha256'])}", lines)
        self.assertIn("load-mode = mmap", lines)
        self.assertIn("lazy-mode = on", lines)
        self.assertIn("override-tensor = ^per_layer_token_embd[.]weight$=CPU", lines)
        self.assertEqual(estimated["split"]["embedding_table_bytes"], part["size"])
        self.assertEqual(estimated["split"]["lazy_embedding_bytes"], part["size"])
        self.model["artifacts"][0]["quantization"] = "Q8_0"
        with self.assertRaisesRegex(screen.Refused, "declared embedding quantization"):
            artifacts.prepare(config.parse(self.raw), self.paths, self.screen)

    def test_undeclared_numbered_shards_and_unmanaged_paths_are_refused(self) -> None:
        with self.assertRaisesRegex(screen.Refused, "numbered GGUF set is incomplete"):
            artifacts.prepare(config.parse(self.raw), self.paths, self.screen)
        for option in ("shard", "ple", "load-mode", "lazy-mode", "override-tensor"):
            self.model["options"] = {option: "/etc/passwd"}
            with self.assertRaisesRegex(config.Invalid, "not a tuning option"):
                config.parse(self.raw)

    def test_optional_artifact_is_inactive_and_a_required_one_cannot_be_disabled(self) -> None:
        part = self.put("table.gguf_file", "table", gguf.PLE_TENSOR)
        artifact = {"type": "ple", "required": False, **part}
        self.model["artifacts"] = [artifact]
        self.assertEqual(len(config.parse(self.raw).models[0].files()), 1)
        artifact["enabled"] = False
        artifact["required"] = True
        with self.assertRaisesRegex(config.Invalid, "cannot be disabled"):
            config.parse(self.raw)


    def test_budget_rejects_an_unlimited_prompt_cache_before_fetch(self) -> None:
        self.raw["memory_budget_mib"] = 65536
        self.model["options"] = {"cache-ram": -1}
        with self.assertRaisesRegex(config.Invalid, "unlimited prompt cache"):
            config.parse(self.raw)
        self.model["options"] = {"cache-ram": 0}
        self.assertIn("MemoryMax=65536M", render.unit(config.parse(self.raw), self.paths))


class Estimation(unittest.TestCase):
    def test_qwen4_catalog_context_and_embedding_quantization(self) -> None:
        models = table.load()
        given = container.settings({
            "INFERENCE_CONTEXT": "1048576", "INFERENCE_PARALLEL": "4", "INFERENCE_CACHE_TYPE": "q8_0",
            "INFERENCE_UNIFIED_MEMORY": "1", "INFERENCE_MEMORY_BUDGET_MIB": "65536",
        })
        def estimate(mid: str) -> dict:
            entry = models[mid]
            selected = config.parse_model(container.selected_model(given, entry))
            return memory.estimate(selected, "vulkan", given.unified_memory, {}, profile=entry["memory_profile"])

        iq4, q8 = estimate("qwen4-35b-a3b"), estimate("qwen4-35b-a3b-q8-ple")
        self.assertEqual(q8["primary_weights_bytes"], iq4["primary_weights_bytes"])
        self.assertEqual(q8["kv_cache_bytes"], iq4["kv_cache_bytes"])
        self.assertGreater(q8["embedding_table_bytes"], iq4["embedding_table_bytes"])
        self.assertEqual(iq4["estimated_shared_physical_bytes"], iq4["estimated_total_bytes"])
        self.assertLess(iq4["estimated_total_bytes"], 64 * 2**30)


if __name__ == "__main__":
    unittest.main()
