"""The gateway with stand-ins for everything it talks to: the three command-line tools
(tests/fake_gateway/codex, agy, ollama), the engine and the cloud providers
(tests/fake_gateway/servers.py). Real HTTPS on loopback, real processes; no network
and no accounts.
"""

import io
import json
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FAKES = ROOT / "tests" / "fake_gateway"
sys.path[:0] = [str(ROOT), str(FAKES)]

import servers  # noqa: E402
from gateway import cli, cloud, settings, subscription, tools  # noqa: E402
from gateway.server import Gateway, run_in_thread, serve  # noqa: E402
from inference import certs  # noqa: E402
from inference.config import Invalid  # noqa: E402

KEY = "k" * 40
ADMIN = "a" * 40
SECRET = "s" * 40
TOOL = [{"type": "function", "function": {"name": "hosts", "description": "List hosts",
                                          "parameters": {"type": "object", "properties": {}}}}]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def refuses_tools(status: int, text: str) -> bool:
    """OpsTend's `_refuses_tools` (src/opstend/zorec/providers.py), as it is."""
    return status in (400, 404, 422, 501) and "tool" in text.lower()


def tls(folder: Path) -> certs.Store:
    store = certs.Store(folder)
    certs.ensure(store, ["127.0.0.1", "localhost"])
    return store


class Running:
    """A gateway with the stand-ins, on loopback, in a temporary data folder."""

    def __init__(self, **env: str) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        catalog = self.data / "catalog.json"
        catalog.write_text(json.dumps({"models": [{"name": "glm-5.4"}, {"name": "gpt-oss:120b"}]}))
        self.env = {
            "GATEWAY_API_KEY": KEY,
            "GATEWAY_ADMIN_PASSWORD": ADMIN,
            "GATEWAY_SECRET_KEY": SECRET,
            "GATEWAY_NAMES": "192.0.2.10",
            "GATEWAY_DATA": str(self.data),
            "GATEWAY_PORT": str(free_port()),
            "GATEWAY_HOST": "127.0.0.1",
            "GATEWAY_CODEX": str(FAKES / "codex"),
            "GATEWAY_AGY": str(FAKES / "agy"),
            "GATEWAY_OLLAMA": str(FAKES / "ollama"),
            "GATEWAY_OLLAMA_PORT": str(free_port()),
            "GATEWAY_OLLAMA_CATALOG": catalog.as_uri(),
            "PATH": os.environ["PATH"],
            **env,
        }
        self.s = settings.load(self.env)
        store = cli.Supervisor(self.s).prepare()
        self.gateway = Gateway(self.s)
        for backend in self.gateway.backends.values():
            backend.prepare()
        self.ca = store.ca
        self.server = serve(self.gateway, str(store.cert), str(store.key))
        run_in_thread(self.server)
        context = ssl.create_default_context(cafile=str(store.ca))
        context.check_hostname = False
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
        )

    def call(self, method: str, path: str, body: object = None, key: str | None = KEY,
             headers: dict | None = None) -> tuple[int, dict]:
        status, raw, _ = self.raw(method, path, body, key, headers)
        return status, json.loads(raw)

    def admin(self, method: str, path: str, body: object = None) -> tuple[int, dict]:
        return self.call(method, "/admin/v1" + path, body, key=ADMIN)

    def raw(self, method: str, path: str, body: object = None, key: str | None = KEY,
            headers: dict | None = None) -> tuple[int, bytes, dict]:
        sent = {"content-type": "application/json", **(headers or {})}
        if key is not None:
            sent["authorization"] = f"Bearer {key}"
        request = urllib.request.Request(
            f"https://127.0.0.1:{self.s.port}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers=sent,
            method=method,
        )
        try:
            with self.opener.open(request, timeout=60) as answer:
                return answer.status, answer.read(), {k.lower(): v for k, v in answer.headers.items()}
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), {k.lower(): v for k, v in exc.headers.items()}

    def chat(self, model: str, **more: object) -> tuple[int, dict]:
        return self.call("POST", "/v1/chat/completions",
                         {"model": model, "messages": [{"role": "system", "content": "Be brief."},
                                                       {"role": "user", "content": "Ping"}], **more})

    def ids(self, scope: str = "cloud") -> list[str]:
        return [m["id"] for m in self.call("GET", f"/v1/models?scope={scope}")[1]["data"] if not m.get("alias")]

    def aliases(self, scope: str = "cloud") -> dict[str, str]:
        listed = self.call("GET", f"/v1/models?scope={scope}")[1]["data"]
        return {m["id"]: m["resolves_to"] for m in listed if m.get("alias")}

    def state(self, backend: str) -> dict:
        found = self.admin("GET", "/subscriptions")[1]["subscriptions"]
        return next(b for b in found if b["name"] == backend)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.gateway.stop()
        self.tmp.cleanup()


class GatewayCase(unittest.TestCase):
    env: dict[str, str] = {}

    def setUp(self) -> None:
        self.b = Running(**self.env)
        self.addCleanup(self.b.close)

    def wait(self, predicate, seconds: float = 20) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if predicate():
                return
            time.sleep(0.1)
        self.fail("waited in vain")


# -- settings, parsing, pins -------------------------------------------------------------------


class Settings(unittest.TestCase):
    base = {"GATEWAY_API_KEY": KEY, "GATEWAY_ADMIN_PASSWORD": ADMIN, "GATEWAY_SECRET_KEY": SECRET}

    def test_three_different_secrets_are_required(self) -> None:
        with self.assertRaisesRegex(Invalid, "GATEWAY_API_KEY"):
            settings.load({})
        with self.assertRaisesRegex(Invalid, "GATEWAY_API_KEY"):
            settings.load({**self.base, "GATEWAY_API_KEY": "short"})
        with self.assertRaisesRegex(Invalid, "GATEWAY_ADMIN_PASSWORD"):
            settings.load({**self.base, "GATEWAY_ADMIN_PASSWORD": ""})
        with self.assertRaisesRegex(Invalid, "must differ"):
            settings.load({**self.base, "GATEWAY_ADMIN_PASSWORD": KEY})
        s = settings.load(self.base)
        self.assertEqual((s.port, s.default_scope, s.key_scope, s.engines), (9445, "local", "cloud", ()))

    def test_a_secret_may_come_from_a_file(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".key") as fh:
            fh.write(KEY + "\n")
            fh.flush()
            found = settings.load({**self.base, "GATEWAY_API_KEY": "", "GATEWAY_API_KEY_FILE": fh.name})
            self.assertEqual(found.api_key, KEY)

    def test_the_rest_is_checked(self) -> None:
        for name, value in (("GATEWAY_NAMES", "a b"), ("GATEWAY_BACKENDS", "codex,claude"),
                            ("GATEWAY_DEFAULT_SCOPE", "everything"), ("GATEWAY_ENGINE_URL", "http://engine:9444")):
            with self.assertRaisesRegex(Invalid, name):
                settings.load({**self.base, name: value})
        with self.assertRaisesRegex(Invalid, "GATEWAY_ENGINE_KEY"):
            settings.load({**self.base, "GATEWAY_ENGINE_URL": "https://engine:9444"})

    def test_no_subscription_backend_at_all(self) -> None:
        self.assertEqual(settings.load({**self.base, "GATEWAY_BACKENDS": ""}).backends, ())
        self.assertEqual(settings.load({**self.base, "GATEWAY_BACKENDS": " ollama "}).backends, ("ollama",))

    def test_only_proxy_and_locale_reach_the_tools(self) -> None:
        s = settings.load({**self.base, "HTTPS_PROXY": "http://egress:3128", "PATH": "/usr/bin", "OTHER": "x"})
        self.assertEqual(s.passed_env, {"HTTPS_PROXY": "http://egress:3128", "PATH": "/usr/bin"})


