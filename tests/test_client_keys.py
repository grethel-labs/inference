"""Client keys: one key per client of the gateway, made and switched off while it runs.

The gateway has the shared client key (`GATEWAY_API_KEY`, the setting `api_key`), which
stays. Beside it every client can have a key of its own, made through the management API
(or the commands `gateway client-key-add` and `client-key-revoke`, which the OpsTend
adapters offer as actions): named, kept only as a hash, compared in constant time,
revoked at once, and good for the model API only. Real HTTPS on loopback and the
stand-ins of tests/fake_gateway; no network, no engine, no account.
"""

import hashlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FAKES = ROOT / "tests" / "fake_gateway"
sys.path[:0] = [str(ROOT), str(FAKES), str(ROOT / "tests")]

import servers  # noqa: E402
from gateway import cli, clients, settings  # noqa: E402
from gateway.server import Gateway  # noqa: E402
from test_gateway import ADMIN, KEY, SECRET, Running, tls  # noqa: E402

# What OpsTend accepts as the first line of the action's output (OpsTend's `uses.TOKEN`).
OPSTEND_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{24,512}")


class ClientCase(unittest.TestCase):
    """A gateway with an engine stand-in (so that there is a model to ask) and Codex."""

    env: dict[str, str] = {}

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        store = tls(Path(self.tmp.name))
        self.engine = servers.Fake(servers.Engine, store.cert, store.key)
        self.addCleanup(self.engine.close)
        self.b = Running(GATEWAY_ENGINE_URL=f"https://localhost:{self.engine.port}",
                         GATEWAY_ENGINE_CONTROL_PORT=str(self.engine.port),
                         GATEWAY_ENGINE_KEY=servers.Engine.KEY, GATEWAY_BACKENDS="codex", **self.env)
        self.addCleanup(self.b.close)

    def make(self, name: str, **more: object) -> str:
        status, found = self.b.admin("POST", "/clients", {"name": name, **more})
        self.assertEqual(status, 200, found)
        return str(found["key"])

    def models(self, key: str, query: str = "") -> int:
        return self.b.call("GET", "/v1/models" + query, key=key)[0]

    def hashed(self, key: str) -> bytes:
        """What the gateway keeps of a key: a salted PBKDF2 hash, the salt from its own secret."""
        return self.b.gateway.clients.digest(key.encode())

    def chat_with(self, key: str, model: str) -> tuple[int, dict]:
        return self.b.call("POST", "/v1/chat/completions", key=key,
                           body={"model": model, "messages": [{"role": "user", "content": "Hi"}]})

    def logged(self, run) -> str:  # type: ignore[no-untyped-def]
        """What the gateway wrote to its log while `run` made its requests."""
        err = io.StringIO()
        with redirect_stderr(err):
            run()
        return err.getvalue()


