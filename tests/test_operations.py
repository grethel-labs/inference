"""Certificates, keys, backup, upgrade and the files `apply` writes: everything that can
be checked without a network, systemd or a model.
"""

import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from argparse import Namespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from inference import backup, certs, config, host, keys, manage, render, table  # noqa: E402

import ggufmake  # noqa: E402

EXAMPLE = json.loads((ROOT / "examples/config.json").read_text())
MODEL = ggufmake.make("tiny")


def small(**change):
    """A configuration whose one model is a file of 64 bytes."""
    raw = json.loads(json.dumps(EXAMPLE))
    raw["models"] = [
        {
            "id": "tiny",
            "license": "apache-2.0",
            "template": "chatml",
            "default": True,
            "tools": False,
            "model": {
                "url": "https://models.invalid/tiny.gguf",
                "sha256": hashlib.sha256(MODEL).hexdigest(),
                "size": len(MODEL),
            },
        }
    ]
    raw.update(change)
    return raw


def text_of(cert: Path) -> str:
    return subprocess.run(
        ["openssl", "x509", "-in", str(cert), "-noout", "-text"], check=True, capture_output=True, text=True
    ).stdout


class CertificateTest(unittest.TestCase):
    def setUp(self):
        self.store = certs.Store(Path(tempfile.mkdtemp()))
        self.names = ["192.0.2.10", "models.example.org", "localhost", "127.0.0.1"]

    def test_an_authority_signs_the_server_certificate(self):
        self.assertEqual(certs.ensure(self.store, self.names), ["authority", "certificate"])
        self.assertTrue(certs.signed_by(self.store.cert, self.store.ca))
        shown = text_of(self.store.cert)
        for needed in ("IP Address:192.0.2.10", "DNS:models.example.org", "CA:FALSE", "TLS Web Server Authentication"):
            self.assertIn(needed, shown)
        self.assertIn("CA:TRUE", text_of(self.store.ca))
        for private in (self.store.ca_key, self.store.key):
            self.assertEqual(private.stat().st_mode & 0o777, 0o600)
        self.assertGreater(certs.days_left(self.store.cert), certs.SERVER_DAYS - 2)
        self.assertGreater(certs.days_left(self.store.ca), certs.CA_DAYS - 2)
        self.assertEqual(certs.ensure(self.store, self.names), [])  # nothing to do the second time

    def test_renewal_keeps_the_authority_so_clients_keep_working(self):
        certs.ensure(self.store, self.names)
        authority, first = self.store.ca.read_bytes(), self.store.cert.read_bytes()
        certs.issue(self.store, certs.san(self.names), days=certs.RENEW_BEFORE_DAYS - 10)  # close to its end
        self.assertEqual(certs.ensure(self.store, self.names), ["certificate"])
        self.assertEqual(self.store.ca.read_bytes(), authority)
        self.assertNotEqual(self.store.cert.read_bytes(), first)
        self.assertTrue(certs.signed_by(self.store.cert, self.store.ca))
        self.assertGreater(certs.days_left(self.store.cert), certs.RENEW_BEFORE_DAYS)
        # Not due: nothing happens. Asked for: a new certificate, the same authority.
        self.assertEqual(certs.ensure(self.store, self.names), [])
        self.assertEqual(certs.ensure(self.store, self.names, renew=True), ["certificate"])
        self.assertEqual(self.store.ca.read_bytes(), authority)

    def test_other_names_give_a_new_certificate_from_the_same_authority(self):
        certs.ensure(self.store, self.names)
        authority = self.store.ca.read_bytes()
        self.assertEqual(certs.ensure(self.store, [*self.names, "198.51.100.7"]), ["certificate"])
        self.assertEqual(self.store.ca.read_bytes(), authority)
        self.assertIn("198.51.100.7", text_of(self.store.cert))

    def _self_signed(self, days):
        """What versions before the authority made."""
        self.store.folder.mkdir(parents=True, exist_ok=True)
        wanted = certs.san(self.names)
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
             "-days", str(days), "-subj", "/CN=inference", "-addext", f"subjectAltName={wanted}",
             "-addext", "basicConstraints=critical,CA:FALSE", "-addext", "extendedKeyUsage=serverAuth",
             "-keyout", str(self.store.key), "-out", str(self.store.cert)],
            check=True, capture_output=True,
        )  # fmt: skip
        self.store.names.write_text(wanted)

    def test_an_earlier_self_signed_certificate_is_kept_while_it_is_good(self):
        self._self_signed(825)
        before = self.store.cert.read_bytes()
        self.assertEqual(certs.ensure(self.store, self.names), [])
        self.assertEqual(self.store.cert.read_bytes(), before)
        self.assertEqual(self.store.trust(), self.store.cert)
        self.assertEqual(certs.describe(self.store)["kind"], "self-signed")

    def test_an_earlier_self_signed_certificate_moves_to_the_authority_when_due(self):
        self._self_signed(20)
        self.assertEqual(certs.ensure(self.store, self.names), ["authority", "certificate"])
        self.assertEqual(self.store.trust(), self.store.ca)
        self.assertTrue(certs.signed_by(self.store.cert, self.store.ca))

    def test_a_new_authority_replaces_everything(self):
        certs.ensure(self.store, self.names)
        authority = self.store.ca.read_bytes()
        self.assertEqual(certs.new_authority(self.store, self.names), ["authority", "certificate"])
        self.assertNotEqual(self.store.ca.read_bytes(), authority)
        self.assertTrue(certs.signed_by(self.store.cert, self.store.ca))

    def test_what_is_shown(self):
        certs.ensure(self.store, self.names)
        shown = certs.describe(self.store)
        self.assertEqual(shown["kind"], "authority")
        self.assertNotIn("warning", shown)
        soon = time.time() + (certs.CA_DAYS - 100) * certs.DAY
        self.assertIn("warning", certs.describe(self.store, now=soon))