class Parsing(unittest.TestCase):
    def test_codex_device_code(self) -> None:
        # The text of codex-rs/login/src/device_code_auth.rs at rust-v0.167.0, with its colours.
        shown = ("\nWelcome to Codex [v\x1b[90m0.167.0\x1b[0m]\n\nFollow these steps to sign in with ChatGPT using "
                 "device code authorization:\n\n1. Open this link in your browser and sign in to your account\n   "
                 "\x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\n\n2. Enter this one-time code \x1b[90m(expires "
                 "in 15 minutes)\x1b[0m\n   \x1b[94mWXYZ-98765\x1b[0m\n")
        self.assertEqual(subscription.device_code(shown),
                         {"url": "https://auth.openai.com/codex/device", "code": "WXYZ-98765", "expires_in": 900})
        self.assertIsNone(subscription.device_code("Welcome to Codex\n"))

    def test_google_address(self) -> None:
        self.assertEqual(subscription.google_address("see https://antigravity.google/docs then "
                                                     "\x1b[4mhttps://accounts.google.com/o/oauth2/v2/auth?x=1\x1b[0m"),
                         {"url": "https://accounts.google.com/o/oauth2/v2/auth?x=1"})
        self.assertIsNone(subscription.google_address("https://antigravity.google/docs"))

    def test_ollama_cloud_names(self) -> None:
        self.assertEqual(subscription.cloud_name("glm-5.4"), "glm-5.4:cloud")
        self.assertEqual(subscription.cloud_name("gpt-oss:120b"), "gpt-oss:120b-cloud")
        self.assertEqual(subscription.cloud_name("gpt-oss:120b-cloud"), "gpt-oss:120b-cloud")

    def test_a_conversation_becomes_one_prompt(self) -> None:
        text = subscription.prompt([{"role": "system", "content": "Rules."},
                                    {"role": "user", "content": [{"type": "text", "text": "Hi"},
                                                                 {"type": "image_url", "image_url": {}}]},
                                    {"role": "assistant", "content": "Hello"}])
        self.assertIn("[System]\nRules.", text)
        self.assertIn("[User]\nHi\n[image_url left out", text)
        self.assertTrue(text.endswith("[Assistant]\nHello\n\n[Assistant]"))

    def test_openai_to_anthropic_and_back(self) -> None:
        body = {"messages": [{"role": "system", "content": "Rules."}, {"role": "user", "content": "Hosts?"},
                             {"role": "assistant", "content": None, "tool_calls": [
                                 {"id": "c1", "type": "function", "function": {"name": "hosts", "arguments": "{}"}}]},
                             {"role": "tool", "tool_call_id": "c1", "content": "a, b"},
                             {"role": "user", "content": "Thanks"}],
                "tools": TOOL, "tool_choice": "required", "max_tokens": 50, "stop": "END"}
        sent = cloud.to_anthropic(body, "claude-x")
        self.assertEqual(sent["system"], "Rules.")
        self.assertEqual([m["role"] for m in sent["messages"]], ["user", "assistant", "user"])
        self.assertEqual(sent["messages"][1]["content"], [{"type": "tool_use", "id": "c1", "name": "hosts", "input": {}}])
        self.assertEqual(sent["messages"][2]["content"][0],
                         {"type": "tool_result", "tool_use_id": "c1", "content": "a, b"})
        self.assertEqual(sent["messages"][2]["content"][1], {"type": "text", "text": "Thanks"})
        self.assertEqual(sent["tools"][0]["input_schema"], TOOL[0]["function"]["parameters"])
        self.assertEqual((sent["tool_choice"], sent["max_tokens"], sent["stop_sequences"]), ({"type": "any"}, 50, ["END"]))
        back = cloud.from_anthropic({"content": [{"type": "text", "text": "x"},
                                                 {"type": "tool_use", "id": "t", "name": "hosts", "input": {"a": 1}}],
                                     "stop_reason": "tool_use", "usage": {"input_tokens": 1, "output_tokens": 2}}, "a:b")
        choice = back["choices"][0]
        self.assertEqual((choice["finish_reason"], choice["message"]["content"]), ("tool_calls", "x"))
        self.assertEqual(json.loads(choice["message"]["tool_calls"][0]["function"]["arguments"]), {"a": 1})
        self.assertEqual(back["usage"]["total_tokens"], 3)

    def test_openai_to_ollama_and_back(self) -> None:
        sent = cloud.to_ollama({"messages": [{"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "function": {"name": "hosts", "arguments": "{\"x\": 1}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"}], "max_tokens": 9, "tools": TOOL}, "m")
        self.assertEqual(sent["messages"][0]["tool_calls"], [{"function": {"name": "hosts", "arguments": {"x": 1}}}])
        self.assertEqual(sent["messages"][1]["tool_name"], "hosts")
        self.assertEqual((sent["options"], sent["stream"]), ({"num_predict": 9}, False))
        back = cloud.from_ollama({"message": {"content": "", "tool_calls": [{"function": {"name": "h", "arguments": {}}}]},
                                  "done_reason": "stop"}, "x:m")
        self.assertEqual(back["choices"][0]["finish_reason"], "tool_calls")

    def test_keys_are_sealed(self) -> None:
        sealed = cloud.Sealed(SECRET)
        value = sealed.seal("sk-secret", "anthropic")
        self.assertNotIn("sk-secret", value)
        self.assertEqual(sealed.open(value, "anthropic"), "sk-secret")
        with self.assertRaisesRegex(ValueError, "cannot be decrypted"):
            sealed.open(value, "openai")  # bound to its connection
        with self.assertRaisesRegex(ValueError, "cannot be decrypted"):
            cloud.Sealed("t" * 40).open(value, "anthropic")

    def test_the_pins(self) -> None:
        found = tools.pins()
        self.assertEqual(found["codex"]["release"], "rust-v0.167.0")
        self.assertEqual(found["codex"]["files"]["amd64"]["sha256"],
                         "9d64836106d5b374e90ee4454c7ebcde7ca7106558bd7e41a34b9f26ebda251a")
        for name, entry in found.items():
            self.assertLessEqual(entry["published"], "2026-11-20", name)  # two weeks before it was chosen
            for arch in ("amd64", "arm64"):
                file = entry["files"][arch]
                self.assertRegex(file["sha256"], r"^[0-9a-f]{64}$")
                self.assertTrue(file["url"].startswith("https://github.com/"), name)
                self.assertGreater(file["size"], 100_000)
        self.assertEqual(tools.pin("codex", "x86_64").member, "codex-x86_64-unknown-linux-musl")
        self.assertEqual(tools.pin("ollama", "aarch64").arch, "arm64")
        with self.assertRaises(ValueError):
            tools.arch("riscv64")


class Archives(unittest.TestCase):
    def test_only_the_named_file_is_taken(self) -> None:
        import tarfile

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "tool").write_text("#!/bin/sh\n")
            (work / "other").write_text("x")
            with tarfile.open(work / "a.tar.gz", "w:gz") as tar:
                tar.add(work / "other", "bin/other")
                tar.add(work / "tool", "bin/tool")
            tools.unpack(work / "a.tar.gz", "bin/tool", work / "out" / "tool")
            self.assertEqual((work / "out" / "tool").read_text(), "#!/bin/sh\n")
            self.assertEqual(sorted(p.name for p in (work / "out").iterdir()), ["tool"])
            with self.assertRaisesRegex(RuntimeError, "no bin/missing"):
                tools.unpack(work / "a.tar.gz", "bin/missing", work / "out" / "x")


# -- keys, scopes, the management API -----------------------------------------------------------


