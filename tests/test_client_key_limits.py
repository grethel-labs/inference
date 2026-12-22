"""Client keys with limits: an expiry date, a token budget and one model or alias.

A key without any of the three behaves as before. Real HTTPS on loopback and the
stand-ins of tests/fake_gateway; no network, no engine, no account.
"""

import io
import json
import time
import unittest
from unittest import mock

from test_client_keys import OPSTEND_TOKEN, ClientCase, CommandCase  # noqa: I001 - sets sys.path first

from gateway import clients
from gateway.common import Relay
from gateway.server import Gateway
from test_gateway import KEY

NOW = 2_000_000_000.0  # 2033-05-18T03:33:20Z
LATER = "2033-05-18T03:35:20Z"  # two minutes after NOW
LOCAL = "local:qwen3-0.6b"  # the stand-in engine says 7 tokens for an answer, 9 for a stream


class Clocked(ClientCase):
    def setUp(self) -> None:
        super().setUp()
        self.now = NOW
        patch = mock.patch.object(clients, "clock", lambda: self.now)
        patch.start()
        self.addCleanup(patch.stop)

    def listed(self, name: str) -> dict:
        return next(c for c in self.b.admin("GET", "/clients")[1]["clients"] if c["name"] == name)

    def code(self, key: str, model: str = LOCAL) -> tuple[int, str]:
        status, found = self.chat_with(key, model)
        return status, "" if status == 200 else found["error"]["code"]

    def stream(self, key: str) -> tuple[int, bytes]:
        status, data, _ = self.b.raw("POST", "/v1/chat/completions", key=key,
                                     body={"model": LOCAL, "stream": True,
                                           "messages": [{"role": "user", "content": "Hi"}]})  # fmt: skip
        return status, data


class Making(Clocked):
    def test_the_answer_and_the_list_show_the_limits(self) -> None:
        status, found = self.b.admin("POST", "/clients", {"name": "task", "scope": "local", "alias": "local:low",
                                                          "expires": "2033-05-18T05:35:20+02:00", "tokens": 500})
        self.assertEqual(status, 200, found)
        self.assertEqual((found["alias"], found["expires"], found["tokens"]), ("local:low", LATER, 500))
        entry = self.listed("task")
        self.assertEqual({k: entry[k] for k in ("alias", "expires", "tokens", "tokens_used", "expired")},
                         {"alias": "local:low", "expires": LATER, "tokens": 500, "tokens_used": 0, "expired": False})

    def test_a_key_without_limits_shows_none(self) -> None:
        self.make("plain")
        entry = self.listed("plain")
        self.assertEqual({k: entry[k] for k in ("alias", "expires", "tokens", "tokens_used", "expired")},
                         {"alias": None, "expires": None, "tokens": None, "tokens_used": None, "expired": False})

    def test_wrong_values_make_no_key_and_are_not_echoed(self) -> None:
        secret = "gwk_" + "c" * 43
        for field, code, values in (
            ("expires", "invalid_expires", (None, 5, "", "tomorrow", "2033-05-18", "2033-05-18T03:35:20",
                                            "2033-05-18T03:33:20Z", "2001-01-01T00:00:00Z", secret)),
            ("tokens", "invalid_tokens", (None, 0, -1, 1.5, "500", True, 10**13)),
            ("alias", "invalid_alias", (None, 5, "", "fast", "local:", ":low", "local:a b", secret)),
        ):
            for value in values:
                status, found = self.b.admin("POST", "/clients", {"name": "x", field: value})
                self.assertEqual((status, found["error"]["code"]), (400, code), (field, value))
                self.assertNotIn(secret, json.dumps(found))
        self.assertEqual(self.b.admin("GET", "/clients")[1], {"clients": []})

    def test_the_status_says_that_the_gateway_knows_limits(self) -> None:
        self.assertIn("client-key-limits", self.b.admin("GET", "/status")[1]["features"])


