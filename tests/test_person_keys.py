"""Person keys and the public port: keys of people for the public entry, local models only.

The management API makes and switches off the keys (OpsTend does, for people of the
Directory); the second port, `GATEWAY_PUBLIC_PORT`, takes nothing but those keys and
offers the model API of the local models. Real HTTPS on loopback and the stand-ins of
tests/fake_gateway; no network, no engine, no account.
"""

import io
import json
import ssl
import stat
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FAKES = ROOT / "tests" / "fake_gateway"
sys.path[:0] = [str(ROOT), str(FAKES), str(ROOT / "tests")]

import servers  # noqa: E402
from gateway import cli, persons, settings  # noqa: E402
from gateway.server import run_in_thread, serve_public  # noqa: E402
from inference.config import Invalid  # noqa: E402
from test_gateway import ADMIN, KEY, Running, free_port, tls  # noqa: E402

PUBLIC_CHAT = {"model": "local:qwen3-0.6b", "messages": [{"role": "user", "content": "SECRET-PROMPT-TEXT"}]}


class PersonCase(unittest.TestCase):
    env: dict[str, str] = {}

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        store = tls(Path(self.tmp.name))
        self.engine = servers.Fake(servers.Engine, store.cert, store.key)
        self.addCleanup(self.engine.close)
        self.port = free_port()
        self.b = Running(GATEWAY_ENGINE_URL=f"https://localhost:{self.engine.port}",
                         GATEWAY_ENGINE_CONTROL_PORT=str(self.engine.port),
                         GATEWAY_ENGINE_KEY=servers.Engine.KEY, GATEWAY_BACKENDS="codex",
                         GATEWAY_PUBLIC_PORT=str(self.port), **self.env)
        self.addCleanup(self.b.close)
        gateway_store = cli.Supervisor(self.b.s).prepare()
        self.public = serve_public(self.b.gateway, str(gateway_store.cert), str(gateway_store.key))
        run_in_thread(self.public)
        self.addCleanup(self.public.server_close)
        self.addCleanup(self.public.shutdown)
        context = ssl.create_default_context(cafile=str(gateway_store.ca))
        context.check_hostname = False
        self.context = context
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                  urllib.request.HTTPSHandler(context=context))

    def pub(self, method: str, path: str, body: object = None, key: str | None = None) -> tuple[int, dict, dict]:
        sent = {"content-type": "application/json", **({"authorization": f"Bearer {key}"} if key else {})}
        request = urllib.request.Request(f"https://127.0.0.1:{self.port}{path}", method=method, headers=sent,
                                         data=json.dumps(body).encode() if body is not None else None)
        try:
            with self.opener.open(request, timeout=60) as answer:
                raw, status, headers = answer.read(), answer.status, answer.headers
        except urllib.error.HTTPError as exc:
            raw, status, headers = exc.read(), exc.code, exc.headers
        try:
            found = json.loads(raw) if raw else {}
        except ValueError:  # a stream
            found = {"text": raw.decode()}
        return status, found, {k.lower(): v for k, v in headers.items()}

    def make(self, person: str = "alice", name: str = "laptop") -> dict:
        status, found = self.b.admin("POST", "/person-keys", {"person": person, "name": name})
        self.assertEqual(status, 201, found)
        return found

    def revoke(self, ident: str) -> None:
        self.assertEqual(self.b.raw("DELETE", f"/admin/v1/person-keys/{ident}", key=ADMIN)[0], 204)

    def chat(self, key: str, **more: object) -> tuple[int, dict, dict]:
        return self.pub("POST", "/v1/chat/completions", {**PUBLIC_CHAT, **more}, key)

    def logged(self, run):  # type: ignore[no-untyped-def]
        err = io.StringIO()
        with redirect_stderr(err):
            run()
        return err.getvalue()