class Keys(GatewayCase):
    def test_health_needs_no_key_and_says_nothing_else(self) -> None:
        self.assertEqual(self.b.call("GET", "/health", key=None), (200, {"status": "ok"}))

    def test_the_model_api_needs_the_client_key(self) -> None:
        for method, path, body in (("GET", "/v1/models", None), ("POST", "/v1/chat/completions", {})):
            for key in (None, "wrong" * 10, KEY + "x", "", ADMIN):
                status, found = self.b.call(method, path, body, key=key)
                self.assertEqual((status, found["error"]["code"]), (401, "invalid_api_key"), (path, key))
        self.assertEqual(self.b.call("GET", "/v1/models")[0], 200)

    def test_the_management_api_needs_the_admin_password(self) -> None:
        for key in (None, KEY, "x" * 40):
            status, found = self.b.call("GET", "/admin/v1/status", key=key)
            self.assertEqual((status, found["error"]["code"]), (401, "invalid_admin_password"), key)
        self.assertEqual(self.b.admin("GET", "/status")[0], 200)
        status, raw, _ = self.b.raw("GET", "/admin/v1/openapi.json", key=None)
        self.assertEqual((status, json.loads(raw)["openapi"][:2]), (200, "3."))

    def test_every_route_needs_its_own_credential(self) -> None:
        """Every operation of gateway/openapi.json: the model API takes only the client's
        key, the management API only the admin password (or the page's session).
        """
        document = json.loads((ROOT / "gateway" / "openapi.json").read_text())
        public = {("GET", "/health"), ("GET", "/admin/v1/openapi.json"), ("POST", "/admin/v1/session"),
                  ("DELETE", "/admin/v1/session")}  # fmt: skip
        checked = 0
        for template, operations in document["paths"].items():
            path = template.replace("{id}", "local%3Ax").replace("{backend}", "codex").replace("{name}", "app")
            for method in (m.upper() for m in operations if m in ("get", "post", "delete")):
                if (method, template) in public:
                    self.assertEqual(operations[method.lower()].get("security"),
                                     [] if template != "/admin/v1/session" or method == "POST" else [{"session": []}])
                    continue
                admin = template.startswith("/admin/")
                wrong = (None, "", "x" * 40, KEY if admin else ADMIN, SECRET)
                for key in wrong:
                    status, found = self.b.call(method, path, {} if method == "POST" else None, key=key)
                    code = "invalid_admin_password" if admin else "invalid_api_key"
                    self.assertEqual((status, found["error"]["code"]), (401, code), (method, template, key))
                if method == "GET":  # the route exists
                    status, found = self.b.call(method, path, key=ADMIN if admin else KEY)
                    self.assertNotEqual(found.get("error", {}).get("code"), "not_found", (method, template))
                checked += 1
        self.assertGreater(checked, 20)
        for method in ("PUT", "PATCH"):
            self.assertNotEqual(self.b.raw(method, "/admin/v1/status", key=ADMIN)[0], 200)

    def test_sign_ins_and_keys_are_for_the_gateway_s_user_only(self) -> None:
        for backend in ("codex", "gemini", "ollama"):
            self.assertEqual(self.b.s.home(backend).stat().st_mode & 0o777, 0o700, backend)
        for folder in (self.b.s.state, self.b.s.tools, self.b.s.tls):
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700, folder)
        # What a tool writes into its home is not readable by others (the umask).
        made = self.b.s.home("gemini") / "written-by-a-tool"
        made.write_text("x")
        self.assertEqual(made.stat().st_mode & 0o077, 0)

    def test_the_page_session(self) -> None:
        status, raw, headers = self.b.raw("POST", "/admin/v1/session", {"password": "wrong"}, key=None)
        self.assertEqual(status, 401)
        status, raw, headers = self.b.raw("POST", "/admin/v1/session", {"password": ADMIN}, key=None)
        self.assertEqual(status, 200)
        cookie = headers["set-cookie"]
        for part in ("HttpOnly", "Secure", "SameSite=Strict"):
            self.assertIn(part, cookie)
        session = {"cookie": cookie.split(";")[0]}
        self.assertEqual(self.b.call("GET", "/admin/v1/status", key=None, headers=session)[0], 200)
        # A change needs the page's header, which a form of another site cannot send.
        status, found = self.b.call("POST", "/admin/v1/connections", {}, key=None, headers=session)
        self.assertEqual((status, found["error"]["code"]), (403, "csrf"))
        status, found = self.b.call("POST", "/admin/v1/connections", {}, key=None,
                                    headers={**session, "x-gateway-ui": "1"})
        self.assertEqual(status, 400)
        self.assertEqual(self.b.call("GET", "/v1/models", key=None, headers=session)[0], 401)
        self.b.raw("DELETE", "/admin/v1/session", key=None, headers=session)
        self.assertEqual(self.b.call("GET", "/admin/v1/status", key=None, headers=session)[0], 401)

    def test_the_page_is_served_with_a_strict_policy(self) -> None:
        status, raw, headers = self.b.raw("GET", "/ui/", key=None)
        self.assertEqual(status, 200)
        self.assertIn("default-src 'none'", headers["content-security-policy"])
        self.assertIn(b"<html lang=\"en\">", raw)
        self.assertEqual(self.b.raw("GET", "/ui/../server.py", key=None)[0], 404)
        for name in ("app.js", "app.css"):
            status, raw, headers = self.b.raw("GET", f"/ui/{name}", key=None)
            self.assertEqual(status, 200, name)
        page = (ROOT / "gateway" / "ui" / "index.html").read_text()
        script = (ROOT / "gateway" / "ui" / "app.js").read_text()
        self.assertNotIn("style=", page)  # the policy allows no inline style or script
        self.assertNotRegex(page, r"<script>")
        self.assertNotIn("innerHTML", script)  # no HTML is made from data

    def test_nothing_signed_in_offers_nothing(self) -> None:
        self.assertEqual(self.b.ids(), [])
        status, found = self.b.chat("codex:default")
        self.assertEqual(status, 503)
        self.assertIn("sign in first", found["error"]["message"])
        self.assertFalse(refuses_tools(status, json.dumps(found)))
        status, found = self.b.chat("claude:x")
        self.assertEqual((status, found["error"]["code"]), (404, "model_not_found"))
        status, found = self.b.chat("subscription:high")
        self.assertEqual((status, found["error"]["code"]), (503, "alias_unresolved"))
        self.assertEqual(self.b.aliases(), {})
        self.assertFalse(refuses_tools(status, json.dumps(found)))

    def test_requests_are_checked(self) -> None:
        self.assertEqual(self.b.call("POST", "/v1/chat/completions", {"model": "codex"})[0], 400)
        self.assertEqual(self.b.call("POST", "/v1/chat/completions", {"messages": [{"role": "user"}]})[0], 400)
        self.assertEqual(self.b.call("GET", "/v1/nothing")[0], 404)
        self.assertEqual(self.b.call("GET", "/v1/models?scope=all")[0], 400)
        self.assertEqual(self.b.admin("POST", "/subscriptions/claude/sign-in")[0], 404)
        # A name a command line tool would read as an option never reaches it.
        status, found = self.b.chat("codex:--dangerously-bypass-approvals-and-sandbox")
        self.assertEqual((status, found["error"]["code"]), (400, "invalid_model"))

    def test_the_connection_without_a_model_still_names_address_and_authority(self) -> None:
        found = cli.connection(self.b.s, cli.Client(self.b.s))
        self.assertEqual((found["api"], found["url"], found["models"]), ("openai", f"https://192.0.2.10:{self.b.s.port}/v1", []))
        self.assertEqual(found["ca_pem"], self.b.ca.read_text())
        self.assertIn("no model yet", found["note"])


# -- local -------------------------------------------------------------------------------------


