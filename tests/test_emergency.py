"""The emergency path (gateway/emergency.py): every threat of the design is a test.

A real gateway on loopback, an engine stand-in that can be switched off, provider
stand-ins and a stand-in for the outbound proxy that opens only the hosts it is told
to. The clock of the outage is the test's, so nothing waits.
"""

import contextlib
import io
import json
import os
import select
import socket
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
from gateway import cli, emergency  # noqa: E402
from test_gateway import KEY, Running, tls  # noqa: E402

CANARY = "zebra-crossing-7041"
SHAREABLE = {"x-data-class": "shareable"}
ASK = {"model": "local:high", "messages": [{"role": "user", "content": "Hi"}]}


class Proxy:
    """An HTTP proxy that tunnels CONNECT to the targets in `allowed` and nothing else."""

    def __init__(self) -> None:
        self.allowed: set[str] = set()
        self.asked: list[str] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                threading.Thread(target=self._serve, args=(self.sock.accept()[0],), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        with client, contextlib.suppress(OSError):
            head = b""
            while b"\r\n\r\n" not in head:
                head += client.recv(4096)
            target = head.split()[1].decode()
            self.asked.append(target)
            if target not in self.allowed:
                client.sendall(b"HTTP/1.1 403 Forbidden\r\ncontent-length: 0\r\n\r\n")
                return
            host, _, port = target.rpartition(":")
            with socket.create_connection((host, int(port))) as upstream:
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                ends = [client, upstream]
                while True:
                    for ready in select.select(ends, [], [], 30)[0]:
                        data = ready.recv(65536)
                        if not data:
                            return
                        (upstream if ready is client else client).sendall(data)

    def close(self) -> None:
        self.sock.close()


class Case(unittest.TestCase):
    """A gateway with an engine, one cloud provider behind the proxy, and the client
    `billing` with a grant for `local:high`."""

    env: dict[str, str] = {}

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        store = tls(Path(self.tmp.name))
        self.ca = store.ca.read_text()
        self.engine = servers.Fake(servers.Engine, store.cert, store.key)
        self.addCleanup(self.engine.close)
        self.provider = servers.Fake(servers.Provider, store.cert, store.key)
        self.addCleanup(self.provider.close)
        self.proxy = Proxy()
        self.addCleanup(self.proxy.close)
        self.proxy.allowed.add(f"localhost:{self.provider.port}")
        proxied = {"HTTPS_PROXY": self.proxy.url, "https_proxy": self.proxy.url, "NO_PROXY": "", "no_proxy": ""}
        patch = mock.patch.dict(os.environ, proxied)
        patch.start()
        self.addCleanup(patch.stop)
        self.running_env = {
            "GATEWAY_ENGINE_URL": f"https://localhost:{self.engine.port}",
            "GATEWAY_ENGINE_CONTROL_PORT": str(self.engine.port),
            "GATEWAY_ENGINE_KEY": servers.Engine.KEY,
            "GATEWAY_BACKENDS": "codex",
            **proxied,
            **self.env,
        }
        self.b = Running(**self.running_env)
        self.addCleanup(self.b.close)
        self.now = 1000.0
        self.e = self.b.gateway.emergency
        self.e.clock = lambda: self.now
        status, found = self.b.admin("POST", "/connections", {
            "id": "vendor", "kind": "openai", "base_url": f"https://localhost:{self.provider.port}/v1",
            "api_key": servers.PROVIDER_KEY, "ca_pem": self.ca})
        self.assertEqual(status, 200, found)
        self.key = self.client("billing")
        self.approve("vendor")
        self.grant("billing")

    # -- helpers ----------------------------------------------------------------------

    def client(self, name: str, **more: object) -> str:
        status, found = self.b.admin("POST", "/clients", {"name": name, **more})
        self.assertEqual(status, 200, found)
        return str(found["key"])

    def approve(self, name: str) -> None:
        status, found = self.b.admin("POST", "/emergency/providers", {"name": name})
        self.assertEqual(status, 200, found)

    def grant(self, name: str, **more: object) -> tuple[int, dict]:
        body = {"client": name, "alias": "local:high", "chain": ["vendor:gpt-test"], **more}
        status, found = self.b.admin("POST", "/emergency/grants", body)
        self.assertEqual(status, 200, found)
        return status, found

    def check(self, times: int = 1, apart: float = emergency.CHECK_EVERY) -> None:
        for _ in range(times):
            self.now += apart
            self.e.check()

    def engine_off(self) -> None:
        """The engine fails its health checks (as one that is up to 5xx does)."""
        self.engine.state["down"] = True

    def outage(self) -> None:
        self.engine_off()
        self.check(emergency.FAILS)
        self.assertTrue(self.status()["engine_down"])

    def status(self) -> dict:
        return self.b.admin("GET", "/emergency")[1]

    def ask(self, body: dict | None = None, headers: dict | None = SHAREABLE, key: str | None = None):
        status, raw, got = self.b.raw("POST", "/v1/chat/completions", body or ASK, key or self.key, headers)
        return status, raw, got

    def code(self, body: dict | None = None, headers: dict | None = SHAREABLE, key: str | None = None):
        status, raw, _ = self.ask(body, headers, key)
        return status, json.loads(raw).get("error", {}).get("code")

    def sent(self) -> list[dict]:
        """What the provider was asked to answer."""
        return [r["body"] for r in self.provider.seen if r["body"] is not None]


class Answers(Case):
    def test_a_shareable_request_is_answered_by_the_provider_and_says_so(self) -> None:
        self.outage()
        status, raw, got = self.ask()
        self.assertEqual(status, 200, raw)
        self.assertEqual(got["x-fallback"], "emergency")
        self.assertEqual(got["x-fallback-reason"], "local_engine_down")
        self.assertEqual(got["x-model-requested"], "local:high")
        self.assertEqual(got["x-model-resolved"], "vendor:gpt-test")
        self.assertEqual(json.loads(raw)["model"], "vendor:gpt-test")
        [body] = self.sent()
        self.assertEqual(body, {"model": "gpt-test", "messages": [{"role": "user", "content": "Hi"}],
                                "max_tokens": emergency.DEFAULTS["answer_tokens"]})
        self.assertEqual(self.proxy.asked[-1], f"localhost:{self.provider.port}")
        found = self.status()
        self.assertEqual((found["active"], found["count"], found["by_client"], found["to"]),
                         (True, 1, {"billing": 1}, ["vendor:gpt-test"]))
        self.assertIn("emergency", self.b.admin("GET", "/status")[1]["features"])

    def test_without_a_grant_nothing_changes(self) -> None:
        other = self.client("other")
        self.outage()
        for key, model in ((other, "local:high"), (KEY, "local:high"), (self.key, "local:low"),
                           (self.key, "local:qwen3-0.6b")):
            status, _, got = self.ask({**ASK, "model": model}, key=key)
            self.assertGreaterEqual(status, 400, model)
            self.assertNotIn("x-fallback", got)
        self.assertEqual(self.sent(), [])

    def test_while_the_engine_answers_nothing_leaves(self) -> None:
        self.check(10)
        status, _, got = self.ask()
        self.assertEqual(status, 200)
        self.assertNotIn("x-fallback", got)
        self.assertEqual(self.sent(), [])


class WhatMayLeave(Case):
    """Threat: confidential text leaves because it is unmarked or mis-marked."""

    def test_the_matrix_of_class_grant_and_content(self) -> None:
        secret = {"model": "local:high", "messages": [{"role": "user", "content": "password=hunter2hunter2"}]}
        self.grant("billing", alias="local:medium")
        asks = self.client("careful")
        self.grant("careful", ask_first=True)
        self.outage()
        classes = (None, "", "confidential", "public", "SHARE", "shareable, confidential")
        for mark in classes:
            headers = None if mark is None else {"x-data-class": mark}
            for body in (ASK, secret):
                self.assertEqual(self.code(body, headers), (503, "emergency_not_shareable"), mark)
        self.assertEqual(self.code(secret), (422, "emergency_secret_found"))
        self.assertEqual(self.code(key=asks), (503, "emergency_waiting"))
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.status()["count"], 0)
        # All allow it: it goes, however the mark is written.
        self.assertEqual(self.ask(headers={"X-Data-Class": " Shareable "})[0], 200)
        self.assertEqual(len(self.sent()), 1)

    def test_secrets_are_recognised_or_removed(self) -> None:
        self.outage()
        found = (
            "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----",
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
            "AKIAIOSFODNN7EXAMPLE",
            "ghp_" + "a" * 36,
            "sk-" + "a" * 40,
            "gwk_" + "a" * 43,
            'api_key: "abcd1234"',
            "postgres://app:s3cretpw@db/app",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abcdefghijk",
        )
        for text in found:
            body = {"model": "local:high", "messages": [{"role": "system", "content": [{"type": "text", "text": text}]}]}
            self.assertEqual(self.code(body), (422, "emergency_secret_found"), text)
            self.assertEqual(self.code({**ASK, "stop": [text]}), (422, "emergency_secret_found"), text)
        self.assertEqual(self.sent(), [])
        self.grant("billing", secrets="redact")
        body = {"model": "local:high", "messages": [{"role": "user", "content": f"use password=hunter2hunter2 {CANARY}"}]}
        self.assertEqual(self.ask(body)[0], 200)
        self.assertEqual(self.sent()[-1]["messages"][0]["content"], f"use [removed] {CANARY}")

    def test_a_grant_cannot_let_confidential_data_out(self) -> None:
        body = {"client": "billing", "alias": "local:high", "chain": ["vendor:gpt-test"], "ceiling": "confidential"}
        self.assertEqual(self.b.admin("POST", "/emergency/grants", body)[0], 400)


