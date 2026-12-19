"""Speed profiles of a model (fast: MTP draft head, long: the whole context) and whether
a model fits the memory before anything is unloaded.
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]

from inference import profiles, table  # noqa: E402
from inference.config import Invalid  # noqa: E402

GIB = 2**30


def entry(**more):
    found = {
        "id": "m", "name": "M", "purpose": "chat", "repository": "owner/repo", "revision": "c" * 40,
        "file": "m.gguf", "size": 1000, "sha256": "a" * 64, "license": "apache-2.0", "context": 32768,
        "context_max": 1048576, "needs": {"memory_mb": 1024, "gpu": False}, "tools": True,
        "checked": "2026-12-19", "template": "chatml",
        "options": {"parallel": 1, "spec-draft-n-max": 3, "reasoning": "off"},
    }  # fmt: skip
    found.update(more)
    return found


DRAFT = {"file": "mtp.gguf", "size": 10, "sha256": "b" * 64}


class ResolveTest(unittest.TestCase):
    def test_a_model_with_a_draft_head_gets_fast_and_long(self):
        self.assertEqual(profiles.resolve(entry(draft=DRAFT)), {
            "fast": {"context": 262144, "draft": True},
            "long": {"context": 1048576, "draft": False},
        })  # fmt: skip

    def test_without_a_draft_head_only_long(self):
        self.assertEqual(profiles.resolve(entry()), {"long": {"context": 1048576, "draft": False}})

    def test_fast_never_exceeds_the_models_maximum(self):
        self.assertEqual(profiles.resolve(entry(draft=DRAFT, context=4096, context_max=8192))["fast"]["context"], 8192)

    def test_the_entrys_own_profiles_win(self):
        given = {"long": {"context": 524288, "draft": False}}
        self.assertEqual(profiles.resolve(entry(profiles=given)), given)


class ApplyTest(unittest.TestCase):
    def test_fast_keeps_the_draft_and_sets_mtp(self):
        found = entry(draft=DRAFT)
        model = profiles.apply(table.model(found), found, "fast")
        self.assertEqual(model["options"]["ctx-size"], 262144)
        self.assertEqual(model["options"]["spec-type"], "draft-mtp")
        self.assertEqual(model["options"]["spec-draft-n-max"], 3)
        self.assertIn("draft", model)

    def test_long_drops_the_draft_and_every_speculative_option(self):
        found = entry(draft=DRAFT, options={"parallel": 1, "spec-type": "draft-mtp", "spec-draft-n-max": 2})
        model = profiles.apply(table.model(found), found, "long")
        self.assertEqual(model["options"]["ctx-size"], 1048576)
        self.assertNotIn("draft", model)
        self.assertFalse([k for k in model["options"] if k.startswith("spec-")])

    def test_an_unknown_profile_is_refused(self):
        found = entry()
        with self.assertRaises(Invalid):
            profiles.apply(table.model(found), found, "fast")  # no draft head: no fast


class TableTest(unittest.TestCase):
    def check(self, **more):
        return table.check({"schema": 1, "models": [entry(**more)]})

    def test_profiles_are_checked(self):
        self.check(draft=DRAFT, profiles={"fast": {"context": 262144, "draft": True},
                                          "long": {"context": 1048576, "draft": False}})  # fmt: skip
        for wrong in ({"turbo": {"context": 4096, "draft": False}},
                      {"fast": {"context": 262144, "draft": True}},  # no draft head in the entry
                      {"long": {"context": 512, "draft": False}},
                      {"long": {"context": 2**21, "draft": False}},
                      {"long": {"context": 4096}},
                      {"long": {"context": 4096, "draft": False, "more": 1}},
                      {}):  # fmt: skip
            with self.assertRaises(Invalid, msg=wrong):
                self.check(profiles=wrong)


class FitTest(unittest.TestCase):
    def test_the_budget(self):
        self.assertIsNone(profiles.fit(10 * GIB, 64 * 1024, False, None, 0))
        self.assertIn("budget", profiles.fit(70 * GIB, 64 * 1024, False, None, 0))
        self.assertIsNone(profiles.fit(70 * GIB, None, False, None, 0))

    def test_unified_memory_keeps_twelve_gib_for_the_host(self):
        # 51 GiB available while the old model (45 GiB) is loaded; it is unloaded first.
        self.assertIsNone(profiles.fit(50 * GIB, 64 * 1024, True, 51 * GIB, 45 * GIB))
        self.assertIn("12 GiB", profiles.fit(90 * GIB, None, True, 51 * GIB, 45 * GIB))
        self.assertIsNone(profiles.fit(90 * GIB, None, False, 51 * GIB, 45 * GIB))  # not unified: budget only

    def test_mem_available(self):
        file = Path(tempfile.mkdtemp()) / "meminfo"
        file.write_text("MemTotal:       126000000 kB\nMemAvailable:    53477376 kB\n")
        self.assertEqual(profiles.mem_available(file), 53477376 * 1024)
        self.assertIsNone(profiles.mem_available(file.with_name("none")))


if __name__ == "__main__":
    unittest.main()