class Framing(GatewayCase):
    """An answer given before the request's body was read must not leave that body on the
    connection, where it would be taken for the next request."""

    def exchange(self, head: str, body: bytes, after: bytes = b"") -> bytes:
        context = ssl.create_default_context(cafile=str(self.b.ca))
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        with socket.create_connection(("127.0.0.1", self.b.s.port), timeout=10) as plain:
            with context.wrap_socket(plain, server_hostname="127.0.0.1") as tls_socket:
                tls_socket.sendall(f"{head}content-length: {len(body)}\r\n\r\n".encode() + body + after)
                received = b""
                tls_socket.settimeout(3)
                try:
                    while chunk := tls_socket.recv(65536):
                        received += chunk
                except (TimeoutError, ssl.SSLError, ConnectionError):
                    pass
        return received

    def test_an_early_refusal_does_not_answer_the_body(self) -> None:
        inner = b"GET /health HTTP/1.1\r\nhost: x\r\n\r\n"
        for head in ("POST /v1/chat/completions HTTP/1.1\r\nhost: x\r\nauthorization: Bearer wrong\r\n",
                     "POST /admin/v1/clients HTTP/1.1\r\nhost: x\r\n",
                     "POST /nowhere HTTP/1.1\r\nhost: x\r\n",
                     "GET /health HTTP/1.1\r\nhost: x\r\n"):
            received = self.exchange(head, inner)
            self.assertEqual(received.count(b"HTTP/1.1 "), 1, (head, received))
            self.assertIn(b"connection: close", received.lower(), head)

    def test_a_body_that_was_read_keeps_the_connection(self) -> None:
        """An answer of 200 after a body that was read keeps the connection; any refusal closes it."""
        body = json.dumps({"name": "framing"}).encode()
        received = self.exchange(f"POST /admin/v1/clients HTTP/1.1\r\nhost: x\r\nauthorization: Bearer {ADMIN}\r\n",
                                 body, b"GET /health HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n")
        self.assertEqual(received.count(b"HTTP/1.1 "), 2, received)
        self.assertEqual(received.count(b"HTTP/1.1 200 "), 2, received)

    def test_a_refusal_closes_the_connection_even_when_its_body_was_read(self) -> None:
        body = json.dumps({"model": "codex"}).encode()
        received = self.exchange(f"POST /v1/chat/completions HTTP/1.1\r\nhost: x\r\nauthorization: Bearer {KEY}\r\n",
                                 body, b"GET /health HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n")
        self.assertEqual(received.count(b"HTTP/1.1 "), 1, received)
        self.assertIn(b"HTTP/1.1 400 ", received)
        self.assertIn(b"connection: close", received.lower())


