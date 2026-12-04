"""The bridge with stand-ins for the three command-line tools (tests/fake_bridge): its
key, sign-ins, models, answers, refusals, time limits and queue. Real HTTPS on loopback,
real processes; no network and no accounts.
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
sys.path.insert(0, str(ROOT))

from bridge import backends, cli, settings, tools  # noqa: E402
from bridge.server import Bridge, run_in_thread, serve  # noqa: E402
from inference import certs  # noqa: E402
from inference.config import Invalid  # noqa: E402

FAKES = ROOT / "tests" / "fake_bridge"
KEY = "k" * 40


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def refuses_tools(status: int, text: str) -> bool:
    """OpsTend's `_refuses_tools` (src/opstend/zorec/providers.py), as it is."""
    return status in (400, 404, 422, 501) and "tool" in text.lower()


class Running:
    """A bridge with the stand-ins, on loopback, in a temporary data folder."""

    def __init__(self, **env: str) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        catalog = self.data / "catalog.json"
        catalog.write_text(json.dumps({"models": [{"name": "glm-5.4"}, {"name": "gpt-oss:120b"}]}))
        self.env = {
            "BRIDGE_API_KEY": KEY,
            "BRIDGE_NAMES": "192.0.2.10",
            "BRIDGE_DATA": str(self.data),
            "BRIDGE_PORT": str(free_port()),
            "BRIDGE_HOST": "127.0.0.1",
            "BRIDGE_CODEX": str(FAKES / "codex"),
            "BRIDGE_AGY": str(FAKES / "agy"),
            "BRIDGE_OLLAMA": str(FAKES / "ollama"),
            "BRIDGE_OLLAMA_PORT": str(free_port()),
            "BRIDGE_OLLAMA_CATALOG": catalog.as_uri(),
            "PATH": os.environ["PATH"],
            **env,
        }
        self.s = settings.load(self.env)
        self.supervisor = cli.Supervisor(self.s)
        store = self.supervisor.prepare()
        self.bridge = Bridge(self.s)
        for backend in self.bridge.backends.values():
            backend.prepare()
        self.server = serve(self.bridge, str(store.cert), str(store.key))
        run_in_thread(self.server)
        context = ssl.create_default_context(cafile=str(store.ca))
        context.check_hostname = False
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
        )

    def call(self, method: str, path: str, body: object = None, key: str | None = KEY) -> tuple[int, dict]:
        status, raw = self.raw(method, path, body, key)
        return status, json.loads(raw)

    def raw(self, method: str, path: str, body: object = None, key: str | None = KEY) -> tuple[int, bytes]:
        headers = {"content-type": "application/json"}
        if key is not None:
            headers["authorization"] = f"Bearer {key}"
        request = urllib.request.Request(
            f"https://127.0.0.1:{self.s.port}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers,
            method=method,
        )
        try:
            with self.opener.open(request, timeout=60) as answer:
                return answer.status, answer.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def chat(self, model: str, **more: object) -> tuple[int, dict]:
        return self.call("POST", "/v1/chat/completions",
                         {"model": model, "messages": [{"role": "system", "content": "Be brief."},
                                                       {"role": "user", "content": "Ping"}], **more})

    def ids(self) -> list[str]:
        return [m["id"] for m in self.call("GET", "/v1/models")[1]["data"]]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.bridge.stop()
        self.tmp.cleanup()


class BridgeCase(unittest.TestCase):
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


class Settings(unittest.TestCase):
    def test_a_key_is_required(self) -> None:
        with self.assertRaisesRegex(Invalid, "BRIDGE_API_KEY"):
            settings.load({})
        with self.assertRaisesRegex(Invalid, "BRIDGE_API_KEY"):
            settings.load({"BRIDGE_API_KEY": "short"})
        self.assertEqual(settings.load({"BRIDGE_API_KEY": KEY}).port, 9445)

    def test_the_key_may_come_from_a_file(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".key") as fh:
            fh.write(KEY + "\n")
            fh.flush()
            self.assertEqual(settings.load({"BRIDGE_API_KEY_FILE": fh.name}).api_key, KEY)

    def test_names_and_backends_are_checked(self) -> None:
        with self.assertRaisesRegex(Invalid, "BRIDGE_NAMES"):
            settings.load({"BRIDGE_API_KEY": KEY, "BRIDGE_NAMES": "a b"})
        with self.assertRaisesRegex(Invalid, "BRIDGE_BACKENDS"):
            settings.load({"BRIDGE_API_KEY": KEY, "BRIDGE_BACKENDS": "codex,claude"})

    def test_only_proxy_and_locale_reach_the_tools(self) -> None:
        s = settings.load({"BRIDGE_API_KEY": KEY, "HTTPS_PROXY": "http://egress:3128", "PATH": "/usr/bin",
                           "SECRET_THING": "x"})
        self.assertEqual(s.passed_env, {"HTTPS_PROXY": "http://egress:3128", "PATH": "/usr/bin"})