class Expiring(Clocked):
    def test_a_key_works_until_the_moment_it_expires(self) -> None:
        key = self.make("task", expires=LATER)
        self.now = NOW + 119.9
        self.assertEqual((self.models(key), self.code(key)), (200, (200, "")))
        self.now = NOW + 120
        for method, path in (("GET", "/v1/models"), ("GET", "/models")):
            status, found = self.b.call(method, path, key=key)
            self.assertEqual((status, found["error"]["code"]), (401, "key_expired"))
        self.assertEqual(self.code(key), (401, "key_expired"))
        self.assertTrue(self.listed("task")["expired"])
        self.assertEqual(self.models(KEY), 200)

    def test_an_expired_key_leaves_the_list_after_seven_days(self) -> None:
        key = self.make("task", expires=LATER)
        self.make("plain")
        self.now = NOW + 120 + 7 * 86400 - 1
        self.assertEqual(self.code(key), (401, "key_expired"))
        self.assertEqual(len(self.b.admin("GET", "/clients")[1]["clients"]), 2)
        self.now += 1
        self.assertEqual(self.code(key), (401, "invalid_api_key"))
        self.assertEqual([c["name"] for c in self.b.admin("GET", "/clients")[1]["clients"]], ["plain"])
        self.assertNotIn("task", (self.b.s.state / "clients.json").read_text())
        self.make("task")  # the name is free again


class Budget(Clocked):
    def test_requests_count_and_the_one_that_passes_the_budget_still_ends(self) -> None:
        key = self.make("task", tokens=10)
        self.assertEqual(self.code(key), (200, ""))
        self.assertEqual(self.listed("task")["tokens_used"], 7)
        self.assertEqual(self.code(key), (200, ""))  # 7 < 10: it may run, and ends past the budget
        self.assertEqual(self.listed("task")["tokens_used"], 14)
        asked = len(self.engine.seen)
        status, found = self.chat_with(key, LOCAL)
        self.assertEqual((status, found["error"]["code"]), (429, "tokens_exhausted"))
        self.assertEqual(len(self.engine.seen), asked, "the refused request never went to the engine")
        self.assertEqual(self.models(key), 200)

    def test_a_stream_is_asked_to_say_its_usage_and_counts(self) -> None:
        key = self.make("task", tokens=9)
        status, data = self.stream(key)
        self.assertEqual(status, 200, data)
        self.assertEqual(self.listed("task")["tokens_used"], 9)
        self.assertEqual(self.stream(key)[0], 429)

    def test_the_count_survives_a_restart(self) -> None:
        key = self.make("task", tokens=7)
        self.code(key)
        again = Gateway(self.b.s)
        self.assertEqual(again.clients.describe()["clients"][0]["tokens_used"], 7)
        with self.assertRaisesRegex(Exception, "tokens"):
            again.clients.admit(again.clients.identify(key.encode()))  # type: ignore[arg-type]

    def test_an_answer_that_says_no_usage_is_estimated(self) -> None:
        answer = {"id": "x", "created": 1, "model": "m", "object": "chat.completion",
                  "choices": [{"index": 0, "message": {"role": "assistant", "content": "a" * 400},
                               "finish_reason": "stop"}]}  # fmt: skip
        key = self.make("task", tokens=1000)
        with mock.patch.object(self.b.gateway, "answer", lambda *a: json.loads(json.dumps(answer))):
            self.assertEqual(self.code(key), (200, ""))
        self.assertGreaterEqual(self.listed("task")["tokens_used"], 100)

    def test_a_stream_that_says_no_usage_is_estimated(self) -> None:
        event = {"model": "m", "choices": [{"delta": {"content": "a" * 400}}]}
        data = f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n".encode()
        key = self.make("task", tokens=1000)
        with mock.patch.object(self.b.gateway, "answer",
                               lambda *a: Relay(200, "text/event-stream", io.BytesIO(data))):  # fmt: skip
            self.assertEqual(self.stream(key)[0], 200)
        self.assertGreaterEqual(self.listed("task")["tokens_used"], 100)

    def test_a_stream_that_breaks_off_still_counts(self) -> None:
        class Broken(io.BytesIO):
            def readline(self, *a: object) -> bytes:  # type: ignore[override]
                line = super().readline()
                if not line:
                    raise ConnectionResetError("gone")
                return line

        event = {"model": "m", "choices": [{"delta": {"content": "a" * 400}}]}
        key = self.make("task", tokens=1000)
        with mock.patch.object(self.b.gateway, "answer",
                               lambda *a: Relay(200, "text/event-stream",
                                                Broken(f"data: {json.dumps(event)}\n".encode()))):  # fmt: skip
            try:
                self.stream(key)
            except Exception:  # noqa: BLE001, S110 - the answer is cut off on purpose
                pass
        end = time.monotonic() + 5
        while not self.listed("task")["tokens_used"] and time.monotonic() < end:
            time.sleep(0.05)
        self.assertGreaterEqual(self.listed("task")["tokens_used"], 100)

    def test_an_error_answer_is_not_counted(self) -> None:
        key = self.make("task", tokens=1000)
        self.engine.state["chat"] = 500
        self.assertEqual(self.chat_with(key, LOCAL)[0], 500)
        self.assertEqual(self.listed("task")["tokens_used"], 0)