class Making(ClientCase):
    def test_a_key_is_made_once_for_a_name(self) -> None:
        status, found = self.b.admin("POST", "/clients", {"name": "billing-1"})
        self.assertEqual(status, 200, found)
        self.assertEqual({k: found[k] for k in ("name", "scope")}, {"name": "billing-1", "scope": "cloud"})
        key = found["key"]
        self.assertTrue(OPSTEND_TOKEN.fullmatch(key), "OpsTend must be able to take it from the first line")
        self.assertGreaterEqual(len(key), 40)
        self.assertNotEqual(key, self.make("billing-2"))
        listed = self.b.admin("GET", "/clients")[1]
        self.assertEqual([c["name"] for c in listed["clients"]], ["billing-1", "billing-2"])
        self.assertEqual(set(listed["clients"][0]),
                         {"name", "scope", "created", "alias", "expires", "tokens", "tokens_used", "expired"})
        for text in (json.dumps(listed), json.dumps(self.b.admin("GET", "/status")[1]),
                     json.dumps(self.b.admin("GET", "/errors")[1])):
            self.assertNotIn(key, text)
            self.assertNotIn(self.hashed(key).hex(), text)
            self.assertNotIn(hashlib.sha256(key.encode()).hexdigest(), text)

    def test_the_key_opens_the_model_api(self) -> None:
        key = self.make("app")
        self.assertEqual(self.models(key), 200)
        status, found = self.b.call("POST", "/v1/chat/completions", key=key,
                                    body={"model": "local:qwen3-0.6b", "messages": [{"role": "user", "content": "Hi"}]})
        self.assertEqual((status, found["choices"][0]["message"]["content"]), (200, "local qwen3-0.6b"))
        # The engine's own key is not the client's: the client's key never goes upstream.
        for seen in self.engine.seen:
            self.assertNotIn(key, json.dumps(seen))
        self.assertEqual(self.b.call("GET", "/models", key=key)[0], 200)  # the address without /v1

    def test_the_shared_key_stays_and_is_not_a_client(self) -> None:
        self.make("app")
        self.assertEqual(self.models(KEY), 200)
        self.assertEqual([c["name"] for c in self.b.admin("GET", "/clients")[1]["clients"]], ["app"])

    def test_a_name_is_taken_once(self) -> None:
        first = self.make("app")
        status, found = self.b.admin("POST", "/clients", {"name": "app"})
        self.assertEqual((status, found["error"]["code"]), (409, "client_exists"))
        self.assertNotIn('"key"', json.dumps(found))
        self.assertEqual(self.models(first), 200, "the refused request did not touch the first key")

    def test_names_and_scopes_are_checked_without_echoing_them(self) -> None:
        for name in ("", "UPPER", "-lead", "a_b", "a.b", "a b", "x" * 64, "../x", "a/b", 7, None, ["a"]):
            status, found = self.b.admin("POST", "/clients", {"name": name})
            self.assertEqual((status, found["error"]["code"]), (400, "invalid_name"), repr(name))
            if isinstance(name, str) and name:
                self.assertNotIn(name, json.dumps(found))
        self.assertEqual(self.b.admin("POST", "/clients", {})[1]["error"]["code"], "invalid_name")
        for scope in ("everything", "", 3):
            status, found = self.b.admin("POST", "/clients", {"name": "ok", "scope": scope})
            self.assertEqual((status, found["error"]["code"]), (400, "invalid_scope"), scope)
        self.assertEqual(self.b.admin("GET", "/clients")[1], {"clients": []})
        self.assertEqual(self.b.admin("DELETE", "/clients/UPPER")[1]["error"]["code"], "invalid_name")
        made = self.make("real")
        self.assertEqual(self.b.admin("DELETE", "/clients/" + made)[1]["error"]["code"], "invalid_name")
        self.assertEqual(self.b.admin("DELETE", "/clients/real")[0], 200)

    def test_the_number_of_clients_is_limited(self) -> None:
        with mock.patch.object(clients, "MAX", 2):
            self.make("a")
            self.make("b")
            status, found = self.b.admin("POST", "/clients", {"name": "c"})
            self.assertEqual((status, found["error"]["code"]), (400, "too_many_clients"))
            self.b.admin("DELETE", "/clients/a")
            self.make("c")


class Revoking(ClientCase):
    def test_a_revoked_key_is_refused_on_the_next_request(self) -> None:
        key = self.make("app")
        self.assertEqual(self.models(key), 200)
        status, found = self.b.admin("DELETE", "/clients/app")
        self.assertEqual((status, found), (200, {"name": "app", "revoked": True}))
        self.assertEqual(self.models(key), 401)  # no restart, no waiting
        self.assertEqual(self.b.admin("GET", "/clients")[1], {"clients": []})

    def test_revoking_again_is_not_an_error(self) -> None:
        self.make("app")
        self.b.admin("DELETE", "/clients/app")
        self.assertEqual(self.b.admin("DELETE", "/clients/app"), (200, {"name": "app", "revoked": False}))
        self.assertEqual(self.b.admin("DELETE", "/clients/never-made"), (200, {"name": "never-made", "revoked": False}))

    def test_the_name_can_be_used_again_with_a_new_key(self) -> None:
        old = self.make("app")
        self.b.admin("DELETE", "/clients/app")
        new = self.make("app")
        self.assertNotEqual(old, new)
        self.assertEqual((self.models(old), self.models(new)), (401, 200))

    def test_a_revoked_key_stays_revoked_after_a_restart(self) -> None:
        kept, gone = self.make("kept"), self.make("gone")
        self.b.admin("DELETE", "/clients/gone")
        again = Gateway(self.b.s)  # the same data folder, as after a restart
        self.assertEqual(sorted(c["name"] for c in again.clients.describe()["clients"]), ["kept"])
        self.assertIsNotNone(again.clients.identify(kept.encode()))
        self.assertIsNone(again.clients.identify(gone.encode()))

    def test_in_flight_calls_of_other_clients_are_not_disturbed(self) -> None:
        one, two = self.make("one"), self.make("two")
        found: list[int] = []

        def ask() -> None:
            for _ in range(10):
                found.append(self.models(two))

        thread = threading.Thread(target=ask)
        thread.start()
        self.b.admin("DELETE", "/clients/one")
        thread.join()
        self.assertEqual(set(found), {200})
        self.assertEqual((self.models(one), self.models(two)), (401, 200))