class Parsing(unittest.TestCase):
    def test_codex_device_code(self) -> None:
        # The text of codex-rs/login/src/device_code_auth.rs at rust-v0.167.0, with its colours.
        shown = ("\nWelcome to Codex [v\x1b[90m0.167.0\x1b[0m]\n\nFollow these steps to sign in with ChatGPT using "
                 "device code authorization:\n\n1. Open this link in your browser and sign in to your account\n   "
                 "\x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\n\n2. Enter this one-time code \x1b[90m(expires "
                 "in 15 minutes)\x1b[0m\n   \x1b[94mWXYZ-98765\x1b[0m\n")
        self.assertEqual(backends.device_code(shown),
                         {"url": "https://auth.openai.com/codex/device", "code": "WXYZ-98765", "expires_in": 900})
        self.assertIsNone(backends.device_code("Welcome to Codex\n"))

    def test_google_address(self) -> None:
        self.assertEqual(backends.google_address("see https://antigravity.google/docs then "
                                                 "\x1b[4mhttps://accounts.google.com/o/oauth2/v2/auth?x=1\x1b[0m"),
                         {"url": "https://accounts.google.com/o/oauth2/v2/auth?x=1"})
        self.assertIsNone(backends.google_address("https://antigravity.google/docs"))

    def test_ollama_cloud_names(self) -> None:
        self.assertEqual(backends.cloud_name("glm-5.4"), "glm-5.4:cloud")
        self.assertEqual(backends.cloud_name("gpt-oss:120b"), "gpt-oss:120b-cloud")
        self.assertEqual(backends.cloud_name("gpt-oss:120b-cloud"), "gpt-oss:120b-cloud")

    def test_a_conversation_becomes_one_prompt(self) -> None:
        text = backends.prompt([{"role": "system", "content": "Rules."},
                                {"role": "user", "content": [{"type": "text", "text": "Hi"},
                                                             {"type": "image_url", "image_url": {}}]},
                                {"role": "assistant", "content": "Hello"}])
        self.assertIn("[System]\nRules.", text)
        self.assertIn("[User]\nHi\n[image_url left out", text)
        self.assertTrue(text.endswith("[Assistant]\nHello\n\n[Assistant]"))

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


class Key(BridgeCase):
    def test_every_request_needs_the_key(self) -> None:
        for method, path, body in (("GET", "/v1/models", None), ("POST", "/v1/chat/completions", {}),
                                   ("GET", "/bridge/health", None), ("POST", "/bridge/sign-in", {"backend": "codex"})):
            for key in (None, "wrong" * 10, KEY + "x", ""):
                status, found = self.b.call(method, path, body, key=key)
                self.assertEqual(status, 401, (method, path, key))
                self.assertEqual(found["error"]["code"], "invalid_api_key")
        self.assertEqual(self.b.call("GET", "/v1/models")[0], 200)

    def test_nothing_signed_in_offers_nothing(self) -> None:
        self.assertEqual(self.b.ids(), [])
        status, found = self.b.chat("codex")
        self.assertEqual(status, 503)
        self.assertIn("sign in first", found["error"]["message"])
        self.assertFalse(refuses_tools(status, json.dumps(found)))
        status, found = self.b.chat("claude")
        self.assertEqual((status, found["error"]["code"]), (404, "model_not_found"))
        self.assertFalse(refuses_tools(status, json.dumps(found)))

    def test_requests_are_checked(self) -> None:
        self.assertEqual(self.b.call("POST", "/v1/chat/completions", {"model": "codex"})[0], 400)
        self.assertEqual(self.b.call("POST", "/v1/chat/completions", {"messages": [{"role": "user"}]})[0], 400)
        self.assertEqual(self.b.call("GET", "/v1/nothing")[0], 404)
        self.assertEqual(self.b.call("POST", "/bridge/sign-in", {"backend": "claude"})[0], 404)

    def test_health_and_status(self) -> None:
        status, found = self.b.call("GET", "/bridge/health")
        self.assertEqual((status, found["status"]), (200, "ok"))
        self.assertEqual([b["name"] for b in found["backends"]], ["codex", "google", "ollama"])
        self.assertFalse(any(b["signed_in"] for b in found["backends"]))

    def test_the_connection_waits_for_a_sign_in(self) -> None:
        client = cli.Client(self.b.s)
        with self.assertRaisesRegex(RuntimeError, "sign in first"):
            cli.connection(self.b.s, client)