class Destination(Case):
    """Threat: a client picks where its request goes."""

    def test_headers_urls_and_model_ids_of_the_client_change_nothing(self) -> None:
        self.outage()
        headers = {**SHAREABLE, "x-fallback": "vendor:vendor/model-b", "x-fallback-chain": "other:x",
                   "x-model-resolved": "vendor:vendor/model-b", "x-forwarded-host": "evil.example"}
        status, raw, _ = self.b.raw("POST", "/v1/chat/completions?model=vendor:vendor/model-b&to=evil", ASK,
                                    self.key, headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual([b["model"] for b in self.sent()], ["gpt-test"])
        for extra in ({"provider": "evil"}, {"base_url": "https://evil.example"}, {"route": "x"}):
            self.assertEqual(self.code({**ASK, **extra}), (422, "emergency_content_refused"))
        self.assertEqual(len(self.sent()), 1)

    def test_a_chain_names_models_of_approved_providers_only(self) -> None:
        for chain, code in ((["vendor:high"], "invalid_chain"), (["local:qwen3-0.6b"], "invalid_chain"),
                            (["cloud:high"], "invalid_chain"), (["codex:default"], "provider_not_approved"),
                            ([], "invalid_chain"), (["vendor:a b"], "invalid_chain")):
            body = {"client": "billing", "alias": "local:high", "chain": chain}
            status, found = self.b.admin("POST", "/emergency/grants", body)
            self.assertEqual((status >= 400, found["error"]["code"]), (True, code), chain)
        for name in ("local", "nobody"):
            self.assertEqual(self.b.admin("POST", "/emergency/providers", {"name": name})[0], 404)

    def test_a_provider_no_longer_approved_gets_nothing(self) -> None:
        self.b.admin("POST", "/emergency/providers", {"name": "vendor", "approved": False})
        self.outage()
        self.assertEqual(self.code(), (502, "emergency_failed"))
        self.assertEqual(self.sent(), [])

    def test_a_grant_keeps_to_the_scope_of_the_client_s_key(self) -> None:
        kiosk = self.client("kiosk", scope="local")
        body = {"client": "kiosk", "alias": "local:high", "chain": ["vendor:gpt-test"]}
        status, found = self.b.admin("POST", "/emergency/grants", body)
        self.assertEqual((status, found["error"]["code"]), (400, "invalid_chain"))
        self.assertIn("scope", found["error"]["message"])
        # A grant written before this check gets nothing out either.
        with self.e.lock:
            self.e.state["grants"]["kiosk"] = {"local:high": dict(self.e.state["grants"]["billing"]["local:high"])}
        self.outage()
        self.assertEqual(self.code(key=kiosk), (502, "emergency_failed"))
        self.assertEqual(self.sent(), [])
        # Made explicitly beyond the key's scope, the grant lets it leave.
        status, found = self.b.admin("POST", "/emergency/grants", {**body, "beyond_scope": True})
        self.assertEqual(status, 200, found)
        self.assertEqual([g["beyond_scope"] for g in found["grants"] if g["client"] == "kiosk"], [True])
        self.assertEqual(self.code(key=kiosk), (200, None))
        self.assertEqual(len(self.sent()), 1)

    def test_the_shared_key_and_unknown_clients_get_no_grant(self) -> None:
        for name in ("", "nobody"):
            body = {"client": name, "alias": "local:high", "chain": ["vendor:gpt-test"]}
            self.assertEqual(self.b.admin("POST", "/emergency/grants", body)[1]["error"]["code"], "unknown_client")
        self.assertEqual(self.b.call("POST", "/admin/v1/emergency/grants", {}, key=self.key)[0], 401)


class FakedOutage(Case):
    """Threat: someone makes the engine look down to force requests out."""

    def test_errors_of_requests_never_open_the_path(self) -> None:
        for model in ("local:nothing-like-this", "local:qwen3-0.6b"):
            for _ in range(5):
                self.ask({**ASK, "model": model, "temperature": 5})
        self.engine.state["chat"] = 429
        for _ in range(5):
            self.assertEqual(self.ask()[0], 429)
        self.engine.state["chat"] = 500
        for _ in range(5):
            self.assertEqual(self.ask()[0], 500)
        self.check(10)
        self.assertFalse(self.status()["engine_down"])
        self.assertEqual(self.sent(), [])

    def test_a_stalled_answer_never_opens_the_path(self) -> None:
        self.engine.state["stall"] = threading.Event()
        self.addCleanup(self.engine.state["stall"].set)
        waiting = threading.Thread(target=lambda: self.ask(), daemon=True)
        waiting.start()
        self.check(10)
        self.assertFalse(self.status()["engine_down"])
        self.assertEqual(self.sent(), [])
        self.engine.state["stall"].set()
        waiting.join(30)

    def test_another_certificate_is_not_an_outage(self) -> None:
        self.check()
        (self.b.s.state / "engine.pem").write_text(self.ca)
        self.check(10)
        self.assertFalse(self.status()["engine_down"])

    def test_nothing_is_checked_while_there_is_no_grant(self) -> None:
        self.b.admin("DELETE", "/emergency/grants/billing")
        seen = len(self.engine.seen)
        self.engine_off()
        self.check(10)
        self.assertEqual(len(self.engine.seen), seen)
        self.assertFalse(self.status()["engine_down"])


class AroundTheProxy(Case):
    """Threat: going around the proxy."""

    def test_a_host_the_proxy_does_not_open_is_not_reached_at_all(self) -> None:
        self.outage()
        self.proxy.allowed.clear()
        before = len(self.provider.seen)
        self.assertEqual(self.code(), (502, "emergency_failed"))
        self.assertEqual(len(self.provider.seen), before)
        self.assertIn(f"localhost:{self.provider.port}", self.proxy.asked)

    def test_without_a_proxy_or_past_it_nothing_is_sent(self) -> None:
        self.outage()
        for change in ({"HTTPS_PROXY": "", "https_proxy": ""}, {"NO_PROXY": "localhost", "no_proxy": "localhost"}):
            with mock.patch.dict(os.environ, change):
                before = len(self.provider.seen)
                self.assertEqual(self.code(), (502, "emergency_failed"), change)
                self.assertEqual(len(self.provider.seen), before, change)

    def test_a_subscription_without_a_proxy_for_its_tool_is_not_used(self) -> None:
        self.assertTrue(self.e._proxied(self.b.gateway.backends["codex"]))
        self.b.gateway.s.passed_env.pop("HTTPS_PROXY")
        self.b.gateway.s.passed_env.pop("https_proxy")
        self.assertFalse(self.e._proxied(self.b.gateway.backends["codex"]))


class Budget(Case):
    """Threat: a compromised application spends credit."""

    def test_requests_tokens_and_time_are_limited(self) -> None:
        self.grant("billing", limits={"requests_per_hour": 2, "requests_per_incident": 3})
        self.outage()
        self.assertEqual([self.ask()[0] for _ in range(2)], [200, 200])
        self.assertEqual(self.code(), (429, "emergency_budget"))
        self.now += 3601
        self.assertEqual(self.ask()[0], 200)
        self.assertEqual(self.code(), (429, "emergency_budget"))  # three in this outage
        self.assertEqual(len(self.sent()), 3)
        self.grant("billing", limits={"tokens_per_incident": 10})
        self.assertEqual(self.code(), (429, "emergency_budget"))
        self.grant("billing", limits={"minutes_per_incident": 1})
        self.assertEqual(self.code(), (429, "emergency_budget"))
        self.assertEqual(len(self.sent()), 3)

    def test_a_long_answer_is_not_asked_for(self) -> None:
        self.grant("billing", limits={"answer_tokens": 50})
        self.outage()
        self.assertEqual(self.ask({**ASK, "max_tokens": 100000})[0], 200)
        self.assertEqual(self.sent()[-1]["max_tokens"], 50)

    def test_a_large_request_stays(self) -> None:
        self.outage()
        body = {"model": "local:high", "messages": [{"role": "user", "content": "x" * 40_000}]}
        self.assertEqual(self.code(body), (413, "emergency_too_large"))
        self.assertEqual(self.sent(), [])

    def test_one_switch_ends_every_grant_at_once(self) -> None:
        self.outage()
        self.assertEqual(self.ask()[0], 200)
        self.assertEqual(self.b.admin("POST", "/emergency", {"enabled": False})[0], 200)
        status, _, got = self.ask()
        self.assertGreaterEqual(status, 400)
        self.assertNotIn("x-fallback", got)
        self.assertEqual(len(self.sent()), 1)
        self.assertFalse(self.status()["active"])

    def test_a_restart_gives_no_new_budget(self) -> None:
        self.grant("billing", limits={"requests_per_incident": 1})
        self.outage()
        self.assertEqual(self.ask()[0], 200)
        again = emergency.Emergency(self.b.gateway, clock=lambda: self.now)
        self.b.gateway.emergency = again
        self.assertTrue(again.watch.down)
        self.assertEqual(self.code(), (429, "emergency_budget"))


class NothingLeaks(Case):
    """Threat: content in logs, status or errors."""

    def test_a_canary_is_nowhere_but_at_the_provider(self) -> None:
        log = io.StringIO()
        echo = {"error": {"message": f"cannot answer: {CANARY}"}}
        with redirect_stderr(log):
            self.outage()
            body = {"model": "local:high", "messages": [{"role": "user", "content": CANARY}]}
            self.assertEqual(self.ask(body)[0], 200)
            self.provider.state["fail"] = (500, echo)
            status, raw, _ = self.ask(body)
            self.assertEqual(status, 502)
            self.assertNotIn(CANARY.encode(), raw)
            self.assertEqual(self.ask({**body, CANARY: 1})[0], 422)
            self.assertEqual(self.ask({**body, "stop": f"password={CANARY}"})[0], 422)
        said = [log.getvalue(), json.dumps(self.b.admin("GET", "/status")[1]),
                json.dumps(self.b.admin("GET", "/errors")[1]), json.dumps(self.status()),
                (self.b.s.state / "emergency.json").read_text()]
        for text in said:
            self.assertNotIn(CANARY, text)
        self.assertIn("emergency client=billing alias=local:high to=vendor:gpt-test class=shareable bytes=", said[0])
        self.assertNotIn(self.key, "".join(said))


class Smuggled(Case):
    """Threat: tools or files smuggled in."""

    def test_every_field_that_carries_them_keeps_the_request_here(self) -> None:
        self.outage()
        function = {"name": "f", "parameters": {"type": "object"}}
        fields = (
            {"tools": [{"type": "function", "function": function}]}, {"tool_choice": "auto"},
            {"functions": [function]}, {"function_call": "auto"}, {"parallel_tool_calls": True},
            {"attachments": [{"file_id": "f"}]}, {"file_ids": ["f"]}, {"files": []}, {"audio": {"voice": "x"}},
            {"modalities": ["audio"]}, {"prediction": {"type": "content", "content": "x"}}, {"metadata": {"a": "b"}},
            {"store": True}, {"response_format": {"type": "json_schema", "json_schema": {}}}, {"web_search_options": {}},
            {"n": 3}, {"temperature": "hot"}, {"stop": [{"a": 1}]},
        )
        for extra in fields:
            self.assertEqual(self.code({**ASK, **extra}), (422, "emergency_content_refused"), extra)
        user = {"role": "user", "content": "Hi"}
        messages = (
            [{"role": "tool", "tool_call_id": "c", "content": "x"}],
            [{"role": "function", "name": "f", "content": "x"}],
            [{**user, "tool_calls": [{"id": "c", "type": "function", "function": {"name": "f"}}]}],
            [{**user, "function_call": {"name": "f"}}],
            [{**user, "audio": {"id": "a"}}],
            [{**user, "attachments": []}],
            [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:,x"}}]}],
            [{"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": "x"}}]}],
            [{"role": "user", "content": [{"type": "file", "file": {"file_data": "x"}}]}],
            [{"role": "user", "content": [{"type": "text", "text": "a", "file": {"file_data": "x"}}]}],
            [{"role": "user", "content": [{"type": "text", "text": {"nested": "x"}}]}],
            [{"role": "user", "content": {"type": "file"}}],
            ["just a string"],
        )
        for given in messages:
            self.assertEqual(self.code({"model": "local:high", "messages": given}),
                             (422, "emergency_content_refused"), given)
        self.assertEqual(self.sent(), [])

    def test_what_leaves_is_built_from_the_accepted_fields_only(self) -> None:
        self.outage()
        body = {"model": "local:high", "user": "alice", "temperature": 0.5,
                "messages": [{"role": "user", "name": "alice", "content": [{"type": "text", "text": "Hi"}]}]}
        self.assertEqual(self.ask(body)[0], 200)
        self.assertEqual(self.sent()[-1], {"model": "gpt-test", "temperature": 0.5, "max_tokens": 1024,
                                           "messages": [{"role": "user", "content": "Hi"}]})