class Independence(ClientCase):
    def test_two_clients_do_not_depend_on_each_other(self) -> None:
        one, two = self.make("one"), self.make("two")
        self.assertNotEqual(one, two)
        self.assertEqual((self.models(one), self.models(two), self.models(KEY)), (200, 200, 200))
        self.b.admin("DELETE", "/clients/one")
        self.assertEqual((self.models(one), self.models(two), self.models(KEY)), (401, 200, 200))
        self.b.admin("DELETE", "/clients/two")
        self.assertEqual((self.models(two), self.models(KEY)), (401, 200))

    def test_one_key_does_not_name_another_client(self) -> None:
        one = self.make("one")
        self.make("two")
        # A client may not list, make or switch off anything: not its own key either.
        for method, path, body in (("GET", "/admin/v1/clients", None), ("POST", "/admin/v1/clients", {"name": "x"}),
                                   ("DELETE", "/admin/v1/clients/two", None), ("DELETE", "/admin/v1/clients/one", None)):
            status, found = self.b.call(method, path, body, key=one)
            self.assertEqual((status, found["error"]["code"]), (401, "invalid_admin_password"), (method, path))
        self.assertEqual(sorted(c["name"] for c in self.b.admin("GET", "/clients")[1]["clients"]), ["one", "two"])

    def test_the_log_names_the_client_never_the_key(self) -> None:
        one = self.make("one")
        text = self.logged(lambda: (self.models(one), self.models(KEY)))
        lines = [line for line in text.splitlines() if "GET /v1/models" in line]
        self.assertEqual(len(lines), 2, text)
        self.assertIn("client=one", lines[0])
        self.assertNotIn("client=", lines[1])  # the shared key is no named client