class GivenKeyTest(unittest.TestCase):
    def test_a_key_from_an_orchestrator(self):
        path = Path(tempfile.mkdtemp()) / "api-keys"
        keys.add(path, keys.OWN)
        given = "a" * 48
        self.assertTrue(keys.put(path, "opstend", given))
        self.assertFalse(keys.put(path, "opstend", given))  # the same again changes nothing
        self.assertIn(given, keys.plain(path).read_text().split())
        self.assertTrue(keys.put(path, "opstend", "b" * 48))  # a new secret replaces the old one
        self.assertNotIn(given, keys.plain(path).read_text())
        for name, key in (("opstend", "short"), ("opstend", "has space" * 5), ("opstend", "x\ny" * 20),
                          (keys.OWN, "c" * 48), ("Bad Name", "c" * 48), ("other", "b" * 48)):
            with self.assertRaises(ValueError, msg=(name, key)):
                keys.put(path, name, key)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp()) / "etc"
        certs.ensure(certs.Store(self.folder), ["localhost"])
        keys.add(self.folder / "api-keys", keys.OWN)
        self.key = keys.add(self.folder / "api-keys", "opstend")

    def test_keys_and_certificates_come_back(self):
        target = Path(tempfile.mkdtemp()) / "backup.tar.gz"
        held = backup.save_to(self.folder, target)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(held), ["api-keys", "ca.crt", "ca.key", "tls.crt", "tls.key", "tls.names"])
        fresh = Path(tempfile.mkdtemp()) / "etc"
        with target.open("rb") as source:
            backup.restore(source, fresh)
        for name in held:
            self.assertEqual((fresh / name).read_bytes(), (self.folder / name).read_bytes(), name)
        self.assertEqual(keys.read(fresh / "api-keys")["opstend"], self.key)
        self.assertIn(self.key, (fresh / "api-keys.plain").read_text())
        for private in ("api-keys", "api-keys.plain", "ca.key", "tls.key"):
            self.assertEqual((fresh / private).stat().st_mode & 0o777, 0o600, private)
        self.assertTrue(certs.signed_by(fresh / "tls.crt", fresh / "ca.crt"))

    def test_models_are_not_in_it(self):
        (self.folder / "models.ini").write_text("x")
        out = io.BytesIO()
        backup.save(self.folder, out)
        out.seek(0)
        with tarfile.open(fileobj=out) as tar:
            self.assertNotIn("models.ini", tar.getnames())

    def _archive(self, members):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as tar:
            for info, content in members:
                tar.addfile(info, io.BytesIO(content) if content is not None else None)
        out.seek(0)
        return out

    def test_a_foreign_archive_changes_nothing(self):
        outside = tarfile.TarInfo("../outside")
        outside.size = 1
        link = tarfile.TarInfo("api-keys")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        lonely = tarfile.TarInfo("tls.crt")
        lonely.size = 1
        keyfile = tarfile.TarInfo("api-keys")
        keyfile.size = 4
        for members in ([(outside, b"x")], [(link, None)], [(keyfile, b"a b\n"), (lonely, b"x")], []):
            before = {p.name: p.read_bytes() for p in self.folder.iterdir()}
            with self.assertRaises((ValueError, tarfile.TarError)):
                backup.restore(self._archive(members), self.folder)
            self.assertEqual({p.name: p.read_bytes() for p in self.folder.iterdir()}, before)
        with self.assertRaises(tarfile.TarError):
            backup.restore(io.BytesIO(b"not an archive"), self.folder)