class Removal(Case):
    """Threat: a grant outlives the application."""

    def test_switching_the_key_off_removes_its_grants(self) -> None:
        self.assertEqual(self.b.admin("DELETE", "/clients/billing")[0], 200)
        self.assertEqual(self.status()["grants"], [])
        again = self.client("billing")  # a new key of the same name inherits nothing
        self.assertEqual(self.status()["grants"], [])
        self.engine_off()
        self.check(10)
        self.assertGreaterEqual(self.ask(key=again)[0], 400)
        self.assertEqual(self.sent(), [])

    def test_removing_twice_is_no_error(self) -> None:
        self.assertEqual(self.b.admin("DELETE", "/emergency/grants/billing")[1], {"client": "billing", "revoked": True})
        self.assertEqual(self.b.admin("DELETE", "/emergency/grants/billing")[1], {"client": "billing", "revoked": False})


class Flapping(Case):
    """Threat: an engine that comes and goes."""

    def test_one_that_alternates_does_not_open_the_path(self) -> None:
        for n in range(40):
            self.engine.state["down"] = n % 2 == 0
            self.check()
        self.assertFalse(self.status()["engine_down"])

    def test_coming_back_takes_checks_time_and_a_real_answer(self) -> None:
        self.outage()
        since = self.status()["since"]
        for n in range(60):  # up and down again, again and again: one outage, not many
            self.engine.state["down"] = n % 3 == 0
            self.check()
        self.assertEqual((self.status()["engine_down"], self.status()["since"]), (True, since))
        self.engine.state["down"] = False
        self.engine.state["chat"] = 500  # health is fine, answers are not
        self.check(30)
        self.assertTrue(self.status()["engine_down"])
        del self.engine.state["chat"]
        self.check(emergency.GOODS)
        found = self.status()
        self.assertEqual((found["engine_down"], found["active"], found["last"]["since"]), (False, False, since))
        status, _, got = self.ask()
        self.assertEqual((status, "x-fallback" in got), (200, False))

    def test_an_outage_lasts_at_least_its_minimum(self) -> None:
        self.outage()
        self.engine.state["down"] = False
        self.check(emergency.GOODS, apart=1.0)
        self.assertTrue(self.status()["engine_down"])
        self.now += emergency.MIN_DOWN
        self.check()
        self.assertFalse(self.status()["engine_down"])