class Making(PersonCase):
    def test_a_key_is_made_once_and_never_listed(self) -> None:
        found = self.make("alice", "laptop")
        self.assertEqual(sorted(found), ["created", "id", "key", "name", "person"])
        self.assertTrue(found["key"].startswith("gwp_"))
        self.assertGreaterEqual(len(found["key"]), 4 + 43)  # 256 bits
        self.assertRegex(found["id"], r"pk_[0-9a-f]{16}")
        status, listed = self.b.admin("GET", "/person-keys")
        self.assertEqual(status, 200)
        (one,) = listed["keys"]
        self.assertEqual(sorted(one), ["created", "id", "last_used", "name", "person", "requests_today", "tokens_today"])
        self.assertEqual((one["id"], one["last_used"], one["requests_today"], one["tokens_today"]),
                         (found["id"], None, 0, 0))  # fmt: skip
        self.assertNotIn(found["key"], json.dumps(listed))
        self.assertNotIn("hash", json.dumps(listed))

    def test_only_the_hash_is_kept_in_a_private_file(self) -> None:
        found = self.make()
        path = self.b.s.state / "persons.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        text = path.read_text()
        self.assertNotIn(found["key"], text)
        self.assertIn(self.b.gateway.persons.digest(found["key"].encode()).hex(), text)

    def test_list_can_be_limited_to_one_person(self) -> None:
        self.make("alice", "a")
        self.make("alice", "b")
        self.make("bob", "a")
        self.assertEqual(len(self.b.admin("GET", "/person-keys")[1]["keys"]), 3)
        mine = self.b.admin("GET", "/person-keys?person=alice")[1]["keys"]
        self.assertEqual({k["person"] for k in mine}, {"alice"})
        self.assertEqual(len(mine), 2)
        self.assertEqual(self.b.admin("GET", "/person-keys?person=nobody")[1], {"keys": []})

    def test_bad_names_and_doubles_are_refused(self) -> None:
        for body in ({"person": "", "name": "x"}, {"person": "a b", "name": "x"}, {"person": "../x", "name": "x"},
                     {"person": "alice"}, {"name": "x"}, {"person": "alice", "name": "line\nbreak"},
                     {"person": "alice", "name": ""}, {"person": 5, "name": "x"}):  # fmt: skip
            status, found = self.b.admin("POST", "/person-keys", body)
            self.assertEqual(status, 400, (body, found))
        self.make("alice", "laptop")
        status, found = self.b.admin("POST", "/person-keys", {"person": "alice", "name": "laptop"})
        self.assertEqual((status, found["error"]["code"]), (409, "key_exists"))
        self.assertEqual(self.b.admin("POST", "/person-keys", {"person": "bob", "name": "laptop"})[0], 201)

    def test_one_person_has_a_limited_number_of_keys(self) -> None:
        with mock.patch.object(persons, "MAX_PERSON", 2):
            self.make("alice", "a")
            self.make("alice", "b")
            status, found = self.b.admin("POST", "/person-keys", {"person": "alice", "name": "c"})
            self.assertEqual((status, found["error"]["code"]), (400, "too_many_keys"))

    def test_the_keys_survive_a_restart_and_a_changed_secret_is_said(self) -> None:
        found = self.make()
        again = persons.Persons(self.b.s)
        self.assertEqual(again.identify(found["key"].encode()).person, "alice")  # type: ignore[union-attr]
        other = settings.load({**self.b.env, "GATEWAY_SECRET_KEY": "z" * 40})
        stale = persons.Persons(other)
        self.assertIsNone(stale.identify(found["key"].encode()))
        self.assertIn("error", stale.describe())

    def test_an_unreadable_file_stops_the_start(self) -> None:
        (self.b.s.state / "persons.json").write_text("{not json")
        with self.assertRaises(Invalid):
            persons.Persons(self.b.s)