class Refusing(ClientCase):
    def test_nothing_tells_a_wrong_key_from_a_revoked_one(self) -> None:
        good, other = self.make("app"), self.make("other")
        self.b.admin("DELETE", "/clients/other")
        wrong = (None, "", "gwk_", good[:-1], good + "x", good.upper(), "x" * 47, other, "Bearer " + good,
                 self.hashed(good).hex(), hashlib.sha256(good.encode()).hexdigest(), ADMIN)
        answers = set()
        for key in wrong:
            for method, path, body in (("GET", "/v1/models", None), ("POST", "/v1/chat/completions", {})):
                status, raw, headers = self.b.raw(method, path, body, key=key)
                self.assertEqual(status, 401, (path, key))
                answers.add((raw, headers.get("www-authenticate")))
                for secret in (good, other):
                    self.assertNotIn(secret.encode(), raw)
        # The same words for every wrong key, on every route, whatever was sent.
        self.assertEqual(len(answers), 1, answers)
        error = json.loads(next(iter(answers))[0])["error"]
        self.assertEqual((error["code"], error["type"]), ("invalid_api_key", "authentication_error"))

    def test_a_key_in_another_form_is_no_key(self) -> None:
        key = self.make("app")
        for headers in ({"authorization": key}, {"authorization": "Basic " + key}, {"authorization": f"Bearer  {key} x"},
                        {"x-api-key": key}, {"authorization": f"Token {key}"}):
            status, _, _ = self.b.raw("GET", "/v1/models", key=None, headers=headers)
            self.assertEqual(status, 401, headers)
        status, _, _ = self.b.raw("GET", "/v1/models?api_key=" + key, key=None)
        self.assertEqual(status, 401)

    def test_a_key_that_is_not_text_is_refused_not_a_failure(self) -> None:
        status, raw, _ = self.b.raw("GET", "/v1/models", key=None, headers={"authorization": "Bearer \xe9\xff"})
        self.assertEqual(status, 401, raw)

    def test_no_key_in_the_log_nor_in_the_errors(self) -> None:
        key = self.make("app")
        wrong = key[:-1] + ("A" if key[-1] != "A" else "B")

        def traffic() -> None:
            self.models(key)
            self.models(wrong)
            self.b.call("POST", "/v1/chat/completions", {"model": "nowhere:x", "messages": [{"role": "user", "content": "x"}]},
                        key=key)
            self.b.call("POST", "/v1/chat/completions", {"model": "local:qwen3-0.6b"}, key=key)  # no messages
            self.b.raw("POST", "/v1/chat/completions", None, key=key, headers={"content-length": "x"})
            self.b.call("GET", "/admin/v1/status", key=key)
            self.b.admin("DELETE", "/clients/app")
            self.models(key)

        text = self.logged(traffic)
        errors = json.dumps(self.b.admin("GET", "/errors")[1])
        for secret in (key, wrong, self.hashed(key).hex(), hashlib.sha256(key.encode()).hexdigest()):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, errors)
        self.assertIn("GET /v1/models 401", text)

    def test_a_failure_inside_does_not_show_the_key_either(self) -> None:
        key = self.make("app")
        with mock.patch.object(Gateway, "models", side_effect=RuntimeError("boom")):
            err = io.StringIO()
            with redirect_stderr(err):
                status, raw, _ = self.b.raw("GET", "/v1/models", key=key)
        self.assertEqual(status, 500)
        self.assertNotIn(key.encode(), raw)
        self.assertNotIn(key, err.getvalue())


class Comparing(ClientCase):
    def test_every_stored_key_is_compared_in_constant_time_without_stopping_early(self) -> None:
        keys = [self.make(f"c{n}") for n in range(4)]
        calls: list[tuple[bytes, bytes]] = []
        real = clients.hmac.compare_digest

        def spy(a: bytes, b: bytes) -> bool:
            calls.append((bytes(a), bytes(b)))
            return real(a, b)

        with mock.patch.object(clients.hmac, "compare_digest", spy):
            for presented in (keys[0], keys[3], "gwk_" + "z" * 43, ""):
                calls.clear()
                found = self.b.gateway.clients.identify(presented.encode())
                self.assertEqual(found is not None, presented in keys, presented)
                # One comparison per stored key whatever the answer is (and the shared key's),
                # so that the time says nothing about which key matched or how far it got.
                self.assertEqual(len(calls), 4 + 1, presented)
                for a, b in calls:
                    self.assertEqual(len(a), len(b), "digests of one length: the length of a guess shows nothing")

    def test_the_comparison_is_of_hashes_and_never_of_the_key_itself(self) -> None:
        key = self.make("app")
        calls: list[bytes] = []
        real = clients.hmac.compare_digest
        with mock.patch.object(clients.hmac, "compare_digest", lambda a, b: (calls.extend([bytes(a), bytes(b)]), real(a, b))[1]):
            self.b.gateway.clients.identify(key.encode())
        self.assertIn(self.hashed(key), calls)
        self.assertNotIn(key.encode(), calls)
        self.assertNotIn(KEY.encode(), calls)  # the shared key is compared as a hash too