class WhatCanBeChosen(Case):
    def test_the_providers_with_their_hosts_and_models(self) -> None:
        found = {p["name"]: p for p in self.status()["available"]}
        self.assertEqual((found["vendor"]["class"], found["vendor"]["host"], found["vendor"]["ready"]),
                         ("cloud", "localhost", True))
        self.assertIn("vendor:gpt-test", found["vendor"]["models"])
        self.assertEqual((found["codex"]["class"], found["codex"]["host"], found["codex"]["models"]),
                         ("subscription", None, []))
        self.assertNotIn("available", self.b.admin("GET", "/status")[1]["emergency"])


class AskFirst(Case):
    def test_it_waits_for_a_person_and_the_answer_holds_for_this_outage_only(self) -> None:
        self.grant("billing", ask_first=True)
        self.assertEqual(self.b.admin("POST", "/emergency/approve", {"client": "billing", "alias": "local:high"})[0], 409)
        self.outage()
        self.assertEqual(self.code(), (503, "emergency_waiting"))
        self.assertEqual(self.status()["waiting"], [{"client": "billing", "alias": "local:high"}])
        self.assertEqual(self.b.admin("POST", "/emergency/approve", {"client": "billing", "alias": "local:high"})[0], 200)
        self.assertEqual(self.ask()[0], 200)
        self.engine.state["down"] = False
        self.now += emergency.MIN_DOWN
        self.check(emergency.GOODS)
        self.outage()
        self.assertEqual(self.code(), (503, "emergency_waiting"))