class OneAlias(Clocked):
    def test_only_the_alias_is_listed_and_answered(self) -> None:
        key = self.make("task", alias="local:low")
        status, found = self.b.call("GET", "/v1/models?scope=local", key=key)
        self.assertEqual((status, [m["id"] for m in found["data"]]), (200, ["local:low"]))
        self.assertEqual(self.b.call("GET", "/models", key=key)[1]["data"], found["data"])
        self.assertEqual(self.code(key, "local:low"), (200, ""))
        asked = len(self.engine.seen)
        for path in ("/v1/chat/completions", "/chat/completions"):
            for model in (LOCAL, "local:high", "codex:default", "nothing:here"):
                status, refused = self.b.call("POST", path, key=key,
                                              body={"model": model, "messages": [{"role": "user", "content": "Hi"}]})
                self.assertEqual((status, refused["error"]["code"]), (403, "model_not_allowed"), (path, model))
        self.assertFalse([r for r in self.engine.seen[asked:] if r["path"] == "/v1/chat/completions"])

    def test_a_model_id_can_be_the_one(self) -> None:
        key = self.make("task", alias=LOCAL)
        self.assertEqual([m["id"] for m in self.b.call("GET", "/v1/models", key=key)[1]["data"]], [LOCAL])
        self.assertEqual(self.code(key), (200, ""))

    def test_the_scope_still_holds(self) -> None:
        key = self.make("task", scope="local", alias="codex:default")
        self.assertEqual(self.code(key, "codex:default"), (403, "model_not_allowed"))
        self.assertEqual(self.b.call("GET", "/v1/models", key=key)[1]["data"], [])


class OldKeys(Clocked):
    def test_a_file_of_the_version_before_loads_and_stays_as_it_was(self) -> None:
        key = "gwk_" + "a" * 43
        store = self.b.gateway.clients
        old = {"check": store.check, "clients": {"old": {"hash": store.digest(key.encode()).hex(), "scope": "cloud",
                                                          "created": "2026-01-01T00:00:00Z"}}}  # fmt: skip
        store.path.write_text(json.dumps(old, indent=1, sort_keys=True))
        again = Gateway(self.b.s).clients
        who = again.identify(key.encode())
        self.assertEqual((who.name, who.scope, who.expired), ("old", "cloud", False))  # type: ignore[union-attr]
        again.add({"name": "other"})
        written = json.loads(store.path.read_text())
        self.assertEqual(set(written), {"check", "clients"})
        self.assertEqual(set(written["clients"]["other"]), {"hash", "scope", "created"})

    def test_a_key_with_limits_is_invisible_to_the_version_before(self) -> None:
        """That version would take it for a key without limits, so it is kept apart."""
        self.make("plain")
        for name, limit in (("a", {"expires": LATER}), ("b", {"tokens": 5}), ("c", {"alias": "local:low"})):
            self.make(name, **limit)
        written = json.loads((self.b.s.state / "clients.json").read_text())
        self.assertEqual(sorted(written["clients"]), ["plain"])
        self.assertEqual(sorted(written["limited"]), ["a", "b", "c"])
        self.assertEqual([c["name"] for c in Gateway(self.b.s).clients.describe()["clients"]], ["a", "b", "c", "plain"])

    def test_a_damaged_limit_stops_the_start(self) -> None:
        self.make("task", tokens=5)
        path = self.b.s.state / "clients.json"
        document = json.loads(path.read_text())
        for field, value in (("tokens", "5"), ("tokens_used", -1), ("expires", "soon"), ("alias", 3)):
            damaged = json.loads(json.dumps(document))
            damaged["limited"]["task"][field] = value
            path.write_text(json.dumps(damaged))
            with self.assertRaisesRegex(Exception, "clients.json", msg=field):
                Gateway(self.b.s)