class CodexBackend(BridgeCase):
    env = {"BRIDGE_BACKENDS": "codex", "BRIDGE_TIMEOUT": "5", "BRIDGE_QUEUE": "0"}

    def sign_in(self) -> dict:
        status, found = self.b.call("POST", "/bridge/sign-in", {"backend": "codex"})
        self.assertEqual(status, 200, found)
        (self.b.s.home("codex") / "approve").touch()
        self.wait(lambda: self.b.call("GET", "/bridge/status")[1]["backends"][0]["signed_in"])
        return found

    def test_sign_in_shows_address_and_code_and_finishes_in_the_background(self) -> None:
        started = time.monotonic()
        found = self.sign_in()
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual({k: found[k] for k in ("backend", "url", "code", "expires_in")},
                         {"backend": "codex", "url": "https://auth.openai.com/codex/device", "code": "FAKE-12345",
                          "expires_in": 900})
        state = self.b.call("GET", "/bridge/status")[1]["backends"][0]
        self.assertEqual((state["signed_in"], state["account"]), (True, "ChatGPT"))
        auth = self.b.s.home("codex") / "auth.json"
        self.assertEqual(auth.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.b.s.home("codex").stat().st_mode & 0o777, 0o700)
        # Signed in already: no new sign-in.
        self.assertEqual(self.b.call("POST", "/bridge/sign-in", {"backend": "codex"})[1]["signed_in"], True)

    def test_a_failed_sign_in_says_why(self) -> None:
        self.b.close()
        self.b = Running(**self.env)
        self.b.bridge.backends["codex"].s.passed_env["FAKE_CODEX_LOGIN"] = "fail"
        status, found = self.b.call("POST", "/bridge/sign-in", {"backend": "codex"})
        self.assertEqual(status, 502)
        self.assertIn("status 500", found["error"]["message"])

    def test_models_and_answers(self) -> None:
        self.sign_in()
        models = {m["id"]: m for m in self.b.call("GET", "/v1/models")[1]["data"]}
        self.assertEqual(list(models), ["codex", "codex/gpt-6.2-sol", "codex/gpt-6.1-terra", "codex/gpt-5.5"])
        self.assertEqual(models["codex/gpt-6.2-sol"]["context_window"], 258400)
        self.assertEqual(models["codex"]["context_window"], 258400)
        status, found = self.b.chat("codex")
        self.assertEqual(status, 200, found)
        self.assertEqual(found["choices"][0]["message"]["content"], "OK from fake codex (plan default)")
        self.assertEqual(found["model"], "codex")
        status, found = self.b.chat("codex/gpt-6.2-sol")
        self.assertEqual(found["choices"][0]["message"]["content"], "OK from fake codex (gpt-6.2-sol)")
        ran = json.loads((self.b.s.home("codex") / "last-exec.json").read_text())
        self.assertNotIn("BRIDGE_API_KEY", ran["env"])
        self.assertIn("CODEX_HOME", ran["env"])
        self.assertIn("[System]\nBe brief.", ran["prompt"])
        for feature in ("shell_tool", "unified_exec", "apps"):
            self.assertIn(feature, ran["argv"])
        self.assertTrue(ran["cwd"].startswith(tempfile.gettempdir()))
        self.assertFalse(Path(ran["cwd"]).exists())  # the run's folder is gone

    def test_streaming_is_one_chunk(self) -> None:
        self.sign_in()
        status, raw = self.b.raw("POST", "/v1/chat/completions",
                                 {"model": "codex", "stream": True, "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(status, 200)
        events = [line[6:] for line in raw.decode().splitlines() if line.startswith("data: ")]
        self.assertEqual(events[-1], "[DONE]")
        self.assertEqual(json.loads(events[0])["choices"][0]["delta"]["content"], "OK from fake codex (plan default)\n"
                         .strip())

    def test_tools_are_refused_the_way_opstend_recognises(self) -> None:
        self.sign_in()
        tool = [{"type": "function", "function": {"name": "hosts", "parameters": {"type": "object"}}}]
        status, raw = self.b.raw("POST", "/v1/chat/completions",
                                 {"model": "codex", "tools": tool, "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(status, 400)
        self.assertTrue(refuses_tools(status, raw.decode()[:2000]))
        self.assertEqual(json.loads(raw)["error"]["code"], "tools_unsupported")

    def test_a_refused_model_says_so(self) -> None:
        self.sign_in()
        status, found = self.b.chat("codex/gpt-5.5")
        self.assertEqual(status, 502)
        self.assertIn("not supported when using Codex with a ChatGPT account", found["error"]["message"])
        self.assertFalse(refuses_tools(status, json.dumps(found)))

    def test_time_limit_and_queue(self) -> None:
        self.sign_in()
        self.b.bridge.backends["codex"].s.passed_env["FAKE_CODEX_SLEEP"] = "30"
        results: list[int] = []
        first = threading.Thread(target=lambda: results.append(self.b.chat("codex")[0]))
        started = time.monotonic()
        first.start()
        time.sleep(1.5)
        status, found = self.b.chat("codex")  # the queue holds no waiting request
        self.assertEqual(status, 429, found)
        first.join()
        self.assertEqual(results, [504])
        self.assertLess(time.monotonic() - started, 15)

    def test_sign_out(self) -> None:
        self.sign_in()
        status, found = self.b.call("POST", "/bridge/sign-out", {"backend": "codex"})
        self.assertEqual((status, found["signed_in"]), (200, False))
        self.assertFalse((self.b.s.home("codex") / "auth.json").exists())
        self.assertEqual(self.b.chat("codex")[0], 503)

    def test_the_actions_print_one_json_object(self) -> None:
        os.environ.update({k: v for k, v in self.b.env.items() if k.startswith("BRIDGE_")})
        os.environ["BRIDGE_CONTROL_HOST"] = "127.0.0.1"
        self.addCleanup(lambda: [os.environ.pop(k) for k in list(os.environ) if k.startswith("BRIDGE_")])
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["sign-in", "codex"]), 0)
        found = json.loads(out.getvalue())
        self.assertEqual((found["url"], found["code"]), ("https://auth.openai.com/codex/device", "FAKE-12345"))
        (self.b.s.home("codex") / "approve").touch()
        self.wait(lambda: self.b.call("GET", "/bridge/status")[1]["backends"][0]["signed_in"])
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["sign-in-status"]), 0)
        self.assertEqual(json.loads(out.getvalue())["backends"][0]["account"], "ChatGPT")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["connection"]), 0)
        found = json.loads(out.getvalue())
        self.assertEqual(found["url"], "https://192.0.2.10:9445/v1".replace("9445", str(self.b.s.port)))
        self.assertIn("BEGIN CERTIFICATE", found["ca_pem"])
        self.assertEqual(found["models"][0], {"id": "codex", "context_tokens": 258400, "default": True})
        self.assertNotIn(KEY, json.dumps(found))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["sign-in", "claude"]), 2)
        os.environ["BRIDGE_API_KEY"] = "w" * 40
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["sign-in-status"]), 1)
        self.assertIn("valid API key", out.getvalue())