class UpgradeTest(unittest.TestCase):
    """The decision; the real switch is tried on a machine with systemd in CI."""

    def setUp(self):
        self.old = config.parse(small())
        self.new = config.parse(small(models_max=2))
        self.applied = []

    def apply(self, cfg):
        self.applied.append(cfg)
        return {"result": "applied", "changed": ["models"]}

    def test_a_healthy_upgrade_stays(self):
        done = manage.switch(self.old, self.new, self.apply, lambda c: {"result": "healthy"})
        self.assertEqual(done["result"], "upgraded")
        self.assertEqual(self.applied, [self.new])

    def test_an_unhealthy_upgrade_goes_back(self):
        def health(cfg):
            return {"result": "healthy"} if cfg is self.old else {"result": "unhealthy", "reason": "no answer"}

        done = manage.switch(self.old, self.new, self.apply, health)
        self.assertEqual((done["result"], done["reason"], done["running_healthy"]), ("rolled_back", "no answer", True))
        self.assertEqual(self.applied, [self.new, self.old])

    def test_a_failing_apply_goes_back(self):
        def apply(cfg):
            self.applied.append(cfg)
            if cfg is self.new:
                raise RuntimeError("the service failed")
            return {"result": "applied", "changed": []}

        done = manage.switch(self.old, self.new, apply, lambda c: {"result": "healthy"})
        self.assertEqual(done["result"], "rolled_back")
        self.assertEqual(self.applied, [self.new, self.old])

    def test_nothing_to_go_back_to_is_said(self):
        with self.assertRaises(RuntimeError):
            manage.switch(None, self.new, self.apply, lambda c: {"result": "healthy"})
        self.assertEqual(self.applied, [])