class Canary(Clocked):
    def test_no_key_and_no_hash_in_logs_errors_or_the_list(self) -> None:
        keys: list[str] = []
        seen: list[str] = []

        def run() -> None:
            keys.append(self.make("task", tokens=5, alias="local:low", expires=LATER))
            key = keys[0]
            seen.append(json.dumps(self.chat_with(key, "local:low")[1]))
            seen.append(json.dumps(self.chat_with(key, "local:low")[1]))  # exhausted
            seen.append(json.dumps(self.chat_with(key, LOCAL)[1]))  # not allowed
            self.now = NOW + 500
            seen.append(json.dumps(self.chat_with(key, "local:low")[1]))  # expired
            for path in ("/clients", "/errors", "/status"):
                seen.append(json.dumps(self.b.admin("GET", path)[1]))

        text = self.logged(run) + "".join(seen)
        self.assertIn("key_expired", text)
        for secret in (keys[0], keys[0][4:], self.hashed(keys[0]).hex()):
            self.assertNotIn(secret, text)


class Commands(CommandCase):
    def listed(self, name: str) -> dict:
        return next(c for c in self.b.admin("GET", "/clients")[1]["clients"] if c["name"] == name)

    def test_the_options_make_a_limited_key_and_print_it_alone(self) -> None:
        before = time.time()
        code, out, err = self.run_cli("client-key-add", "--scope", "local", "--alias", "local:low", "--for", "2",
                                      "--tokens", "500", "--", "task")  # fmt: skip
        self.assertEqual(code, 0, err)
        self.assertEqual(out.count("\n"), 1)
        self.assertTrue(OPSTEND_TOKEN.fullmatch(out.strip()))
        entry = self.listed("task")
        self.assertEqual((entry["alias"], entry["tokens"], entry["scope"]), ("local:low", 500, "local"))
        ends = clients.instant(entry["expires"])
        self.assertTrue(before + 118 <= ends <= time.time() + 121, entry)

    def test_a_time_can_be_given(self) -> None:
        code, _, err = self.run_cli("client-key-add", "task", "--expires", "2099-01-01T00:00:00Z")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.listed("task")["expires"], "2099-01-01T00:00:00Z")

    def test_wrong_options_make_nothing(self) -> None:
        for argv, code in (
            (("client-key-add", "x", "--for", "0"), 2),
            (("client-key-add", "x", "--for", "-3"), 2),
            (("client-key-add", "x", "--for", "999999999999"), 2),
            (("client-key-add", "x", "--tokens", "0"), 1),
            (("client-key-add", "x", "--alias", ""), 1),
            (("client-key-add", "x", "--expires", "soon"), 1),
            (("client-key-revoke", "x", "--tokens", "5"), 2),
            (("client-key-revoke", "x", "--alias", "local:low"), 2),
            (("client-keys", "--for", "5"), 2),
        ):
            got, out, _ = self.run_cli(*argv)
            self.assertEqual(got, code, argv)
            self.assertNotRegex(out.splitlines()[0], OPSTEND_TOKEN, argv)
        with self.assertRaises(SystemExit):  # one end only; argparse refuses
            self.run_cli("client-key-add", "x", "--for", "2", "--expires", "2099-01-01T00:00:00Z")
        self.assertEqual(self.b.admin("GET", "/clients")[1], {"clients": []})


if __name__ == "__main__":
    unittest.main()
