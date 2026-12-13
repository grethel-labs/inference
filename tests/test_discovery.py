"""Approved repository discovery over loopback HTTPS without downloading weights."""

from __future__ import annotations

import hashlib
import json
import os
import ssl
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

import fake_hub

from inference import certs, control, discovery, malware, screen
from inference.config import Invalid
from inference.render import ContainerPaths


class Discovery(unittest.TestCase):
    def test_only_approved_references_are_queried_by_the_control_api(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            store = certs.Store(Path(folder))
            certs.ensure(store, ["127.0.0.1"])
            hub = fake_hub.Hub(store.cert, store.key, {
                "owner/model/weights-00001-of-00002.gguf": b"shard 1",
                "owner/model/weights-00002-of-00002.gguf": b"shard 2",
                "owner/model/engram/table.gguf_file": b"embedding table",
                "owner/model/pytorch_model.bin": b"ignored",
            })
            try:
                env = {"SSL_CERT_FILE": str(store.ca), "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
                approved = discovery.sources(["owner/model@stable"])
                root = Path(folder)
                paths = ContainerPaths(root / "state", root / "engine", root / "run")
                engine = control.Control(paths, {}, [], False, False, lambda: None, hub_catalog=approved)
                own = engine.discovery
                with patch.dict(os.environ, env), patch.object(screen, "HUB", hub.url):
                    own.refresh()
                    key = "a" * 40
                    with control.ControlServer(("127.0.0.1", 0), engine, key, store.cert, store.key) as server:
                        control.start(server)
                        try:
                            url = f"https://127.0.0.1:{server.server_address[1]}/control/v1/models"
                            request = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
                            context = ssl.create_default_context(cafile=str(store.ca))
                            with urllib.request.urlopen(request, context=context, timeout=5) as response:
                                data = json.load(response)
                        finally:
                            server.shutdown()
                        later = discovery.time.monotonic() + discovery.POLL_SECONDS + 1
                        with patch.object(screen, "HUB", "https://127.0.0.1:1"), patch.object(
                            discovery.time, "monotonic", return_value=later,
                        ):
                            own.refresh()
                        stale = own.listed()[0]
                    self.assertEqual(data["models"], [])
                    listing = data["discovery"][0]
                    self.assertEqual(listing["revision"], fake_hub.COMMIT)
                    self.assertEqual(listing["license"], "apache-2.0")
                    self.assertEqual(listing["requirements"]["architecture"], "qwen2")
                    self.assertFalse(listing["installable"])
                    self.assertEqual(len(listing["artifacts"]), 3)
                    self.assertEqual(listing["artifacts"][-1]["sha256"], hashlib.sha256(b"embedding table").hexdigest())
                    self.assertEqual(listing["artifacts"][-1]["malware_scan"]["state"], "scanner_disabled")
                    self.assertEqual(hub.seen, [("GET", "/api/models/owner/model/revision/stable?blobs=true", None)])
                    self.assertEqual((stale["state"], stale["checked_at"]), ("stale", listing["checked_at"]))
                    self.assertEqual(stale["artifacts"], listing["artifacts"])
            finally:
                hub.close()

    def test_unapproved_or_ambiguous_names_are_invalid(self) -> None:
        for entry in ("https://example.com/owner/model", "../model", "owner/model@tag@extra", "name"):
            with self.assertRaises(Invalid):
                discovery.sources([entry])

    def test_over_limit_artifacts_show_incomplete_coverage(self) -> None:
        approved = discovery.sources(["owner/model"])
        with tempfile.TemporaryDirectory() as folder:
            own = discovery.Catalog(approved, malware.Scanner(Path(folder)))
            provider = {"revision": fake_hub.COMMIT, "artifacts": [{"size_bytes": malware.MAX_FILE + 1}]}
            with patch.dict(discovery.PROVIDERS, {"huggingface": lambda _: provider}):
                own.refresh()
            candidate = own.listed()[0]
            self.assertFalse(candidate["installable"])
            self.assertEqual(candidate["artifacts"][0]["malware_scan"],
                             {"state": "incomplete_coverage", "scanner": "ClamAV"})


class Refresh(unittest.TestCase):
    def test_explicit_refresh_ignores_the_schedule_but_not_more_than_every_30_seconds(self) -> None:
        approved = discovery.sources(["owner/model"])
        calls: list[int] = []

        def provider(_: discovery.Source) -> dict[str, object]:
            calls.append(1)
            return {"revision": "a" * 40, "artifacts": []}

        with tempfile.TemporaryDirectory() as folder:
            own = discovery.Catalog(approved, malware.Scanner(Path(folder)))
            with patch.dict(discovery.PROVIDERS, {"huggingface": provider}):
                own.refresh()
                own.refresh()
                self.assertEqual(len(calls), 1)  # not due yet
                own.refresh(force=True)
                self.assertEqual(len(calls), 1)  # forced too soon after the last read
                own._last[approved[0]] -= discovery.FORCE_SECONDS + 1
                own.refresh(force=True)
                self.assertEqual(len(calls), 2)