class Chain(Case):
    def test_the_next_one_is_tried_in_order(self) -> None:
        self.approve("codex")  # approved, but nobody is signed in: it is passed over
        self.grant("billing", chain=["codex:default", "vendor:gpt-test"])
        self.outage()
        status, _, got = self.ask()
        self.assertEqual((status, got["x-model-resolved"]), (200, "vendor:gpt-test"))

    def test_a_stream_is_passed_on(self) -> None:
        self.outage()
        status, raw, got = self.ask({**ASK, "stream": True})
        self.assertEqual((status, got["x-fallback"]), (200, "emergency"), raw)


class Commands(Case):
    def run_cli(self, *argv: str) -> tuple[int, dict]:
        out = io.StringIO()
        env = {**self.b.env, "GATEWAY_CONTROL_HOST": "127.0.0.1"}
        with mock.patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli.main(list(argv))
        return code, json.loads(out.getvalue())

    def test_what_an_orchestrator_runs(self) -> None:
        self.assertEqual(self.run_cli("emergency-provider-remove", "--", "vendor")[1]["providers"], [])
        self.assertEqual(self.run_cli("emergency-provider", "--", "vendor")[1]["providers"], ["vendor"])
        code, found = self.run_cli("emergency-grant", "--alias", "local:low", "--to", "vendor:gpt-test", "--redact",
                                   "--ask-first", "--limit", "requests_per_hour=5", "--", "billing")
        self.assertEqual(code, 0, found)
        grant = next(g for g in found["grants"] if g["alias"] == "local:low")
        self.assertEqual((grant["secrets"], grant["ask_first"], grant["limits"]["requests_per_hour"]),
                         ("redact", True, 5))
        self.assertEqual(self.run_cli("emergency-off")[1]["enabled"], False)
        self.assertEqual(self.run_cli("emergency-on")[1]["enabled"], True)
        self.assertEqual(self.run_cli("emergency-revoke", "--", "billing")[1], {"client": "billing", "revoked": True})
        self.assertEqual(self.run_cli("emergency-status")[1]["grants"], [])
        for argv in (["emergency-status", "x"], ["emergency-revoke"], ["emergency-grant", "--", "billing"],
                     ["emergency-grant", "--alias", "local:low", "--limit", "x", "--", "billing"]):
            self.assertEqual(self.run_cli(*argv)[0], 2, argv)

    def test_a_file_that_cannot_be_read_stops_the_start(self) -> None:
        (self.b.s.state / "emergency.json").write_text("{")
        with self.assertRaises(emergency.Invalid):
            emergency.Emergency(self.b.gateway)


if __name__ == "__main__":
    unittest.main()