class Local(GatewayCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = tls(Path(self.tmp.name))
        self.engine = servers.Fake(servers.Engine, self.store.cert, self.store.key)
        self.engine.state["authority"] = self.store.ca.read_text()
        self.addCleanup(self.engine.close)
        self.env = {"GATEWAY_ENGINE_URL": f"https://localhost:{self.engine.port}",
                    "GATEWAY_ENGINE_CONTROL_PORT": str(self.engine.port),
                    "GATEWAY_ENGINE_KEY": servers.Engine.KEY, "GATEWAY_BACKENDS": "codex"}
        super().setUp()

    def test_scope_and_fields(self) -> None:
        listed = self.b.call("GET", "/v1/models")[1]
        self.assertEqual(listed["scope"], "local")
        self.assertEqual([m["id"] for m in listed["data"]],
                         ["local:qwen3-0.6b", "local:smollm2-135m-q3", "local:high", "local:medium", "local:low"])
        first = listed["data"][0]
        self.assertEqual({k: first[k] for k in ("object", "class", "backend", "loaded", "tools", "default")},
                         {"object": "model", "class": "local", "backend": "engine", "loaded": True, "tools": False,
                          "default": True})
        self.assertEqual(first["context_tokens"], 4096)  # from the model table
        self.assertGreater(first["memory_mb"], 0)
        self.assertGreater(first["size_bytes"], 1_000_000)
        self.assertEqual((first["in_aliases"], first["visible"]), (True, True))
        self.assertEqual(set(first["scores"]), {"performance", "price", "price_performance"})
        self.assertTrue(self.engine.seen[0]["headers"]["authorization"].endswith(servers.Engine.KEY))

    def test_answers_with_tools_and_streaming(self) -> None:
        status, found = self.b.chat("local:qwen3-0.6b", tools=TOOL)
        self.assertEqual(status, 200, found)
        self.assertEqual(found["model"], "local:qwen3-0.6b")
        self.assertEqual(found["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "hosts")
        self.assertEqual(self.engine.seen[-1]["body"]["model"], "qwen3-0.6b")
        status, raw, _ = self.b.raw("POST", "/v1/chat/completions",
                                    {"model": "local:qwen3-0.6b", "stream": True, "messages": [{"role": "user", "content": "x"}]})
        self.assertIn(b'"model": "local:qwen3-0.6b"', raw)
        self.assertEqual(self.b.chat("local:")[0], 404)
        self.assertEqual(self.b.chat("local:none")[0], 404)

    def test_switching(self) -> None:
        status, found = self.b.admin("POST", "/models/local:smollm2-135m-q3/load")
        self.assertEqual((status, found), (200, {"id": "local:smollm2-135m-q3", "state": "loaded"}))
        loaded = {m["id"]: m["loaded"] for m in self.b.call("GET", "/v1/models")[1]["data"] if not m.get("alias")}
        self.assertEqual(loaded, {"local:qwen3-0.6b": False, "local:smollm2-135m-q3": True})
        self.assertEqual(self.b.aliases("local")["local:high"], "local:smollm2-135m-q3")  # loaded models only
        self.assertEqual(self.b.admin("POST", "/models/local:smollm2-135m-q3/unload")[1]["state"], "unloaded")
        self.assertEqual(self.b.admin("POST", "/models/local:missing/load")[0], 404)
        self.assertEqual(self.b.admin("POST", "/models/codex:default/load")[0], 400)
        self.assertEqual(self.b.call("POST", "/admin/v1/models/local:qwen3-0.6b/load", {}, key=KEY)[0], 401)

    def test_downloads_through_the_engine(self) -> None:
        found = self.b.admin("GET", "/local/models")[1]
        listed = {m["id"]: m for m in found["models"]}
        self.assertEqual(found["memory_mb"], 8192)
        self.assertEqual((listed["local:qwen3-0.6b"]["state"], listed["local:qwen3.5-4b"]["state"]),
                         ("loaded", "not offered"))
        self.assertFalse(listed["local:qwen3.6-35b-a3b"]["fits"])
        status, found = self.b.admin("POST", "/local/models", {"id": "local:qwen3.5-4b"})
        self.assertEqual((status, found["id"], found["state"]), (200, "local:qwen3.5-4b", "downloading"))
        self.assertIn("local:qwen3.5-4b", self.b.ids("local"))
        self.assertEqual(self.b.admin("POST", "/local/models", {"id": "nothing"})[0], 404)
        self.assertEqual(self.b.admin("DELETE", "/local/models/local:qwen3.5-4b")[0], 200)
        self.assertNotIn("local:qwen3.5-4b", self.b.ids("local"))
        self.assertEqual(self.b.call("GET", "/admin/v1/local/models", key=KEY)[0], 401)

    def test_a_file_of_hugging_face_goes_to_the_engine_which_checks_it(self) -> None:
        found = self.b.admin("GET", "/local/models")[1]
        self.assertIn("after the end", found["refused"]["local:evil"]["error"])
        self.assertEqual(self.b.admin("GET", "/local/templates")[1]["templates"][0]["name"], "chatml")
        asked = {"repository": "owner/repo", "file": "pytorch_model.bin", "template": "chatml", "secret": "x"}
        status, found = self.b.admin("POST", "/local/models", asked)
        self.assertEqual(status, 400)
        self.assertIn("only GGUF", found["error"]["message"])
        status, found = self.b.admin("POST", "/local/models", {**asked, "file": "m.gguf", "id": "local:mine"})
        self.assertEqual((status, found["id"], found["pinned"]["size"]), (200, "local:mine", 10))
        self.assertEqual(self.engine.state["hub"], {"repository": "owner/repo", "file": "m.gguf", "template": "chatml",
                                                       "id": "mine"})  # only the fields it knows  # fmt: skip

    def restart_engine(self, store: certs.Store) -> None:
        self.engine.close()
        self.engine = servers.Fake(servers.Engine, store.cert, store.key)
        if store.ca.exists():
            self.engine.state["authority"] = store.ca.read_text()
        self.addCleanup(self.engine.close)
        self.b.gateway.engine.members[0].port = self.engine.port
        self.b.gateway.engine.members[0]._state = None

    def test_the_engine_certificate_is_kept(self) -> None:
        self.b.ids()
        pinned = (self.b.s.state / "engine.pem").read_text()
        # The engine comes back with another certificate (its state was reset).
        self.restart_engine(tls(Path(self.tmp.name) / "other"))
        status, found = self.b.chat("local:qwen3-0.6b")
        self.assertEqual((status, found["error"]["code"]), (502, "engine_untrusted"))
        self.assertEqual(self.b.ids(), [])
        self.assertEqual((self.b.s.state / "engine.pem").read_text(), pinned)
        self.assertEqual(self.b.admin("POST", "/engine/trust")[0], 200)
        self.assertEqual(self.b.chat("local:qwen3-0.6b")[0], 200)

    def test_a_renewed_engine_certificate_is_trusted_by_its_authority(self) -> None:
        self.assertEqual(self.b.chat("local:qwen3-0.6b")[0], 200)
        self.assertEqual((self.b.s.state / "engine-ca.pem").read_text(), self.store.ca.read_text())
        certs.ensure(self.store, ["127.0.0.1", "localhost"], renew=True)  # same authority, new key
        self.restart_engine(self.store)
        self.assertEqual(self.b.chat("local:qwen3-0.6b")[0], 200)
        self.assertEqual((self.b.s.state / "engine.pem").read_text(), self.store.cert.read_text())

    def test_a_certificate_near_its_end_is_not_replaced_by_any_other(self) -> None:
        self.engine.state.pop("authority")  # an engine that does not name its authority
        certs.issue(self.store, "IP:127.0.0.1,DNS:localhost", days=30)
        self.restart_engine(self.store)
        self.engine.state.pop("authority")
        self.assertEqual(self.b.chat("local:qwen3-0.6b")[0], 200)
        stranger = certs.Store(Path(self.tmp.name) / "stranger")
        stranger.folder.mkdir()
        certs.make_ca(stranger)
        certs.issue(stranger, "IP:127.0.0.1,DNS:localhost")
        self.restart_engine(stranger)
        status, found = self.b.chat("local:qwen3-0.6b")
        self.assertEqual((status, found["error"]["code"]), (502, "engine_untrusted"))
        self.assertEqual((self.b.s.state / "engine.pem").read_text(), self.store.cert.read_text())

    def test_status_names_the_engine(self) -> None:
        found = self.b.admin("GET", "/status")[1]
        self.assertTrue(found["engine"]["ready"])
        self.assertEqual(found["scopes"], {"default": "local", "key": "cloud"})


class KeyScope(GatewayCase):
    env = {"GATEWAY_KEY_SCOPE": "local", "GATEWAY_BACKENDS": "codex"}

    def test_a_limited_key(self) -> None:
        self.assertEqual(self.b.call("GET", "/v1/models?scope=cloud")[1]["scope"], "local")
        status, found = self.b.chat("codex:default")
        self.assertEqual((status, found["error"]["code"]), (403, "model_not_allowed"))


# -- cloud -------------------------------------------------------------------------------------


class Cloud(GatewayCase):
    env = {"GATEWAY_BACKENDS": "codex"}

    def setUp(self) -> None:
        super().setUp()
        store = tls(self.b.data / "provider")
        self.provider_pair = (store.cert, store.key)
        self.provider = servers.Fake(servers.Provider, store.cert, store.key)
        self.addCleanup(self.provider.close)
        self.ca = store.ca.read_text()
        self.base = f"https://127.0.0.1:{self.provider.port}"

    def add(self, cid: str, kind: str, base: str, key: str = servers.PROVIDER_KEY, **more: object) -> tuple[int, dict]:
        return self.b.admin("POST", "/connections", {"id": cid, "kind": kind, "base_url": base, "api_key": key,
                                                     "ca_pem": self.ca, **more})

    def test_connections_are_kept_sealed(self) -> None:
        status, found = self.add("anthropic", "anthropic", self.base)
        self.assertEqual(status, 200, found)
        self.assertNotIn("key", found)
        self.assertNotIn(servers.PROVIDER_KEY, json.dumps(self.b.admin("GET", "/connections")[1]))
        stored = self.b.s.state / "connections.json"
        self.assertNotIn(servers.PROVIDER_KEY, stored.read_text())
        self.assertEqual(stored.stat().st_mode & 0o777, 0o600)
        # Another secret: the connection is there, but broken, and says why.
        again = Gateway(settings.load({**self.b.env, "GATEWAY_SECRET_KEY": "t" * 40}))
        self.assertIn("cannot be decrypted", again.connections.describe()[0]["error"])
        self.assertEqual(self.b.admin("DELETE", "/connections/anthropic")[0], 200)
        self.assertEqual(self.b.admin("DELETE", "/connections/anthropic")[0], 404)

    def test_bad_connections_are_refused(self) -> None:
        for cid, kind, base in (("Upper", "openai", self.base), ("local", "openai", self.base),
                                ("x1", "smoke", self.base), ("x2", "openai", "http://127.0.0.1"),
                                ("x3", "openai", "https://user@example.com")):
            self.assertEqual(self.add(cid, kind, base)[0], 400, cid)
        self.assertEqual(self.add("x4", "openai", self.base, key="short")[0], 400)
        presets = self.b.admin("GET", "/connections/presets")[1]["presets"]
        self.assertIn("https://api.anthropic.com", [p["base_url"] for p in presets])

    def test_three_kinds_in_one_list(self) -> None:
        self.add("anthropic", "anthropic", self.base)
        self.add("openrouter", "openai", self.base + "/v1")
        self.add("ollama-cloud", "ollama-cloud", self.base)
        self.assertEqual(self.b.ids("subscription"), [])
        listed = [m for m in self.b.call("GET", "/v1/models?scope=cloud")[1]["data"] if not m.get("alias")]
        self.assertEqual([m["id"] for m in listed],
                         ["anthropic:claude-test-1", "openrouter:gpt-test", "openrouter:vendor/model-b",
                          "ollama-cloud:glm-5.4", "ollama-cloud:gpt-oss:120b"])
        self.assertEqual({m["class"] for m in listed}, {"cloud"})
        self.assertTrue(all(m["tools"] for m in listed))
        found = self.b.chat("anthropic:claude-test-1")[1]
        self.assertEqual((found["model"], found["choices"][0]["message"]["content"]),
                         ("anthropic:claude-test-1", "anthropic claude-test-1"))
        sent = self.provider.seen[-1]
        self.assertEqual((sent["headers"]["x-api-key"], sent["headers"]["anthropic-version"]),
                         (servers.PROVIDER_KEY, "2023-06-01"))
        self.assertEqual(sent["body"]["system"], "Be brief.")
        found = self.b.chat("openrouter:vendor/model-b")[1]
        self.assertEqual((found["model"], found["choices"][0]["message"]["content"]),
                         ("openrouter:vendor/model-b", "openai vendor/model-b"))
        found = self.b.chat("ollama-cloud:glm-5.4")[1]
        self.assertEqual(found["choices"][0]["message"]["content"], "ollama glm-5.4")
        self.assertEqual(self.provider.seen[-1]["headers"]["authorization"], f"Bearer {servers.PROVIDER_KEY}")

    def test_tools_pass_through_and_are_translated(self) -> None:
        self.add("anthropic", "anthropic", self.base)
        self.add("openai", "openai", self.base + "/v1")
        self.add("ollama-cloud", "ollama-cloud", self.base)
        for model in ("anthropic:claude-test-1", "openai:gpt-test", "ollama-cloud:glm-5.4"):
            status, found = self.b.chat(model, tools=TOOL)
            self.assertEqual(status, 200, (model, found))
            call = found["choices"][0]["message"]["tool_calls"][0]
            self.assertEqual((call["function"]["name"], json.loads(call["function"]["arguments"])), ("hosts", {"a": 1}),
                             model)
            self.assertEqual(found["choices"][0]["finish_reason"], "tool_calls" if "openai" not in model else "stop")
        status, raw, _ = self.b.raw("POST", "/v1/chat/completions",
                                    {"model": "anthropic:claude-test-1", "stream": True, "tools": TOOL,
                                     "messages": [{"role": "user", "content": "x"}]})
        events = [line[6:] for line in raw.decode().splitlines() if line.startswith("data: ")]
        self.assertEqual(json.loads(events[0])["choices"][0]["delta"]["tool_calls"][0]["index"], 0)
        self.assertEqual(events[-1], "[DONE]")

    def test_background_refresh_loads_connected_cloud_models(self) -> None:
        self.add("anthropic", "anthropic", self.base)
        self.b.gateway.start_catalog_refresh()
        self.wait(lambda: self.b.admin("GET", "/connections")[1]["connections"][0]["catalog"]["state"] == "fresh")
        self.assertEqual(self.provider.seen[0]["headers"]["x-api-key"], servers.PROVIDER_KEY)
        self.assertEqual(self.b.ids(), ["anthropic:claude-test-1"])

    def test_upstream_errors(self) -> None:
        self.add("openai", "openai", self.base + "/v1")
        self.add("wrongkey", "anthropic", self.base, key="sk-not-the-right-one")
        self.assertEqual(self.b.chat("openai:gpt-test", temperature=99)[0], 400)
        self.assertEqual(self.b.chat("openai:gone")[0], 404)
        status, found = self.b.chat("wrongkey:claude-test-1")
        self.assertEqual(status, 502)
        self.assertIn("invalid x-api-key", found["error"]["message"])
        self.assertNotIn("sk-not-the-right-one", json.dumps(self.b.admin("GET", "/errors")[1]))
        self.assertTrue(self.b.admin("GET", "/errors")[1]["errors"])

    def test_keys_never_follow_a_redirect(self) -> None:
        other = servers.Fake(servers.Provider, *self.provider_pair)
        self.addCleanup(other.close)
        self.add("anthropic", "anthropic", self.base)
        self.add("openai", "openai", self.base + "/v1")
        self.assertEqual(self.b.chat("anthropic:claude-test-1")[0], 200)
        self.provider.state["redirect"] = f"https://127.0.0.1:{other.port}"
        for model in ("anthropic:claude-test-1", "openai:gpt-test"):
            status, found = self.b.chat(model)
            self.assertEqual((status, found["error"]["code"]), (502, "upstream_error"), model)
        self.b.gateway.connections.live["openai"].invalidate_catalog()
        self.assertNotIn("openai:gpt-test", self.b.ids())
        self.assertEqual(other.seen, [])

    def test_an_allowlist_of_models(self) -> None:
        self.add("openai", "openai", self.base + "/v1", models=["gpt-test"])
        self.assertEqual(self.b.ids(), ["openai:gpt-test"])
        self.assertEqual(self.b.chat("openai:vendor/model-b")[0], 404)


# -- subscriptions -----------------------------------------------------------------------------


class CodexBackend(GatewayCase):
    env = {"GATEWAY_BACKENDS": "codex", "GATEWAY_TIMEOUT": "5", "GATEWAY_QUEUE": "0"}

    def sign_in(self) -> dict:
        status, found = self.b.admin("POST", "/subscriptions/codex/sign-in")
        self.assertEqual(status, 200, found)
        (self.b.s.home("codex") / "approve").touch()
        self.wait(lambda: self.b.state("codex")["signed_in"])
        return found

    def test_sign_in_shows_address_and_code_and_finishes_in_the_background(self) -> None:
        started = time.monotonic()
        found = self.sign_in()
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual({k: found[k] for k in ("backend", "url", "code", "expires_in")},
                         {"backend": "codex", "url": "https://auth.openai.com/codex/device", "code": "FAKE-12345",
                          "expires_in": 900})
        state = self.b.state("codex")
        self.assertEqual((state["signed_in"], state["account"]), (True, "ChatGPT"))
        auth = self.b.s.home("codex") / "auth.json"
        self.assertEqual(auth.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.b.s.home("codex").stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.b.admin("POST", "/subscriptions/codex/sign-in")[1]["signed_in"], True)

    def test_a_failed_sign_in_says_why(self) -> None:
        self.b.gateway.backends["codex"].s.passed_env["FAKE_CODEX_LOGIN"] = "fail"
        status, found = self.b.admin("POST", "/subscriptions/codex/sign-in")
        self.assertEqual(status, 502)
        self.assertIn("status 500", found["error"]["message"])

    def test_models_and_answers(self) -> None:
        self.sign_in()
        self.assertEqual(self.b.ids("local"), [])
        models = {m["id"]: m for m in self.b.call("GET", "/v1/models?scope=subscription")[1]["data"]
                  if not m.get("alias")}
        self.assertEqual(list(models), ["codex:default", "codex:gpt-6.2-sol", "codex:gpt-6.1-terra", "codex:gpt-5.5"])
        self.assertEqual((models["codex:default"]["class"], models["codex:default"]["tools"], models["codex:default"]["default"]),
                         ("subscription", False, True))
        self.assertEqual(models["codex:gpt-6.2-sol"]["context_tokens"], 258400)
        status, found = self.b.chat("codex:default")
        self.assertEqual(status, 200, found)
        self.assertEqual(found["choices"][0]["message"]["content"], "OK from fake codex (plan default)")
        self.assertEqual(found["model"], "codex:default")
        status, found = self.b.chat("codex:gpt-6.2-sol")
        self.assertEqual(found["choices"][0]["message"]["content"], "OK from fake codex (gpt-6.2-sol)")
        ran = json.loads((self.b.s.home("codex") / "last-exec.json").read_text())
        for secret in ("GATEWAY_API_KEY", "GATEWAY_ADMIN_PASSWORD", "GATEWAY_SECRET_KEY"):
            self.assertNotIn(secret, ran["env"])
        self.assertIn("CODEX_HOME", ran["env"])
        self.assertIn("[System]\nBe brief.", ran["prompt"])
        for feature in ("shell_tool", "unified_exec", "apps"):
            self.assertIn(feature, ran["argv"])
        self.assertFalse(Path(ran["cwd"]).exists())  # the run's folder is gone

    def test_aliases_scores_and_choices(self) -> None:
        self.sign_in()
        self.assertEqual(self.b.aliases("local"), {})
        aliases = self.b.aliases("subscription")
        # Scores from gateway/scores.json: sol 87/50 (value 66), terra 73/65 (69), gpt-5.5 55/50 (52).
        self.assertEqual(aliases, {"subscription:high": "codex:gpt-6.2-sol", "subscription:medium": "codex:gpt-6.1-terra",
                                   "subscription:low": "codex:gpt-6.1-terra", "codex:high": "codex:gpt-6.2-sol",
                                   "codex:medium": "codex:gpt-6.1-terra", "codex:low": "codex:gpt-6.1-terra"})
        listed = {m["id"]: m for m in self.b.call("GET", "/v1/models?scope=subscription")[1]["data"]}
        self.assertEqual(listed["codex:gpt-6.2-sol"]["scores"], {"performance": 87, "price": 50, "price_performance": 66})
        self.assertFalse(listed["codex:default"]["in_aliases"])  # which model the plan picks is not known
        self.assertEqual(listed["codex:high"]["class"], "subscription")
        status, raw, headers = self.b.raw("POST", "/v1/chat/completions",
                                          {"model": "subscription:high", "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual((status, headers["x-model-resolved"]), (200, "codex:gpt-6.2-sol"))
        self.assertEqual(json.loads(raw)["model"], "codex:gpt-6.2-sol")
        argv = json.loads((self.b.s.home("codex") / "last-exec.json").read_text())["argv"]
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-6.2-sol")
        # Taken out of the aliases: still callable by its id.
        # The page sends ids encoded (codex%3A…): the same model.
        self.assertEqual(self.b.admin("POST", "/models/codex%3Agpt-6.1-terra/settings", {"in_aliases": False})[0], 200)
        self.assertEqual(self.b.aliases()["codex:medium"], "codex:gpt-6.2-sol")
        self.assertEqual(self.b.chat("codex:gpt-6.1-terra")[0], 200)
        # Hidden: neither listed nor callable.
        self.b.admin("POST", "/models/codex:gpt-6.1-terra/settings", {"visible": False})
        self.assertNotIn("codex:gpt-6.1-terra", self.b.ids())
        self.assertEqual(self.b.chat("codex:gpt-6.1-terra")[1]["error"]["code"], "model_hidden")
        managed = {m["id"]: m for m in self.b.admin("GET", "/models?scope=subscription")[1]["models"]}
        self.assertFalse(managed["codex:gpt-6.1-terra"]["visible"])
        # Scores set by the administrator.
        self.b.admin("POST", "/models/codex:gpt-5.5/settings", {"price": 90})
        self.assertEqual(self.b.aliases()["codex:low"], "codex:gpt-5.5")
        managed = {m["id"]: m for m in self.b.admin("GET", "/models?scope=subscription")[1]["models"]}
        self.assertEqual((managed["codex:gpt-5.5"]["scored_by"], managed["codex:gpt-5.5"]["scores"]["price"]), ("admin", 90))
        for bad in ({"price": 101}, {"price": "high"}, {"visible": "no"}, {"colour": 1}):
            self.assertEqual(self.b.admin("POST", "/models/codex:gpt-5.5/settings", bad)[0], 400, bad)
        self.b.admin("POST", "/models/codex:gpt-5.5/settings", {"price": None})
        self.assertEqual(self.b.aliases()["codex:low"], "codex:gpt-6.2-sol")
        self.assertEqual(self.b.call("POST", "/admin/v1/models/codex:gpt-5.5/settings", {"price": 1}, key=KEY)[0], 401)

    def test_what_opstend_needs_to_choose_by_itself(self) -> None:
        self.sign_in()
        self.assertEqual(self.b.admin("POST", "/models/codex:gpt-6.2-sol/check")[1]["ok"], True)
        found = self.b.admin("POST", "/models/codex:gpt-5.5/check")[1]
        self.assertEqual((found["ok"], found["status"]), (False, 502))
        # A model that is not offered (any more) is a 404, so a stored choice falls back.
        status, found = self.b.chat("codex:gpt-4-gone")
        self.assertEqual((status, found["error"]["code"]), (404, "model_not_found"))
        # A limit of the plan is a 429 and stays in the status until the backend answers again.
        self.b.gateway.backends["codex"].s.passed_env["FAKE_CODEX_ERROR"] = "You've hit your usage limit. Try again later."
        status, found = self.b.chat("codex:gpt-6.2-sol")
        self.assertEqual((status, found["error"]["code"]), (429, "quota_exhausted"))
        self.assertIn("usage limit", self.b.state("codex")["limited"]["message"])
        del self.b.gateway.backends["codex"].s.passed_env["FAKE_CODEX_ERROR"]
        self.assertEqual(self.b.chat("codex:gpt-6.2-sol")[0], 200)
        self.assertNotIn("limited", self.b.state("codex"))

    def test_streaming_is_one_chunk(self) -> None:
        self.sign_in()
        status, raw, _ = self.b.raw("POST", "/v1/chat/completions",
                                    {"model": "codex:default", "stream": True, "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(status, 200)
        events = [line[6:] for line in raw.decode().splitlines() if line.startswith("data: ")]
        self.assertEqual(events[-1], "[DONE]")
        self.assertEqual(json.loads(events[0])["choices"][0]["delta"]["content"], "OK from fake codex (plan default)")

    def test_tools_are_refused_the_way_opstend_recognises(self) -> None:
        self.sign_in()
        status, raw, _ = self.b.raw("POST", "/v1/chat/completions",
                                    {"model": "codex:default", "tools": TOOL, "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(status, 400)
        self.assertTrue(refuses_tools(status, raw.decode()[:2000]))
        self.assertEqual(json.loads(raw)["error"]["code"], "tools_unsupported")

    def test_a_refused_model_says_so(self) -> None:
        self.sign_in()
        status, found = self.b.chat("codex:gpt-5.5")
        self.assertEqual(status, 502)
        self.assertIn("not supported when using Codex with a ChatGPT account", found["error"]["message"])
        self.assertFalse(refuses_tools(status, json.dumps(found)))

    def test_time_limit_and_queue(self) -> None:
        self.sign_in()
        self.b.gateway.backends["codex"].s.passed_env["FAKE_CODEX_SLEEP"] = "30"
        results: list[int] = []
        first = threading.Thread(target=lambda: results.append(self.b.chat("codex:default")[0]))
        started = time.monotonic()
        first.start()
        time.sleep(1.5)
        status, found = self.b.chat("codex:default")  # the queue holds no waiting request
        self.assertEqual(status, 429, found)
        first.join()
        self.assertEqual(results, [504])
        self.assertLess(time.monotonic() - started, 15)

    def test_sign_out(self) -> None:
        self.sign_in()
        status, found = self.b.admin("POST", "/subscriptions/codex/sign-out")
        self.assertEqual((status, found["signed_in"]), (200, False))
        self.assertFalse((self.b.s.home("codex") / "auth.json").exists())
        self.assertEqual(self.b.chat("codex:default")[0], 503)

    def test_the_actions_print_one_json_object(self) -> None:
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update({k: v for k, v in self.b.env.items() if k.startswith("GATEWAY_")})
        os.environ["GATEWAY_CONTROL_HOST"] = "127.0.0.1"

        def run(*argv: str) -> tuple[int, dict]:
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli.main(list(argv))
            return code, json.loads(out.getvalue())

        code, found = run("sign-in", "codex")
        self.assertEqual((code, found["url"], found["code"]), (0, "https://auth.openai.com/codex/device", "FAKE-12345"))
        (self.b.s.home("codex") / "approve").touch()
        self.wait(lambda: self.b.state("codex")["signed_in"])
        code, found = run("sign-in-status")
        self.assertEqual(found["subscriptions"][0]["account"], "ChatGPT")
        code, found = run("connection")
        self.assertEqual(code, 0, found)
        self.assertEqual(found["url"], f"https://192.0.2.10:{self.b.s.port}/v1")
        self.assertIn("BEGIN CERTIFICATE", found["ca_pem"])
        self.assertEqual(found["models"][0],
                         {"id": "codex:default", "class": "subscription", "context_tokens": 258400, "tools": False,
                          "default": True})
        for secret in (KEY, ADMIN, SECRET):
            self.assertNotIn(secret, json.dumps(found))
        self.assertEqual(run("sign-in", "claude")[0], 2)
        os.environ["GATEWAY_ADMIN_PASSWORD"] = "w" * 40
        code, found = run("sign-in-status")
        self.assertEqual(code, 1)
        self.assertIn("admin password", found["error"])


class GoogleBackend(GatewayCase):
    env = {"GATEWAY_BACKENDS": "gemini"}

    def test_sign_in_with_a_code_then_answers(self) -> None:
        status, found = self.b.admin("POST", "/subscriptions/gemini/sign-in")
        self.assertEqual(status, 200, found)
        self.assertTrue(found["url"].startswith("https://accounts.google.com/o/oauth2/v2/auth?client_id=fake"))
        self.assertTrue(found["needs_code"])
        self.assertEqual(self.b.admin("POST", "/subscriptions/gemini/code", {"code": "bad code!"})[0], 400)
        status, found = self.b.admin("POST", "/subscriptions/gemini/code", {"code": "GOOD-CODE"})
        self.assertEqual((status, found["signed_in"]), (200, True), found)
        self.assertEqual(self.b.ids(), ["gemini:default", "gemini:gemini-4-hydrogen-medium", "gemini:gemini-4-flash-low"])
        status, found = self.b.chat("gemini:gemini-4-flash-low")
        self.assertEqual(found["choices"][0]["message"]["content"], "OK from fake agy (gemini-4-flash-low)")
        ran = json.loads((self.b.s.home("gemini") / "last-run.json").read_text())
        self.assertIn("--disable-slash-commands", ran["argv"])
        self.assertNotIn("GATEWAY_API_KEY", ran["env"])
        status, raw, _ = self.b.raw("POST", "/v1/chat/completions",
                                    {"model": "gemini:default", "tools": TOOL, "messages": [{"role": "user", "content": "x"}]})
        self.assertTrue(refuses_tools(status, raw.decode()))
        self.assertEqual(self.b.admin("POST", "/subscriptions/gemini/sign-out")[1]["signed_in"], False)
        self.assertEqual(self.b.chat("gemini:default")[0], 503)

    def test_a_code_without_a_sign_in(self) -> None:
        self.assertEqual(self.b.admin("POST", "/subscriptions/gemini/code", {"code": "GOOD-CODE"})[0], 409)


class OllamaBackend(GatewayCase):
    env = {"GATEWAY_BACKENDS": "ollama,codex"}

    def setUp(self) -> None:
        super().setUp()
        self.b.gateway.backends["ollama"].start()  # type: ignore[attr-defined]

    def test_codex_needs_no_code(self) -> None:
        self.assertEqual(self.b.admin("POST", "/subscriptions/codex/code", {"code": "1234"})[0], 400)

    def test_sign_in_is_an_address(self) -> None:
        status, found = self.b.admin("POST", "/subscriptions/ollama/sign-in")
        self.assertEqual(status, 200)
        self.assertTrue(found["url"].startswith("https://ollama.com/connect?"))
        self.assertEqual(self.b.chat("ollama:glm-5.4")[0], 503)

    def test_only_an_https_address_is_shown(self) -> None:
        given = self.b.s.home("ollama") / ".ollama" / "signin-url"
        given.parent.mkdir(parents=True, exist_ok=True)
        for url in ("javascript:alert(1)", "http://ollama.com/connect", "https://ollama.com/a b"):
            given.write_text(url)
            status, found = self.b.admin("POST", "/subscriptions/ollama/sign-in")
            self.assertEqual((status, found["error"]["code"]), (502, "sign_in_failed"), url)
            self.assertNotIn(url, json.dumps(found))

    def signed(self) -> None:
        path = self.b.s.home("ollama") / ".ollama" / "signed-in"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        self.b.gateway.backends["ollama"].forget_status()

    def test_cloud_models_with_tools_and_streaming(self) -> None:
        self.signed()
        state = self.b.state("ollama")
        self.assertEqual((state["signed_in"], state["account"]), (True, "fake-user"))
        self.assertEqual(self.b.ids(), ["ollama:glm-5.4", "ollama:gpt-oss:120b"])
        status, found = self.b.chat("ollama:gpt-oss:120b")
        self.assertEqual(status, 200, found)
        self.assertEqual(found["choices"][0]["message"]["content"], "OK from fake ollama (gpt-oss:120b-cloud)")
        self.assertEqual(found["model"], "ollama:gpt-oss:120b")
        status, found = self.b.chat("ollama:glm-5.4", tools=TOOL)
        self.assertEqual(found["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "hosts")
        status, raw, _ = self.b.raw("POST", "/v1/chat/completions",
                                    {"model": "ollama:glm-5.4", "stream": True,
                                     "messages": [{"role": "user", "content": "x"}]})
        events = [line[6:] for line in raw.decode().splitlines() if line.startswith("data: ")]
        self.assertEqual(events[-1], "[DONE]")
        self.assertEqual(json.loads(events[0])["model"], "ollama:glm-5.4")
        self.assertEqual(self.b.chat("ollama:")[0], 404)
        self.assertEqual(self.b.admin("POST", "/subscriptions/ollama/sign-out")[1]["signed_in"], False)
        self.assertEqual(self.b.chat("ollama:glm-5.4")[0], 503)

    def test_refresh_retains_stale_models_until_the_listing_recovers(self) -> None:
        self.signed()
        route = "/models/refresh?source=ollama"
        self.assertEqual(self.b.call("POST", "/admin/v1" + route)[0], 401)
        status, first = self.b.admin("POST", route)
        self.assertEqual(status, 200)
        catalog = first["catalog"]
        self.assertEqual((catalog["state"], catalog["access"]), ("fresh", "unconfirmed"))
        self.assertIsNotNone(catalog["checked_at"])

        public_listing = self.b.data / "catalog.json"
        public_listing.write_text('{"invalid": true}')
        status, outcome = self.b.admin("POST", route)
        self.assertEqual((status, outcome["catalog"]["state"]), (200, "stale"))
        self.assertEqual(outcome["catalog"]["checked_at"], catalog["checked_at"])
        entries = self.b.call("GET", "/v1/models?scope=subscription")[1]["data"]
        self.assertEqual([m["id"] for m in entries], ["ollama:glm-5.4", "ollama:gpt-oss:120b"])
        self.assertTrue(all(m["catalog_state"] == "stale" and m["catalog_access"] == "unconfirmed" for m in entries))
        self.assertEqual(self.b.chat("ollama:glm-5.4")[0], 200)

        public_listing.write_text('{"models": [{"name": "new-cloud"}]}')
        self.assertEqual(self.b.admin("POST", route)[1]["catalog"]["state"], "fresh")
        self.assertEqual(self.b.ids(), ["ollama:new-cloud"])
        self.assertEqual(self.b.chat("ollama:glm-5.4")[0], 404)

    def test_ollama_listens_on_loopback_only(self) -> None:
        port = self.b.s.ollama_port
        addresses = {a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)} - {"127.0.0.1"}
        for address in addresses:
            with socket.socket() as s:
                s.settimeout(1)
                self.assertNotEqual(s.connect_ex((address, port)), 0, address)


class Certificate(unittest.TestCase):
    def test_the_certificate_names_the_address(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = settings.load({**Settings.base, "GATEWAY_NAMES": "192.0.2.10,gateway.example", "GATEWAY_DATA": tmp})
            store = cli.Supervisor(s).prepare()
            text = certs.run("openssl", "x509", "-in", str(store.cert), "-noout", "-ext", "subjectAltName").stdout
            for name in ("192.0.2.10", "gateway.example", "localhost", "127.0.0.1"):
                self.assertIn(name, text)
            self.assertEqual(store.ca_key.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
