"""A model handed over as a full table entry, downloaded beside the running one, and
switched to by restarting llama-server only: the old model is unloaded before the new
one loads, and a failed switch brings the previous model back.
"""

import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from inference import certs, control, profiles  # noqa: E402
from inference.render import ContainerPaths  # noqa: E402

import fake_hub  # noqa: E402
import ggufmake  # noqa: E402
import test_container  # noqa: E402

NEW = ggufmake.make("new")
MTP = ggufmake.make("mtp")
BAD = ggufmake.make("bad", extra={"fake.fails_to_load": True})
GIB = 2**30


def full(mid, content, file, draft=None, **more):
    found = {
        "id": mid, "name": mid.upper(), "purpose": "chat", "repository": "owner/repo", "revision": fake_hub.COMMIT,
        "file": file, "size": len(content), "sha256": hashlib.sha256(content).hexdigest(), "license": "apache-2.0",
        "context": 4096, "context_max": 8192, "tools": False, "template": "chatml",
        "options": {"parallel": 1, "spec-draft-n-max": 2},
    }  # fmt: skip
    if draft is not None:
        found["draft"] = {"file": "mtp.gguf", "size": len(draft), "sha256": hashlib.sha256(draft).hexdigest()}
    found.update(more)
    return found


class EntryFormTest(unittest.TestCase):
    """Refusals of the entry form, in this process, with the Hub's answers made up."""

    def setUp(self):
        top = Path(tempfile.mkdtemp())
        self.paths = ContainerPaths(top / "data", top / "engine", top / "run")
        self.paths.etc.mkdir(parents=True)
        self.paths.models.mkdir(parents=True)
        self.control = control.Control(self.paths, {}, ["a"], False, False, lambda: None, budget=8192)
        self.hub = {"new.gguf": NEW, "mtp.gguf": MTP}

        def hub_file(repository, revision, path):
            content = self.hub[path]
            return {"path": path, "lfs": {"oid": hashlib.sha256(content).hexdigest(), "size": len(content)}}

        for name, value in (("hub_file", hub_file), ("hub_commit", lambda r, v: v)):
            patcher = mock.patch.object(control.screen, name, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        started = mock.patch.object(control.threading.Thread, "start")
        self.started = started.start()
        self.addCleanup(started.stop)

    def post(self, entry):
        return self.control.add_entry({"entry": entry})

    def test_accepted_with_its_pins(self):
        status, found = self.post(full("new", NEW, "new.gguf", draft=MTP))
        self.assertEqual(status, 202, found)
        self.assertEqual(found["state"], "downloading")
        self.assertEqual(found["pinned"]["sha256"], hashlib.sha256(NEW).hexdigest())
        self.assertEqual(found["pinned"]["revision"], fake_hub.COMMIT)

    def test_a_pin_that_differs_from_the_hub_is_refused(self):
        self.hub["mtp.gguf"] = MTP + b"changed"
        status, found = self.post(full("new", NEW, "new.gguf", draft=MTP))
        self.assertEqual(status, 409, found)
        self.assertIn("mtp.gguf", found["error"])
        self.started.assert_not_called()

    def test_a_branch_instead_of_a_commit_is_refused(self):
        self.assertEqual(self.post(full("new", NEW, "new.gguf", revision="main"))[0], 400)

    def test_an_entry_that_breaks_the_schema_is_refused(self):
        self.assertEqual(self.post({**full("new", NEW, "new.gguf"), "unknown": 1})[0], 400)
        self.assertEqual(self.control.add_entry({"entry": "x"})[0], 400)

    def test_not_enough_disk(self):
        with mock.patch.object(control.shutil, "disk_usage", return_value=mock.Mock(free=len(NEW) + len(MTP))):
            status, found = self.post(full("new", NEW, "new.gguf", draft=MTP))
        self.assertEqual(status, 507, found)  # the files and 5 % more
        self.assertIn("5 %", found["error"])

    def test_a_model_that_fits_no_profile(self):
        status, found = self.post(full("new", NEW, "new.gguf", needs={"memory_mb": 9000, "gpu": False}))
        self.assertEqual(status, 422, found)
        self.assertIn("budget", found["error"])

    def test_the_same_entry_as_the_table_is_downloaded_a_different_one_refused(self):
        given = full("new", NEW, "new.gguf", checked="2026-12-19", needs={"memory_mb": 1024, "gpu": False})
        self.control.table["new"] = given
        self.control.base.add("new")
        self.assertEqual(self.post(given)[0], 202)
        other = {**given, "sha256": hashlib.sha256(b"other").hexdigest()}
        self.assertEqual(self.post(other)[0], 409)  # other files under the same id

    def on_disk(self, *contents):
        for content in contents:
            self.paths.model_file(hashlib.sha256(content).hexdigest()).write_bytes(content)

    def test_new_options_for_the_same_files_replace_the_entry_without_a_download(self):
        given = full("new", NEW, "new.gguf", draft=MTP, checked="2026-12-19", needs={"memory_mb": 1024, "gpu": False})
        self.control.table["new"] = given
        self.control.base.add("new")
        self.on_disk(NEW, MTP)
        changed = {**given, "options": {**given["options"], "ctx-checkpoints": 8, "cache-ram": 4096}}
        with mock.patch.object(control.screen, "hub_commit") as hub:
            status, found = self.post(changed)
        self.assertEqual(status, 200, found)
        self.assertEqual(found, {"id": "new", "state": "updated", "entry_sha256": control.entry_digest(changed)})
        hub.assert_not_called()
        self.started.assert_not_called()  # nothing downloaded
        self.assertEqual(self.control.table["new"]["options"]["ctx-checkpoints"], 8)
        self.assertEqual(control.custom(self.paths)["new"]["options"]["cache-ram"], 4096)
        listed = {m["id"]: m for m in self.control.models()["models"]}
        self.assertTrue(listed["new"]["downloaded"])
        self.assertEqual(listed["new"]["entry_sha256"], control.entry_digest(changed))

    def test_an_update_of_the_active_entry_restarts_nothing_and_shows_it_differs(self):
        given = full("new", NEW, "new.gguf", checked="2026-12-19", needs={"memory_mb": 1024, "gpu": False})
        changed_calls, switched = [], []
        self.control.changed = lambda: changed_calls.append(1)
        self.control.switch = lambda *a: switched.append(a) or (200, {})
        self.control.table["new"] = given
        self.on_disk(NEW)
        control.write_active(self.paths, {"id": "new", "profile": "long"})
        control.write_running(self.paths, {"new": control.entry_digest(given)})
        self.assertEqual(self.control.models()["active"],
                         {"id": "new", "profile": "long", "entry_sha256": control.entry_digest(given), "entry_changed": False})
        changed = {**given, "options": {**given["options"], "ctx-checkpoints": 8}}
        self.assertEqual(self.post(changed)[0], 200)
        self.assertEqual((changed_calls, switched), ([], []))  # takes effect at the next /active
        active = self.control.models()["active"]
        self.assertEqual((active["entry_sha256"], active["entry_changed"]), (control.entry_digest(given), True))

    def test_an_update_with_options_the_engine_refuses(self):
        given = full("new", NEW, "new.gguf", checked="2026-12-19", needs={"memory_mb": 1024, "gpu": False})
        self.control.table["new"] = given
        self.on_disk(NEW)
        status, found = self.post({**given, "options": {**given["options"], "model": "/etc/passwd"}})
        self.assertEqual(status, 400, found)
        self.assertEqual(self.control.table["new"], given)
        self.assertNotIn("new", control.custom(self.paths))

    def test_the_digest_ignores_checked_needs_note_and_key_order(self):
        entry = {"id": "x", "options": {"b": 1, "a": "ü"}, "checked": {"download": "2026-12-21"}, "needs": {}, "note": "n"}
        same = {"options": {"a": "ü", "b": 1}, "id": "x"}
        self.assertEqual(control.entry_digest(entry), control.entry_digest(same))
        # the test vector of docs/interfaces.md
        self.assertEqual(control.entry_digest(same), "75396ce02f0280f1afe8aff01a0713471f57006ae9cb802e444e3e6db8957d66")


class SmallContextTest(unittest.TestCase):
    """INFERENCE_CONTEXT of a big engine (262,144) and a held entry that takes at most 32,768."""

    def setUp(self):
        top = Path(tempfile.mkdtemp())
        self.paths = ContainerPaths(top / "data", top / "engine", top / "run")
        self.paths.etc.mkdir(parents=True)
        self.paths.models.mkdir(parents=True)
        self.small = full("small", NEW, "new.gguf", checked="2026-12-23", needs={"memory_mb": 1024, "gpu": False},
                          context=32768, context_max=32768,
                          profiles={"fast": {"context": 32768, "draft": False}, "long": {"context": 32768, "draft": False}})
        self.paths.model_file(hashlib.sha256(NEW).hexdigest()).write_bytes(NEW)
        self.control = control.Control(self.paths, {"small": self.small}, [], False, False, lambda: None,
                                       configuration=lambda entry: control.table.model(entry, False, 262144))

    def test_a_held_entry_is_checked_with_its_profiles_not_the_engine_context(self):
        with mock.patch.object(control.artifacts, "admit"):
            self.control._download("small", self.small, offer=False)
        self.assertEqual(self.control.downloads["small"]["state"], "done", self.control.downloads["small"])
        self.assertIn("small", control.read_held(self.paths))
        listed = {m["id"]: m for m in self.control.models()["models"]}["small"]
        self.assertIsNone(listed["configuration_error"])
        self.assertEqual(listed["context"], 32768)

    def test_an_offered_entry_still_needs_the_engine_context(self):
        with mock.patch.object(control.artifacts, "admit"):
            self.control._download("small", self.small, offer=True)
        self.assertEqual(self.control.downloads["small"]["state"], "failed")
        self.assertIn("262144", self.control.downloads["small"]["error"])


class SharedFileTest(unittest.TestCase):
    def test_deleting_one_of_two_entries_keeps_their_shared_file(self):
        top = Path(tempfile.mkdtemp())
        paths = ContainerPaths(top / "data", top / "engine", top / "run")
        paths.etc.mkdir(parents=True)
        paths.models.mkdir(parents=True)
        one = full("one", NEW, "new.gguf", checked="2026-12-19", needs={"memory_mb": 1024, "gpu": False})
        two = {**one, "id": "two", "draft": {"file": "mtp.gguf", "size": len(MTP), "sha256": hashlib.sha256(MTP).hexdigest()}}
        for content in (NEW, MTP):
            paths.model_file(hashlib.sha256(content).hexdigest()).write_bytes(content)
        own = control.Control(paths, {"one": one, "two": two}, [], False, False, lambda: None)
        control.write_active(paths, {"id": "a", "profile": "long"})
        control.write_held(paths, ["one", "two"])
        self.assertEqual(own.remove("two")[0], 200)
        own.remove_unused(mock.Mock(models=[]))
        self.assertTrue(paths.model_file(hashlib.sha256(NEW).hexdigest()).exists())  # still one's
        self.assertFalse(paths.model_file(hashlib.sha256(MTP).hexdigest()).exists())
        self.assertEqual(control.read_held(paths), ["one"])


class SwapTest(test_container.Running):
    """Process 1 with its control API, a made-up Hub and the stand-in llama-server."""

    setUp = test_container.ControlTest.setUp
    control = test_container.ControlTest.control
    wait_for = test_container.ControlTest.wait_for

    def start_hub(self, **more):
        store = certs.Store(self.top / "hub-tls")
        certs.ensure(store, ["127.0.0.1"])
        self.hub = fake_hub.Hub(store.cert, store.key, {"owner/repo/new.gguf": NEW, "owner/repo/mtp.gguf": MTP,
                                                        "owner/repo/bad.gguf": BAD})  # fmt: skip
        self.addCleanup(self.hub.close)
        self.hub_env = {"INFERENCE_HUB": self.hub.url, "SSL_CERT_FILE": str(store.ca), "NO_PROXY": "127.0.0.1", **more}
        self.start(**self.hub_env)

    def downloaded(self, mid):
        end = time.monotonic() + 30
        while time.monotonic() < end:
            listed = {m["id"]: m for m in self.control("GET")[1]["models"]}
            if mid in listed and listed[mid]["downloaded"] and listed[mid].get("download", {}).get("state") != "downloading":
                return listed[mid]
            if listed.get(mid, {}).get("download", {}).get("state") == "failed":
                self.fail(listed[mid]["download"])
            time.sleep(0.2)
        self.fail(f"{mid} was not downloaded")

    def presets(self):
        return {m["id"]: m["preset"] for m in self.call("/v1/models")["data"]}

    def test_add_without_restart_then_switch_fast_long_and_back(self):
        self.start_hub()
        before = self.status()
        status, found = self.control("POST", body={"entry": full("new", NEW, "new.gguf", draft=MTP)})
        self.assertEqual(status, 202, found)
        listed = self.downloaded("new")
        self.assertEqual(self.served(), ["a"])  # adding restarted nothing
        self.assertEqual(self.status(), before)
        self.assertEqual(set(listed["profiles"]), {"fast", "long"})
        self.assertTrue(listed["profiles"]["fast"]["fits"])
        self.assertEqual(listed["profiles"]["fast"]["context"], 8192)
        self.assertIsNone(self.control("GET")[1]["active"])

        status, found = self.control("POST", "/control/v1/active", {"id": "new", "profile": "fast"})
        self.assertEqual(status, 200, found)
        self.assertEqual((found["id"], found["profile"]), ("new", "fast"))
        self.assertIsInstance(found["loaded_s"], float)
        self.assertEqual(self.served(), ["new"])  # only the active model
        preset = self.presets()["new"]
        self.assertEqual((preset["spec-type"], preset["spec-draft-n-max"], preset["ctx-size"]), ("draft-mtp", "2", "8192"))
        self.assertTrue(preset["model-draft"].endswith(hashlib.sha256(MTP).hexdigest() + ".gguf"))
        self.assertEqual(preset["load-on-startup"], "true")
        self.assertEqual(json.loads((self.state / "active.json").read_text()), {"id": "new", "profile": "fast"})
        active = self.control("GET")[1]["active"]
        self.assertEqual((active["id"], active["profile"], active["entry_changed"]), ("new", "fast", False))
        self.assertEqual(active["entry_sha256"], self.downloaded("new")["entry_sha256"])

        status, found = self.control("POST", "/control/v1/active", {"id": "new", "profile": "long"})
        self.assertEqual(status, 200, found)
        preset = self.presets()["new"]
        self.assertNotIn("model-draft", preset)
        self.assertFalse([k for k in preset if k.startswith("spec-")])

        # The container starts again with the active model, not INFERENCE_MODELS.
        self.stop()
        self.start(**self.hub_env)
        self.assertEqual(self.served(), ["new"])
        self.assertEqual(self.control("DELETE", "/control/v1/models/new")[0], 409)  # active

        # Back to the previous one: its files were kept.
        status, found = self.control("POST", "/control/v1/active", {"id": "a", "profile": "long"})
        self.assertEqual(status, 200, found)
        self.assertEqual(self.served(), ["a"])
        status, found = self.control("DELETE", "/control/v1/models/new")
        self.assertEqual(status, 200, found)
        gone = [self.top / "data/models" / (hashlib.sha256(c).hexdigest() + ".gguf") for c in (NEW, MTP)]
        end = time.monotonic() + 10
        while any(p.exists() for p in gone) and time.monotonic() < end:
            time.sleep(0.1)
        self.assertFalse([p for p in gone if p.exists()])
        self.assertEqual(self.served(), ["a"])

    def test_new_options_reach_the_engine_at_the_next_active_and_not_before(self):
        self.start_hub()
        entry = full("new", NEW, "new.gguf", draft=MTP)
        self.assertEqual(self.control("POST", body={"entry": entry})[0], 202)
        self.downloaded("new")
        self.assertEqual(self.control("POST", "/control/v1/active", {"id": "new", "profile": "fast"})[0], 200)
        changed = {**entry, "options": {**entry["options"], "ctx-checkpoints": 8}}
        status, found = self.control("POST", body={"entry": changed})
        self.assertEqual((status, found["state"]), (200, "updated"), found)
        self.assertNotIn("ctx-checkpoints", self.presets()["new"])  # nothing restarted
        self.assertTrue(self.control("GET")[1]["active"]["entry_changed"])
        self.assertEqual(self.control("POST", "/control/v1/active", {"id": "new", "profile": "fast"})[0], 200)
        self.assertEqual(self.presets()["new"]["ctx-checkpoints"], "8")
        active = self.control("GET")[1]["active"]
        self.assertEqual((active["entry_changed"], active["entry_sha256"]), (False, found["entry_sha256"]))

    def test_prune_keeps_the_previous_and_the_held_models(self):
        self.start_hub(INFERENCE_PRUNE="1")
        self.control("POST", body={"entry": full("new", NEW, "new.gguf", draft=MTP)})
        self.downloaded("new")
        self.assertEqual(self.control("POST", "/control/v1/active", {"id": "new", "profile": "fast"})[0], 200)
        self.stop()
        self.start(**self.hub_env)
        kept = {p.name for p in (self.top / "data/models").glob("*.gguf")}
        for content in (test_container.GOOD_A, NEW, MTP):
            self.assertIn(hashlib.sha256(content).hexdigest() + ".gguf", kept)

    def test_a_profile_switch_with_prune_downloads_and_deletes_nothing(self):
        """fast -> long -> fast: the draft head of the active entry stays on disk although
        long does not use it, and nothing is fetched again."""
        self.start_hub(INFERENCE_PRUNE="1")
        self.control("POST", body={"entry": full("new", NEW, "new.gguf", draft=MTP)})
        self.downloaded("new")
        draft = self.top / "data/models" / (hashlib.sha256(MTP).hexdigest() + ".gguf")
        fetched = len(self.hub.downloads("mtp.gguf")) + len(self.hub.downloads("new.gguf"))
        for profile in ("fast", "long", "fast", "long"):
            status, found = self.control("POST", "/control/v1/active", {"id": "new", "profile": profile})
            self.assertEqual(status, 200, (profile, found))
            self.assertTrue(draft.exists(), profile)
        self.stop()  # and a container start in long, also with prune
        self.start(**self.hub_env)  # hub_env carries INFERENCE_PRUNE=1
        self.assertTrue(draft.exists())
        self.assertEqual(self.control("POST", "/control/v1/active", {"id": "new", "profile": "fast"})[0], 200)
        self.assertEqual(len(self.hub.downloads("mtp.gguf")) + len(self.hub.downloads("new.gguf")), fetched)

    def test_the_active_entry_again_fetches_only_a_missing_file_and_unloads_nothing(self):
        self.start_hub()
        entry = full("new", NEW, "new.gguf", draft=MTP)
        self.control("POST", body={"entry": entry})
        self.downloaded("new")
        self.assertEqual(self.control("POST", "/control/v1/active", {"id": "new", "profile": "long"})[0], 200)
        draft = self.top / "data/models" / (hashlib.sha256(MTP).hexdigest() + ".gguf")
        draft.unlink()  # as an older engine's prune did
        status, found = self.control("GET")
        self.assertEqual(status, 200)
        main_fetched = len(self.hub.downloads("new.gguf"))
        before = self.status()
        status, found = self.control("POST", body={"entry": entry})
        self.assertEqual(status, 202, found)
        self.downloaded("new")
        self.assertTrue(draft.exists())
        self.assertEqual(len(self.hub.downloads("new.gguf")), main_fetched)  # only the missing file
        self.assertEqual(self.status(), before)  # nothing restarted, the model kept answering
        self.assertEqual(self.served(), ["new"])
        self.assertNotIn("new", json.loads((self.state / "held.json").read_text()))  # active, not held
        self.assertEqual(self.control("POST", "/control/v1/active", {"id": "new", "profile": "fast"})[0], 200)
        # Other pins under the same id: refused.
        self.assertEqual(self.control("POST", body={"entry": {**entry, "sha256": "f" * 64}})[0], 409)

    def test_a_failed_switch_brings_the_previous_model_back(self):
        self.start_hub(INFERENCE_GO_BACK="0")
        self.control("POST", body={"entry": full("bad", BAD, "bad.gguf")})
        self.downloaded("bad")
        status, found = self.control("POST", "/control/v1/active", {"id": "bad", "profile": "long"})
        self.assertEqual(status, 502, found)
        self.assertEqual((found["stage"], found["restored"]), ("answer", True))
        self.assertEqual(self.served(), ["a"])
        self.assertIsNone(self.process.poll())  # the container still runs
        self.assertFalse((self.state / "active.json").exists())

    def test_refusals_before_anything_is_unloaded(self):
        self.start_hub()
        cases = [({"id": "nothing", "profile": "long"}, 404), ({"id": "a", "profile": "turbo"}, 400),
                 ({"id": "b", "profile": "fast"}, 400), ({"id": "missing", "profile": "long"}, 409),
                 ({"id": "huge", "profile": "long"}, 422), ({}, 400)]  # fmt: skip
        for body, wanted in cases:
            status, found = self.control("POST", "/control/v1/active", body)
            self.assertEqual(status, wanted, (body, found))
            if wanted == 422:
                self.assertEqual(found["stage"], "fit")
        self.assertEqual(self.served(), ["a"])
        self.assertEqual(self.control("POST", "/control/v1/active", {"id": "a"}, key="wrong" * 10)[0], 401)


class FitInListTest(unittest.TestCase):
    def test_unified_memory_counts_what_the_active_model_gives_back(self):
        self.assertIsNone(profiles.fit(50 * GIB, 65536, True, 51 * GIB, 45 * GIB))


if __name__ == "__main__":
    unittest.main()