class Keeping(ClientCase):
    def test_only_a_hash_is_kept_in_a_file_for_the_gateway_s_user(self) -> None:
        key = self.make("app")
        path = self.b.s.state / "clients.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        text = path.read_text()
        self.assertNotIn(key, text)
        self.assertNotIn(key[4:], text)
        self.assertIn(self.hashed(key).hex(), text)
        # A salted slow hash: the file with a plain SHA-256 guess does not even test a guess.
        self.assertNotIn(hashlib.sha256(key.encode()).hexdigest(), text)
        self.assertEqual(list(json.loads(text)["clients"]), ["app"])
        self.assertEqual(sorted(p.name for p in path.parent.glob(".*.part")), [], "no half-written file stays")

    def test_the_keys_survive_a_restart(self) -> None:
        key = self.make("app")
        again = Gateway(self.b.s)
        self.assertEqual(again.clients.identify(key.encode()).name, "app")  # type: ignore[union-attr]
        self.assertIsNone(again.clients.identify(key[:-1].encode()))

    def test_the_file_alone_opens_nothing(self) -> None:
        """Another secret, as with a copy of the volume: no key matches, and the list says why."""
        key = self.make("app")
        other = Gateway(settings.load({**self.b.env, "GATEWAY_SECRET_KEY": "t" * 40}))
        self.assertIsNone(other.clients.identify(key.encode()))
        found = other.clients.describe()
        self.assertEqual([c["name"] for c in found["clients"]], ["app"])
        self.assertIn("GATEWAY_SECRET_KEY", found["error"])
        self.assertNotIn("error", self.b.gateway.clients.describe())
        # The first change drops the keys that cannot match any more, and nothing else is lost.
        self.assertEqual(other.clients.revoke("nobody"), {"name": "nobody", "revoked": False})
        fresh = other.clients.add({"name": "new"})["key"]
        self.assertEqual([c["name"] for c in other.clients.describe()["clients"]], ["new"])
        self.assertNotIn("error", other.clients.describe())
        self.assertEqual(other.clients.identify(fresh.encode()).name, "new")  # type: ignore[union-attr]

    def test_the_hash_is_slow_and_salted_by_the_secret(self) -> None:
        key = self.make("app")
        self.assertEqual(self.hashed(key), hashlib.pbkdf2_hmac("sha256", key.encode(), clients.pepper(SECRET), clients.ROUNDS))
        self.assertGreaterEqual(clients.ROUNDS, 10_000)
        self.assertNotEqual(clients.pepper(SECRET), SECRET.encode())

    def test_a_file_that_cannot_be_read_is_not_taken_for_no_keys(self) -> None:
        self.make("app")
        (self.b.s.state / "clients.json").write_text("{not json")
        with self.assertRaisesRegex(Exception, "clients.json"):
            Gateway(self.b.s)

    def test_a_key_is_not_given_to_anything_it_calls(self) -> None:
        """A client's key goes nowhere: not to the engine, not into a tool's environment."""
        key = self.make("app")
        self.b.admin("POST", "/subscriptions/codex/sign-in")
        (self.b.s.home("codex") / "approve").touch()
        self.wait_for_sign_in()
        status, found = self.chat_with(key, "codex:default")
        self.assertEqual(status, 200, found)
        ran = json.loads((self.b.s.home("codex") / "last-exec.json").read_text())
        self.assertNotIn(key, json.dumps(ran))
        self.assertNotIn(KEY, json.dumps(ran["env"]))

    def wait_for_sign_in(self) -> None:
        import time

        end = time.monotonic() + 20
        while time.monotonic() < end:
            found = self.b.admin("GET", "/subscriptions")[1]["subscriptions"]
            if next(s for s in found if s["name"] == "codex")["signed_in"]:
                return
            time.sleep(0.1)
        self.fail("waited in vain")