class GoogleBackend(BridgeCase):
    env = {"BRIDGE_BACKENDS": "google"}

    def test_sign_in_with_a_code_then_answers(self) -> None:
        status, found = self.b.call("POST", "/bridge/sign-in", {"backend": "google"})
        self.assertEqual(status, 200, found)
        self.assertTrue(found["url"].startswith("https://accounts.google.com/o/oauth2/v2/auth?client_id=fake"))
        self.assertTrue(found["needs_code"])
        status, found = self.b.call("POST", "/bridge/sign-in-code", {"backend": "google", "code": "bad code!"})
        self.assertEqual(status, 400)
        status, found = self.b.call("POST", "/bridge/sign-in-code", {"backend": "google", "code": "GOOD-CODE"})
        self.assertEqual((status, found["signed_in"]), (200, True), found)
        self.assertEqual(self.b.ids(), ["google", "google/gemini-4-hydrogen-medium", "google/gemini-4-flash-low"])
        status, found = self.b.chat("google/gemini-4-flash-low")
        self.assertEqual(found["choices"][0]["message"]["content"], "OK from fake agy (gemini-4-flash-low)")
        ran = json.loads((self.b.s.home("google") / "last-run.json").read_text())
        self.assertIn("--disable-slash-commands", ran["argv"])
        self.assertNotIn("BRIDGE_API_KEY", ran["env"])
        tool = [{"type": "function", "function": {"name": "x", "parameters": {}}}]
        status, raw = self.b.raw("POST", "/v1/chat/completions",
                                 {"model": "google", "tools": tool, "messages": [{"role": "user", "content": "x"}]})
        self.assertTrue(refuses_tools(status, raw.decode()))
        self.assertEqual(self.b.call("POST", "/bridge/sign-out", {"backend": "google"})[1]["signed_in"], False)
        self.assertEqual(self.b.chat("google")[0], 503)

    def test_a_code_without_a_sign_in(self) -> None:
        status, found = self.b.call("POST", "/bridge/sign-in-code", {"backend": "google", "code": "GOOD-CODE"})
        self.assertEqual(status, 409)

    def test_codex_needs_no_code(self) -> None:
        self.b.close()
        self.b = Running()
        self.assertEqual(self.b.call("POST", "/bridge/sign-in-code", {"backend": "codex", "code": "1234"})[0], 400)