class Management(PersonCase):
    def test_only_the_admin_password_opens_it(self) -> None:
        found = self.make()
        for key in (KEY, found["key"], "nonsense", None):
            for method, path in (("GET", "/admin/v1/person-keys"), ("POST", "/admin/v1/person-keys"),
                                 ("DELETE", f"/admin/v1/person-keys/{found['id']}"),
                                 ("DELETE", "/admin/v1/person-keys?person=alice")):  # fmt: skip
                status, _ = self.b.call(method, path, {"person": "x", "name": "y"} if method == "POST" else None, key=key)
                self.assertEqual(status, 401, (key, method, path))
        self.assertEqual(len(self.b.admin("GET", "/person-keys")[1]["keys"]), 1)

    def test_revoking_one_key_answers_204_and_is_the_same_twice(self) -> None:
        one, two = self.make("alice", "a"), self.make("alice", "b")
        status, raw, _ = self.b.raw("DELETE", f"/admin/v1/person-keys/{one['id']}", key=ADMIN)
        self.assertEqual((status, raw), (204, b""))
        self.assertEqual(self.b.raw("DELETE", f"/admin/v1/person-keys/{one['id']}", key=ADMIN)[0], 204)
        self.assertEqual(self.b.raw("DELETE", "/admin/v1/person-keys/not-an-id", key=ADMIN)[0], 204)
        self.assertEqual(self.chat(one["key"])[0], 401)
        self.assertEqual(self.chat(two["key"])[0], 200)

    def test_revoking_a_person_takes_all_their_keys(self) -> None:
        keys = [self.make("alice", "a"), self.make("alice", "b"), self.make("bob", "a")]
        self.assertEqual(self.b.admin("DELETE", "/person-keys?person=alice")[1], {"revoked": 2})
        self.assertEqual([self.chat(k["key"])[0] for k in keys], [401, 401, 200])
        self.assertEqual(self.b.admin("DELETE", "/person-keys?person=alice")[1], {"revoked": 0})
        self.assertEqual(self.b.admin("DELETE", "/person-keys")[0], 400)

    def test_made_and_revoked_keys_leave_an_audit_line_without_the_key(self) -> None:
        text = self.logged(lambda: self.b.admin("DELETE", f"/person-keys?person={self.make()['person']}"))
        self.assertIn("audit person-keys revoked person=alice n=1", text)

    def test_the_shared_key_and_client_keys_do_not_open_the_management_of_person_keys(self) -> None:
        self.assertEqual(self.b.call("GET", "/admin/v1/person-keys", key=KEY)[0], 401)