class Rights(ClientCase):
    """A client key opens the model API and nothing else."""

    def test_no_management_route_opens_for_a_client_key(self) -> None:
        key = self.make("app")
        document = json.loads((ROOT / "gateway" / "openapi.json").read_text())
        public = {("GET", "/health"), ("GET", "/admin/v1/openapi.json"), ("POST", "/admin/v1/session"),
                  ("DELETE", "/admin/v1/session")}  # fmt: skip
        seen = 0
        for template, operations in document["paths"].items():
            if not template.startswith("/admin/"):
                continue
            path = (template.replace("{id}", "local%3Ax").replace("{backend}", "codex").replace("{name}", "app"))
            for method in (m.upper() for m in operations if m in ("get", "post", "delete")):
                if (method, template) in public:
                    continue
                for how in ("bearer", "cookie"):
                    headers = {"cookie": f"gw_session={key}", "x-gateway-ui": "1"} if how == "cookie" else None
                    status, found = self.b.call(method, path, {} if method == "POST" else None,
                                                key=key if how == "bearer" else None, headers=headers)
                    self.assertEqual((status, found["error"]["code"]), (401, "invalid_admin_password"),
                                     (method, template, how))
                seen += 1
        self.assertGreater(seen, 15)
        self.assertEqual(self.b.admin("GET", "/clients")[0], 200)  # and the admin password still does

    def test_a_client_key_does_not_sign_in_to_the_page(self) -> None:
        key = self.make("app")
        status, found = self.b.call("POST", "/admin/v1/session", {"password": key}, key=None)
        self.assertEqual((status, found["error"]["code"]), (401, "invalid_admin_password"))

    def test_the_admin_password_does_not_open_the_model_api(self) -> None:
        self.make("app")
        self.assertEqual(self.models(ADMIN), 401)

    def test_nothing_else_is_under_the_client_api(self) -> None:
        key = self.make("app")
        for path in ("/v1/clients", "/v1/admin", "/v1/subscriptions", "/v1/connections", "/v1/../admin/v1/status"):
            status, found = self.b.call("GET", path, key=key)
            self.assertIn(status, (401, 404), path)
            if status == 404:
                self.assertEqual(found["error"]["code"], "not_found")

    def test_the_models_listed_hold_no_credentials(self) -> None:
        key = self.make("app")
        text = json.dumps(self.b.call("GET", "/v1/models?scope=cloud", key=key)[1])
        for secret in (servers.Engine.KEY, ADMIN, KEY, "auth.json", "access_token", "refresh_token"):
            self.assertNotIn(secret, text)


class Scopes(ClientCase):
    env = {"GATEWAY_KEY_SCOPE": "subscription"}

    def test_a_client_may_be_kept_to_this_machine(self) -> None:
        local = self.make("local-only", scope="local")
        wide = self.make("wide")
        self.assertEqual(self.b.admin("GET", "/clients")[1]["clients"][0]["scope"], "local")
        self.assertEqual(self.b.call("GET", "/v1/models?scope=cloud", key=local)[1]["scope"], "local")
        self.assertEqual(self.b.call("GET", "/v1/models?scope=cloud", key=wide)[1]["scope"], "subscription")
        status, found = self.chat_with(local, "codex:default")
        self.assertEqual((status, found["error"]["code"]), (403, "model_not_allowed"))
        self.assertEqual(self.chat_with(local, "local:qwen3-0.6b")[0], 200)

    def test_no_client_goes_farther_than_the_gateway_allows(self) -> None:
        status, found = self.b.admin("POST", "/clients", {"name": "greedy", "scope": "cloud"})
        self.assertEqual((status, found["error"]["code"]), (400, "invalid_scope"))
        self.assertIn("GATEWAY_KEY_SCOPE", found["error"]["message"])
        self.assertEqual(self.b.admin("GET", "/clients")[1], {"clients": []})

    def test_the_default_is_what_the_gateway_allows_every_client(self) -> None:
        self.make("app")
        self.assertEqual(self.b.admin("GET", "/clients")[1]["clients"][0]["scope"], "subscription")