class ApplyFilesTest(unittest.TestCase):
    """`apply --root` writes every file without touching the machine. The engine and the
    model are put there first, so nothing is downloaded.
    """

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.paths = render.Paths(self.root)
        self.config = config.parse(small())
        engine = host.engine_folder(self.config, self.paths)
        engine.mkdir(parents=True)
        (engine / "llama-server").write_text("#!/bin/sh\n")
        self.paths.models.mkdir(parents=True)
        self.paths.model_file(self.config.models[0].model.sha256).write_bytes(MODEL)
        self.args = Namespace(root=str(self.root), prune=True)

    def test_everything_is_written_and_a_second_run_changes_nothing(self):
        done = manage.apply(self.config, self.args)
        self.assertEqual(done["result"], "written")
        for wanted in ("engine", "authority", "certificate", "keys", "models", "service", "fence", "renewal timer"):
            self.assertIn(wanted, done["changed"])
        self.assertEqual(manage.apply(self.config, self.args)["changed"], [])
        # The timer runs the installed copy against the configuration that was applied.
        unit = self.paths.renew_unit.read_text()
        self.assertIn(f"{self.paths.tool}/bin/service certificate --renew-if-due --config {self.paths.applied}", unit)
        self.assertIn("OnCalendar=daily", self.paths.renew_timer.read_text())
        again = subprocess.run(
            [sys.executable, str(self.paths.tool / "bin/service"), "validate", "--config", str(self.paths.applied),
             "--format", "json"], capture_output=True, text=True,
        )  # fmt: skip
        self.assertEqual(json.loads(again.stdout)["result"], "valid", again.stderr)
        self.assertEqual(manage.previous(self.paths).canonical(), self.config.canonical())
        self.assertEqual(self.paths.keys.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.paths.tls.ca_key.stat().st_mode & 0o777, 0o600)

    def test_what_a_client_gets_is_the_authority(self):
        manage.apply(self.config, self.args)
        found = manage.connection(self.config, self.paths, "opstend", "k")
        self.assertEqual(found["ca_pem"], self.paths.tls.ca.read_text())
        self.assertEqual(found["url"], "https://192.0.2.10:9444/v1")
        before = found["ca_pem"]
        host.certificate(self.config, self.paths, renew=True)
        self.assertEqual(manage.connection(self.config, self.paths, "opstend", "k")["ca_pem"], before)

    def test_prune_removes_only_what_is_not_named(self):
        manage.apply(self.config, self.args)
        old_model = self.paths.models / ("0" * 64 + ".gguf")
        old_model.write_bytes(b"x")
        (self.paths.models / ("0" * 64 + ".gguf.verified")).touch()
        old_engine = self.paths.engines / "b1-cpu-x64-000000000000"
        old_engine.mkdir()
        removed = manage.prune(self.config, self.paths)
        self.assertEqual(sorted(removed), sorted([old_model.name, old_model.name + ".verified", old_engine.name]))
        self.assertTrue(self.paths.model_file(self.config.models[0].model.sha256).exists())
        self.assertTrue((host.engine_folder(self.config, self.paths) / "llama-server").exists())

    def test_the_model_processes_answer_only_the_service(self):
        fence = render.fence(self.config, 998)
        self.assertIn("meta skuid { 0, 998 } tcp flags & (syn | ack) == syn ct mark set", fence)
        self.assertIn("meta skuid 998 tcp sport != 9444 tcp flags & (syn | ack) == (syn | ack) ct mark != ", fence)
        self.assertLess(fence.index("reject with tcp reset"), fence.index("meta skuid != 998 accept"))


class TableTest(unittest.TestCase):
    def setUp(self):
        self.raw = json.loads(table.TABLE.read_text())
        self.table = table.check(self.raw)

    def test_every_entry_is_pinned_and_becomes_a_valid_model(self):
        for entry in self.table.values():
            model = table.model(entry, default=True)
            self.assertRegex(model["model"]["url"], r"^https://huggingface\.co/[^/]+/[^/]+/resolve/[0-9a-f]{40}/")
            found = config.parse(small(models=[model]))
            self.assertEqual(manage.context_of(found, found.models[0]), entry["context"])
            self.assertTrue(entry["license"])
            self.assertRegex(entry["checked"]["download"], r"^\d{4}-\d{2}-\d{2}$")

    def test_the_example_uses_the_table_s_files(self):
        """One source of checksums: what the example names is what the table names."""
        entry = self.table["qwen3.6-35b-a3b"]
        example = EXAMPLE["models"][0]
        self.assertEqual(table.model(entry)["model"], example["model"])

    def test_a_context_outside_the_model_is_refused(self):
        entry = self.table["qwen3-0.6b"]
        self.assertEqual(table.model(entry, context=2048)["options"]["ctx-size"], 2048)
        with self.assertRaises(config.Invalid):
            table.model(entry, context=entry["context_max"] + 1)

    def test_mistakes_in_the_table_are_refused(self):
        def changed(change):
            raw = json.loads(json.dumps(self.raw))
            change(raw["models"][0])
            return raw

        for change in (
            lambda e: e.update(revision="main"),
            lambda e: e.update(sha256="abc"),
            lambda e: e.pop("license"),
            lambda e: e.update(extra=1),
            lambda e: e.update(options={"host": "0.0.0.0"}),
            lambda e: e.update(context=e["context_max"] + 1),
            lambda e: e.update(id=self.raw["models"][1]["id"]),
        ):
            with self.assertRaises(config.Invalid):
                table.check(changed(change))


if __name__ == "__main__":
    unittest.main()