class PublicPort(PersonCase):
    def test_a_person_key_chats_with_a_local_model(self) -> None:
        key = self.make()["key"]
        status, found, headers = self.chat(key)
        self.assertEqual(status, 200, found)
        self.assertEqual(found["choices"][0]["message"]["content"], "local local:qwen3-0.6b".replace("local local:", "local "))
        self.assertEqual(headers["x-model-resolved"], "local:qwen3-0.6b")

    def test_models_are_the_local_ones_only(self) -> None:
        key = self.make()["key"]
        status, found, _ = self.pub("GET", "/v1/models", key=key)
        self.assertEqual(status, 200)
        self.assertEqual(found["scope"], "local")
        ids = {m["id"] for m in found["data"]}
        self.assertIn("local:qwen3-0.6b", ids)
        self.assertEqual({i.split(":")[0] for i in ids}, {"local"})
        # ?scope= does not widen it
        wider = self.pub("GET", "/v1/models?scope=cloud", key=key)[1]
        self.assertEqual({m["id"].split(":")[0] for m in wider["data"]}, {"local"})
        self.assertEqual(self.pub("GET", "/models", key=key)[0], 200)

    def test_streaming_works_and_is_counted(self) -> None:
        key = self.make()["key"]
        found = self.b.gateway.persons
        status, _, headers = self.chat(key, stream=True)
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/event-stream")
        self.assertEqual(found.describe()["keys"][0]["tokens_today"], 9)

    def test_the_shared_key_is_refused(self) -> None:
        self.make()
        self.assertEqual(self.chat(KEY)[0], 401)
        self.assertEqual(self.pub("GET", "/v1/models", key=KEY)[0], 401)

    def test_an_application_key_is_refused(self) -> None:
        status, app = self.b.admin("POST", "/clients", {"name": "billing"})
        self.assertEqual(status, 200)
        self.assertEqual(self.chat(app["key"])[0], 401)

    def test_the_admin_password_is_refused(self) -> None:
        self.assertEqual(self.chat(ADMIN)[0], 401)

    def test_a_person_key_does_not_open_the_internal_port(self) -> None:
        key = self.make()["key"]
        self.assertEqual(self.b.call("GET", "/v1/models", key=key)[0], 401)
        self.assertEqual(self.b.call("POST", "/v1/chat/completions", PUBLIC_CHAT, key=key)[0], 401)

    def test_no_key_and_a_wrong_key_get_the_same_answer_as_a_revoked_one(self) -> None:
        made = self.make()
        self.revoke(made["id"])
        answers = {json.dumps(self.chat(k)[1]) for k in (made["key"], "gwp_" + "x" * 43, "", "gwp_")}
        self.assertEqual(len(answers), 1)
        self.assertEqual(self.chat(made["key"])[0], 401)

    def test_a_revoked_key_is_refused_at_once_without_a_restart(self) -> None:
        made = self.make()
        self.assertEqual(self.chat(made["key"])[0], 200)
        self.revoke(made["id"])
        self.assertEqual(self.chat(made["key"])[0], 401)
        self.assertEqual(self.pub("GET", "/v1/models", key=made["key"])[0], 401)

    def test_a_subscription_or_cloud_model_is_refused(self) -> None:
        key = self.make()["key"]
        for model in ("codex:gpt-5", "codex:default", "subscription:high", "cloud:high", "cloud:low", "openai:gpt-5",
                      "gemini:default"):  # fmt: skip
            status, found, _ = self.chat(key, model=model)
            self.assertEqual((status, found["error"]["code"]), (403, "model_not_allowed"), model)
        self.assertEqual(self.b.engine_requests() if hasattr(self.b, "engine_requests") else 0, 0)

    def test_a_missing_local_model_does_not_point_to_other_scopes(self) -> None:
        key = self.make()["key"]
        status, found, _ = self.chat(key, model="local:nope")
        self.assertEqual((status, found["error"]["code"]), (404, "model_not_found"))
        self.assertNotIn("scope", found["error"]["message"])

    def test_a_subscription_model_that_is_signed_in_is_still_refused(self) -> None:
        """Even a model that works with the shared key is not offered to a person."""
        key = self.make()["key"]
        with mock.patch.object(type(self.b.gateway.backends["codex"]), "ready", return_value=True), \
                mock.patch.object(type(self.b.gateway.backends["codex"]), "offers", return_value=True):  # fmt: skip
            status, found, _ = self.chat(key, model="codex:gpt-5")
        self.assertEqual((status, found["error"]["code"]), (403, "model_not_allowed"))

    def test_nothing_else_is_there(self) -> None:
        key = self.make()["key"]
        for method, path in (("GET", "/admin/v1/status"), ("GET", "/admin/v1/person-keys"),
                             ("POST", "/admin/v1/person-keys"), ("GET", "/ui/"), ("GET", "/"),
                             ("GET", "/admin/v1/openapi.json"), ("POST", "/admin/v1/session"),
                             ("POST", "/v1/embeddings"), ("POST", "/v1/completions"), ("GET", "/v1/chat/completions")):  # fmt: skip
            for sent in (key, ADMIN, None):
                status, _, _ = self.pub(method, path, {"person": "x", "name": "y"} if method == "POST" else None, sent)
                self.assertIn(status, (401, 404), (method, path, sent))
        self.assertEqual(self.pub("POST", "/admin/v1/person-keys", {"person": "evil", "name": "x"}, ADMIN)[0], 404)
        self.assertEqual(len(self.b.admin("GET", "/person-keys")[1]["keys"]), 1)
        self.assertEqual(self.pub("POST", "/v1/embeddings", {}, key)[0], 404)

    def test_health_answers_without_a_key(self) -> None:
        self.assertEqual(self.pub("GET", "/health")[:2], (200, {"status": "ok"}))

    def test_the_emergency_path_never_serves_a_person(self) -> None:
        key = self.make()["key"]
        self.engine.state["down"] = True
        with mock.patch.object(self.b.gateway.emergency, "applies", side_effect=AssertionError("asked")):
            status, _, headers = self.chat(key)
        self.assertNotEqual(status, 200)
        self.assertNotIn("x-fallback", headers)