class CommandCase(ClientCase):
    """The commands run beside the server with the admin password, as the actions do."""

    def setUp(self) -> None:
        super().setUp()
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update({k: v for k, v in self.b.env.items() if k.startswith("GATEWAY_")})
        os.environ["GATEWAY_CONTROL_HOST"] = "127.0.0.1"

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class Commands(CommandCase):
    """`gateway client-key-add NAME`, `client-key-revoke NAME`, `client-keys`: the actions
    of the OpsTend adapters."""

    def test_add_prints_the_key_on_the_first_line_and_nothing_else(self) -> None:
        code, out, err = self.run_cli("client-key-add", "billing-1")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.count("\n"), 1)
        key = out.splitlines()[0]
        self.assertTrue(OPSTEND_TOKEN.fullmatch(key), "OpsTend's check of the first line")
        self.assertNotIn(key, err)
        self.assertEqual(self.models(key), 200)
        self.assertEqual([c["name"] for c in self.b.admin("GET", "/clients")[1]["clients"]], ["billing-1"])

    def test_revoke_switches_off_that_key_and_no_other(self) -> None:
        one = self.run_cli("client-key-add", "one")[1].strip()
        two = self.run_cli("client-key-add", "two")[1].strip()
        code, out, err = self.run_cli("client-key-revoke", "one")
        self.assertEqual((code, json.loads(out)), (0, {"name": "one", "revoked": True}), err)
        self.assertEqual((self.models(one), self.models(two)), (401, 200))
        for key in (one, two):
            self.assertNotIn(key, out + err)

    def test_revoking_again_or_an_unknown_name_is_not_an_error(self) -> None:
        self.run_cli("client-key-add", "one")
        self.run_cli("client-key-revoke", "one")
        for name in ("one", "never-made"):
            code, out, err = self.run_cli("client-key-revoke", name)
            self.assertEqual((code, json.loads(out)["revoked"]), (0, False), err)

    def test_the_list_has_names_and_no_keys(self) -> None:
        key = self.run_cli("client-key-add", "one")[1].strip()
        code, out, _ = self.run_cli("client-keys")
        self.assertEqual(code, 0)
        found = json.loads(out)
        self.assertEqual([c["name"] for c in found["clients"]], ["one"])
        self.assertNotIn(key, out)

    def test_a_scope_can_be_asked_for(self) -> None:
        code, out, err = self.run_cli("client-key-add", "small", "--scope", "local")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.b.admin("GET", "/clients")[1]["clients"][0]["scope"], "local")
        self.assertEqual(self.run_cli("client-key-add", "x", "--scope", "everywhere")[0], 2)

    def test_the_scope_may_come_before_the_name_with_or_without_the_separator(self) -> None:
        """How OpsTend builds the command: the action's command, `--scope S`, the name last."""
        for n, (argv, scope) in enumerate((
            (("--scope", "local", "app"), "local"),
            (("--scope", "local", "--", "app"), "local"),
            (("--scope=subscription", "--", "app"), "subscription"),
            (("app", "--scope", "local"), "local"),
            (("--", "app"), "cloud"),  # no --scope: the gateway's key_scope, as before
            (("app",), "cloud"),
        )):
            name = f"app{n}"
            argv = tuple(name if a == "app" else a for a in argv)
            code, out, err = self.run_cli("client-key-add", *argv)
            self.assertEqual(code, 0, (argv, err))
            self.assertEqual(out.count("\n"), 1, argv)
            self.assertTrue(OPSTEND_TOKEN.fullmatch(out.splitlines()[0]), argv)
            made = {c["name"]: c["scope"] for c in self.b.admin("GET", "/clients")[1]["clients"]}
            self.assertEqual(made[name], scope, argv)

    def test_a_scope_that_is_none_of_the_three_is_refused_and_nothing_is_made(self) -> None:
        for value in ("everywhere", "", "LOCAL", "Local", "local,cloud", "cloud ", " local", "all", "0"):
            code, out, err = self.run_cli("client-key-add", "--scope", value, "app")
            self.assertEqual(code, 2, repr(value))
            self.assertEqual(json.loads(out)["result"], "invalid_config", repr(value))
            self.assertNotRegex(out.splitlines()[0], OPSTEND_TOKEN)
        code, out, _ = self.run_cli("client-key-revoke", "--scope", "local", "app")  # only the adding has a scope
        self.assertEqual((code, json.loads(out)["result"]), (2, "invalid_config"))
        self.assertEqual(self.b.admin("GET", "/clients")[1], {"clients": []})

    def test_a_key_kept_to_this_machine_is_refused_a_cloud_model(self) -> None:
        store = tls(Path(self.tmp.name) / "provider")
        provider = servers.Fake(servers.Provider, store.cert, store.key)
        self.addCleanup(provider.close)
        status, found = self.b.admin("POST", "/connections", {
            "id": "anthropic", "kind": "anthropic", "base_url": f"https://127.0.0.1:{provider.port}",
            "api_key": servers.PROVIDER_KEY, "ca_pem": store.ca.read_text()})
        self.assertEqual(status, 200, found)
        local = self.run_cli("client-key-add", "--scope", "local", "small")[1].strip()
        wide = self.run_cli("client-key-add", "--scope", "cloud", "wide")[1].strip()
        status, found = self.chat_with(local, "anthropic:claude-test-1")
        self.assertEqual((status, found["error"]["code"]), (403, "model_not_allowed"))
        self.assertEqual(self.chat_with(local, "codex:default")[1]["error"]["code"], "model_not_allowed")
        self.assertEqual(self.chat_with(local, "local:qwen3-0.6b")[0], 200)
        self.assertEqual(self.chat_with(wide, "anthropic:claude-test-1")[0], 200)
        asked = [r for r in provider.seen if r["path"].startswith("/v1/messages")]
        self.assertEqual(len(asked), 1, "the refused request never went upstream")
        self.assertEqual(self.b.call("GET", "/v1/models?scope=cloud", key=local)[1]["scope"], "local")

    def test_a_failure_prints_no_key_line(self) -> None:
        self.run_cli("client-key-add", "one")
        code, out, err = self.run_cli("client-key-add", "one")  # taken
        self.assertEqual(code, 1)
        self.assertFalse(OPSTEND_TOKEN.fullmatch(out.splitlines()[0]), "the first line is not taken for a key")
        self.assertEqual(json.loads(out)["result"], "failed")
        self.assertIn("one", err)

    def test_a_name_that_is_no_name_is_refused_before_anything_is_asked(self) -> None:
        for argv in (("client-key-add",), ("client-key-add", "UPPER"), ("client-key-add", "a b"),
                     ("client-key-add", "x" * 64), ("client-key-revoke",), ("client-key-revoke", "../x")):
            code, out, err = self.run_cli(*argv)
            self.assertEqual(code, 2, argv)
            self.assertEqual(json.loads(out)["result"], "invalid_config", argv)
            self.assertNotRegex(out.splitlines()[0], OPSTEND_TOKEN, argv)
        with self.assertRaises(SystemExit):  # never read as an option; argparse refuses
            self.run_cli("client-key-add", "-x")
        self.assertEqual(self.b.admin("GET", "/clients")[1], {"clients": []})

    def test_no_secret_in_what_a_failing_action_says(self) -> None:
        os.environ["GATEWAY_ADMIN_PASSWORD"] = "w" * 40  # not the server's
        code, out, err = self.run_cli("client-key-add", "one")
        self.assertEqual(code, 1)
        for text in (out, err):
            for secret in (KEY, ADMIN, "w" * 40):
                self.assertNotIn(secret, text)
        self.assertEqual(self.b.admin("GET", "/clients")[1], {"clients": []})