class OllamaBackend(BridgeCase):
    env = {"BRIDGE_BACKENDS": "ollama"}

    def setUp(self) -> None:
        super().setUp()
        self.b.bridge.backends["ollama"].start()  # type: ignore[attr-defined]

    def test_sign_in_is_an_address(self) -> None:
        status, found = self.b.call("POST", "/bridge/sign-in", {"backend": "ollama"})
        self.assertEqual(status, 200)
        self.assertTrue(found["url"].startswith("https://ollama.com/connect?"))
        self.assertEqual(self.b.chat("ollama/glm-5.4")[0], 503)

    def signed(self) -> None:
        path = self.b.s.home("ollama") / ".ollama" / "signed-in"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        self.b.bridge.backends["ollama"].forget_status()

    def test_cloud_models_with_tools_and_streaming(self) -> None:
        self.signed()
        state = self.b.call("GET", "/bridge/status")[1]["backends"][0]
        self.assertEqual((state["signed_in"], state["account"]), (True, "fake-user"))
        self.assertEqual(self.b.ids(), ["ollama/glm-5.4", "ollama/gpt-oss:120b"])
        status, found = self.b.chat("ollama/gpt-oss:120b")
        self.assertEqual(status, 200, found)
        self.assertEqual(found["choices"][0]["message"]["content"], "OK from fake ollama (gpt-oss:120b-cloud)")
        self.assertEqual(found["model"], "ollama/gpt-oss:120b")
        tool = [{"type": "function", "function": {"name": "hosts", "parameters": {"type": "object"}}}]
        status, found = self.b.chat("ollama/glm-5.4", tools=tool)
        self.assertEqual(found["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "hosts")
        status, raw = self.b.raw("POST", "/v1/chat/completions",
                                 {"model": "ollama/glm-5.4", "stream": True, "messages": [{"role": "user", "content": "x"}]})
        events = [line[6:] for line in raw.decode().splitlines() if line.startswith("data: ")]
        self.assertEqual(events[-1], "[DONE]")
        self.assertEqual(json.loads(events[0])["model"], "ollama/glm-5.4")
        self.assertEqual(self.b.chat("ollama")[0], 404)
        self.assertEqual(self.b.call("POST", "/bridge/sign-out", {"backend": "ollama"})[1]["signed_in"], False)
        self.assertEqual(self.b.chat("ollama/glm-5.4")[0], 503)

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
            s = settings.load({"BRIDGE_API_KEY": KEY, "BRIDGE_NAMES": "192.0.2.10,bridge.example", "BRIDGE_DATA": tmp})
            store = cli.Supervisor(s).prepare()
            text = certs.run("openssl", "x509", "-in", str(store.cert), "-noout", "-ext", "subjectAltName").stdout
            for name in ("192.0.2.10", "bridge.example", "localhost", "127.0.0.1"):
                self.assertIn(name, text)
            self.assertEqual(store.ca_key.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