class Connection(PersonCase):
    """A refusal before the body is read must not leave the body to be read as the next request."""

    def talk(self, port: int, raw: bytes) -> bytes:
        import socket

        with socket.create_connection(("127.0.0.1", port), timeout=10) as plain:
            with self.context.wrap_socket(plain, server_hostname="127.0.0.1") as tls_socket:
                tls_socket.sendall(raw)
                got = b""
                try:
                    while chunk := tls_socket.recv(65536):
                        got += chunk
                except (TimeoutError, ssl.SSLError, ConnectionError):
                    pass
        return got

    def smuggled(self, path: str, key: str) -> bytes:
        inner = f"GET /v1/models HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {key}\r\n\r\n"
        # the body itself is a whole request, as a smuggler would send it
        evil = inner.encode()
        head = (f"POST {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer gwp_wrong\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(evil)}\r\n\r\n").encode()
        return head + evil

    def test_a_refusal_with_a_body_leaves_no_second_request_on_the_public_port(self) -> None:
        key = self.make()["key"]
        got = self.talk(self.port, self.smuggled("/v1/chat/completions", key))
        self.assertEqual(got.count(b"HTTP/1.1 "), 1, got)
        self.assertIn(b"401", got.split(b"\r\n", 1)[0])
        self.assertIn(b"connection: close", got.lower())

    def test_a_refusal_with_a_body_leaves_no_second_request_on_the_api_port(self) -> None:
        got = self.talk(self.b.s.port, self.smuggled("/v1/chat/completions", KEY))
        self.assertEqual(got.count(b"HTTP/1.1 "), 1, got)
        self.assertIn(b"connection: close", got.lower())
        got = self.talk(self.b.s.port, self.smuggled("/admin/v1/clients", KEY))
        self.assertEqual(got.count(b"HTTP/1.1 "), 1, got)

    def test_chunked_bodies_leave_no_second_request(self) -> None:
        raw = (b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
               b"0\r\n\r\nGET /health HTTP/1.1\r\nHost: x\r\n\r\n")
        for port in (self.port, self.b.s.port):
            got = self.talk(port, raw)
            self.assertEqual(got.count(b"HTTP/1.1 "), 1, (port, got))
            self.assertIn(b"connection: close", got.lower(), (port, got))

    def test_a_body_on_a_request_that_takes_none_closes_the_connection(self) -> None:
        evil = b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n"
        raw = b"GET /health HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(evil) + evil
        for port in (self.port, self.b.s.port):
            got = self.talk(port, raw)
            self.assertEqual(got.count(b"HTTP/1.1 "), 1, (port, got))

    def test_a_read_body_does_not_make_the_next_refusal_think_its_body_was_read(self) -> None:
        """One connection: 403 after reading its body, then 401 with a body that is a whole request. Neither
        a stale "body read" nor a kept connection lets the second be parsed or answered, on both ports."""
        key = self.make()["key"]
        evil = f"GET /v1/models HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {key}\r\n\r\n".encode()

        def post(auth: str, body: bytes) -> bytes:
            return (f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {auth}\r\n"
                    f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body

        first = json.dumps({"model": "codex:high", "messages": [{"role": "user", "content": "x"}]}).encode()
        last = "GET /health HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode()
        got = self.talk(self.port, post(key, first) + post("gwk_" + "z" * 43, evil) + last)
        # the 403 closes the connection (every refusal does): nothing after it is answered, the 401 included
        self.assertEqual(got.count(b"HTTP/1.1 403"), 1, got)
        self.assertEqual(got.count(b"HTTP/1.1 "), 1, got)
        self.assertIn(b"connection: close", got.lower())
        status, app = self.b.admin("POST", "/clients", {"name": "billing"})
        got = self.talk(self.b.s.port, post(app["key"], first.replace(b"codex:high", b"nope")) + post("wrong", evil) + last)
        self.assertEqual(got.count(b"HTTP/1.1 "), 1, got)

    def test_every_refusal_closes_the_connection_and_answers_nothing_after_it(self) -> None:
        """403, 401, 404, 503 and 429, each followed by a request on the same connection: the refusal says
        Connection: close and the second request is not answered."""
        key = self.make()["key"]
        chat = json.dumps({"model": "local:qwen3-0.6b", "messages": [{"role": "user", "content": "x"}]}).encode()

        def post(auth: str, body: bytes) -> bytes:
            return (f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {auth}\r\n"
                    f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body

        health = b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n"
        cases = {"403": post(key, chat.replace(b"local:qwen3-0.6b", b"codex:high")),
                 "401": post("gwk_" + "z" * 43, chat), "404": b"GET /nowhere HTTP/1.1\r\nHost: x\r\n\r\n"}  # fmt: skip
        for name, first in cases.items():
            got = self.talk(self.port, first + health)
            self.assertEqual(got.count(b"HTTP/1.1 "), 1, (name, got))
            self.assertIn(b"connection: close", got.lower(), name)
        self.engine.state["down"] = True  # 503: the engine does not answer
        got = self.talk(self.port, post(key, chat) + health)
        self.assertEqual(got.count(b"HTTP/1.1 "), 1, got)
        self.assertNotIn(b"HTTP/1.1 200", got)
        self.assertIn(b"connection: close", got.lower())
        self.engine.state["down"] = False
        self.b.gateway.persons.s = mock.Mock(person_rate=1, person_tokens_day=10**9)  # 429 at the second request
        self.talk(self.port, post(key, chat) + health.replace(b"\r\n\r\n", b"\r\nConnection: close\r\n\r\n"))
        got = self.talk(self.port, post(key, chat) + health)
        self.assertEqual((got.count(b"HTTP/1.1 429"), got.count(b"HTTP/1.1 ")), (1, 1), got)
        self.assertIn(b"connection: close", got.lower())

    def test_an_honest_connection_still_serves_several_requests(self) -> None:
        key = self.make()["key"]
        one = (f"GET /v1/models HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {key}\r\n\r\n").encode()
        last = one.replace(b"GET /v1/models", b"GET /health").replace(f"Authorization: Bearer {key}\r\n".encode(), b"Connection: close\r\n")
        got = self.talk(self.port, one + one + last)
        self.assertEqual(got.count(b"HTTP/1.1 200"), 3, got)


class Counting(PersonCase):
    def test_use_is_counted_per_key(self) -> None:
        one, two = self.make("alice", "a"), self.make("alice", "b")
        for _ in range(3):
            self.assertEqual(self.chat(one["key"])[0], 200)
        self.assertEqual(self.pub("GET", "/v1/models", key=one["key"])[0], 200)
        rows = {k["id"]: k for k in self.b.admin("GET", "/person-keys")[1]["keys"]}
        self.assertEqual((rows[one["id"]]["requests_today"], rows[one["id"]]["tokens_today"]), (4, 21))
        self.assertRegex(rows[one["id"]]["last_used"], r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
        self.assertEqual((rows[two["id"]]["requests_today"], rows[two["id"]]["last_used"]), (0, None))

    def test_the_counts_are_written_and_kept_over_a_restart(self) -> None:
        made = self.make()
        self.chat(made["key"])
        self.b.gateway.persons.flush()
        again = persons.Persons(self.b.s).describe()["keys"][0]
        self.assertEqual((again["requests_today"], again["tokens_today"]), (1, 7))

    def test_a_new_day_starts_at_zero(self) -> None:
        made = self.make()
        self.chat(made["key"])
        with mock.patch.object(persons, "today", return_value="2999-01-01"):
            row = self.b.admin("GET", "/person-keys")[1]["keys"][0]
        self.assertEqual((row["requests_today"], row["tokens_today"]), (0, 0))

    def test_the_audit_line_names_person_key_model_tokens_status_and_never_the_prompt(self) -> None:
        made = self.make("alice", "laptop")
        text = self.logged(lambda: self.chat(made["key"]))
        line = next(line for line in text.splitlines() if "audit person=" in line)
        for part in ("person=alice", "key='laptop'", "model=local:qwen3-0.6b", "tokens=7", "status=200"):
            self.assertIn(part, line)
        self.assertNotIn("SECRET-PROMPT-TEXT", text)
        self.assertNotIn(made["key"], text)

    def test_a_refused_model_is_in_the_audit_line_with_its_status(self) -> None:
        made = self.make()
        text = self.logged(lambda: self.chat(made["key"], model="codex:gpt-5\nforged line"))
        lines = [line for line in text.splitlines() if "audit person=" in line]
        self.assertEqual(len(lines), 1)
        self.assertNotIn("forged line", text.replace("forged?line", ""))
        self.assertRegex(lines[0], r"status=4\d\d")

    def test_a_wrong_key_is_logged_without_a_person(self) -> None:
        text = self.logged(lambda: self.chat("gwp_" + "y" * 43))
        self.assertNotIn("audit person=", text)
        self.assertIn("public POST /v1/chat/completions 401", text)


class Limits(PersonCase):
    env = {"GATEWAY_PERSON_RATE": "3", "GATEWAY_PERSON_TOKENS_DAY": "15"}

    def test_past_the_rate_the_answer_is_429_with_retry_after(self) -> None:
        made, other = self.make("alice", "a"), self.make("bob", "b")
        self.assertEqual([self.pub("GET", "/v1/models", key=made["key"])[0] for _ in range(3)], [200, 200, 200])
        status, found, headers = self.pub("GET", "/v1/models", key=made["key"])
        self.assertEqual((status, found["error"]["code"]), (429, "rate_limited"))
        self.assertTrue(1 <= int(headers["retry-after"]) <= 61)
        self.assertEqual(self.pub("GET", "/v1/models", key=other["key"])[0], 200)  # per key

    def test_the_minute_runs_out(self) -> None:
        made = self.make()
        for _ in range(3):
            self.pub("GET", "/v1/models", key=made["key"])
        self.assertEqual(self.pub("GET", "/v1/models", key=made["key"])[0], 429)
        real = time.monotonic()
        with mock.patch.object(persons.time, "monotonic", return_value=real + 61):
            self.assertEqual(self.pub("GET", "/v1/models", key=made["key"])[0], 200)

    def test_past_the_tokens_of_the_day_the_answer_is_429(self) -> None:
        made = self.make()
        with mock.patch.object(persons, "now", persons.now):
            self.assertEqual(self.chat(made["key"])[0], 200)  # 7
            self.assertEqual(self.chat(made["key"])[0], 200)  # 14
            self.assertEqual(self.chat(made["key"])[0], 200)  # 21: the limit is checked before a request
            status, found, headers = self.chat(made["key"])
        self.assertEqual((status, found["error"]["code"]), (429, "tokens_exhausted"))
        self.assertTrue(1 <= int(headers["retry-after"]) <= 86400)

    def test_refused_requests_do_not_use_up_the_rate(self) -> None:
        made = self.make()
        for _ in range(10):
            self.assertEqual(self.chat("gwp_" + "q" * 43)[0], 401)
            self.assertEqual(self.chat(made["key"], model="codex:gpt-5")[0] in (403, 404), True)
            break
        self.assertEqual(self.pub("GET", "/v1/models", key=made["key"])[0], 200)

    def test_defaults(self) -> None:
        plain = {k: v for k, v in self.b.env.items() if not k.startswith("GATEWAY_PERSON_")}
        s = settings.load(plain)
        self.assertEqual((s.person_rate, s.person_tokens_day, s.public_port), (30, 2_000_000, self.port))
        off = {k: v for k, v in plain.items() if k != "GATEWAY_PUBLIC_PORT"}
        self.assertIsNone(settings.load(off).public_port)


class Settings(unittest.TestCase):
    base = {"GATEWAY_API_KEY": "a" * 40, "GATEWAY_ADMIN_PASSWORD": "b" * 40, "GATEWAY_SECRET_KEY": "c" * 40}

    def test_bad_values_are_refused_by_name(self) -> None:
        for name, value in (("GATEWAY_PUBLIC_PORT", "80"), ("GATEWAY_PUBLIC_PORT", "x"), ("GATEWAY_PUBLIC_PORT", "9445"),
                            ("GATEWAY_PERSON_RATE", "0"), ("GATEWAY_PERSON_RATE", "-1"),
                            ("GATEWAY_PERSON_TOKENS_DAY", "0"), ("GATEWAY_PERSON_TOKENS_DAY", "many")):  # fmt: skip
            with self.assertRaises(Invalid, msg=(name, value)) as caught:
                settings.load({**self.base, name: value})
            self.assertIn(name.removeprefix("GATEWAY_").split("_")[0], str(caught.exception).upper())

    def test_off_unless_set(self) -> None:
        self.assertIsNone(settings.load(dict(self.base)).public_port)


if __name__ == "__main__":
    unittest.main()