class LimitedCommands(CommandCase):
    """A gateway that keeps every key to this machine (GATEWAY_KEY_SCOPE=local)."""

    env = {"GATEWAY_KEY_SCOPE": "local"}

    def test_no_key_goes_above_the_gateway_s_limit(self) -> None:
        for value in ("subscription", "cloud"):
            code, out, err = self.run_cli("client-key-add", "--scope", value, "greedy")
            self.assertEqual(code, 1, value)
            self.assertFalse(OPSTEND_TOKEN.fullmatch(out.splitlines()[0]), "no key line")
            found = json.loads(out)
            self.assertEqual(found["result"], "failed")
            self.assertIn("GATEWAY_KEY_SCOPE", found["error"])
        self.assertEqual(self.b.admin("GET", "/clients")[1], {"clients": []})
        code, out, _ = self.run_cli("client-key-add", "--scope", "local", "fine")
        self.assertEqual(code, 0)
        code, out, _ = self.run_cli("client-key-add", "plain")  # the default is the limit
        self.assertEqual(code, 0)
        self.assertEqual({c["scope"] for c in self.b.admin("GET", "/clients")[1]["clients"]}, {"local"})


class Documented(unittest.TestCase):
    def test_the_commands_and_routes_are_in_the_docs(self) -> None:
        text = (ROOT / "docs" / "gateway.md").read_text() + (ROOT / "docs" / "interfaces.md").read_text()
        for name in ("client-key-add", "client-key-revoke", "client-keys", "/admin/v1/clients", "clients.json"):
            self.assertIn(name, text)


if __name__ == "__main__":
    unittest.main()
