"""Several engines behind one gateway: engines that run as services of their own, which
OpsTend connects with `OPSTEND_AI_ENGINE_<n>_*`. Stand-ins only; no model server."""

import tempfile
import unittest
from pathlib import Path

from test_emergency import Proxy
from test_gateway import ADMIN, GatewayCase, Running, servers, settings, tls

from inference.config import Invalid


class Several(GatewayCase):
    """Two engines with authorities of their own, each with models of its own."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.engines, self.cas, self.env = {}, {}, {"GATEWAY_BACKENDS": ""}
        held = {"one": {"qwen3-0.6b": "loaded", "smollm2-135m-q3": "unloaded"},
                "two": {"qwen3-0.6b": "unloaded", "qwen3.5-4b": "loaded"}}  # fmt: skip
        for number, (name, models) in enumerate(held.items(), 1):
            store = tls(Path(self.tmp.name) / name)
            engine = servers.Fake(servers.Engine, store.cert, store.key)
            engine.state["models"] = models
            self.addCleanup(engine.close)
            self.engines[name], self.cas[name] = engine, store.ca
            base = f"OPSTEND_AI_ENGINE_{number}"
            self.env.update({f"{base}_URL": f"https://localhost:{engine.port}", f"{base}_NAME": name,
                             f"{base}_TOKEN": servers.Engine.KEY, f"{base}_CA_FILE": str(store.ca),
                             f"{base}_CONTROL_PORT": str(engine.port)})  # fmt: skip
        super().setUp()

    def asked(self, name: str) -> list[str]:
        return [s["body"]["model"] for s in self.engines[name].seen if s.get("body") and "messages" in s["body"]]

    def answered_by(self, model: str) -> tuple[int, str]:
        status, _, headers = self.b.raw("POST", "/v1/chat/completions",
                                        {"model": model, "messages": [{"role": "user", "content": "x"}]})  # fmt: skip
        return status, {k.lower(): v for k, v in dict(headers).items()}.get("x-engine", "")

    def test_every_model_once_and_loaded_where_it_is(self) -> None:
        listed = {m["id"]: m for m in self.b.call("GET", "/v1/models")[1]["data"] if not m.get("alias")}
        self.assertEqual(sorted(listed), ["local:qwen3-0.6b", "local:qwen3.5-4b", "local:smollm2-135m-q3"])
        self.assertTrue(listed["local:qwen3-0.6b"]["loaded"] and listed["local:qwen3.5-4b"]["loaded"])
        self.assertFalse(listed["local:smollm2-135m-q3"]["loaded"])

    def test_a_model_is_answered_where_it_is_and_the_answer_names_the_engine(self) -> None:
        self.assertEqual(self.answered_by("local:qwen3.5-4b"), (200, "two"))
        self.assertEqual(self.answered_by("local:qwen3-0.6b"), (200, "one"))  # loaded there
        self.assertEqual(self.asked("two"), ["qwen3.5-4b"])
        self.assertEqual(self.asked("one"), ["qwen3-0.6b"])

    def test_another_engine_takes_over_and_what_only_the_lost_one_had_is_gone(self) -> None:
        self.assertEqual(self.answered_by("local:qwen3-0.6b"), (200, "one"))
        self.engines["one"].close()
        self.assertEqual(self.answered_by("local:qwen3-0.6b"), (200, "two"))
        listed = [m["id"] for m in self.b.call("GET", "/v1/models")[1]["data"] if not m.get("alias")]
        self.assertNotIn("local:smollm2-135m-q3", listed)
        self.assertTrue(self.b.gateway.engine.answers(5))  # one is enough: no outage
        self.engines["two"].close()
        self.assertFalse(self.b.gateway.engine.answers(5))
        self.assertEqual(self.answered_by("local:qwen3-0.6b")[0], 502)

    def test_engines_without_explicit_authorities_keep_separate_certificate_pins(self) -> None:
        env = {k: v for k, v in self.env.items() if not k.endswith("_CA_FILE")}
        running = Running(**env)
        self.addCleanup(running.close)
        status, _ = running.chat("local:qwen3-0.6b")
        self.assertEqual(status, 200)
        self.engines["one"].close()
        status, _ = running.chat("local:qwen3-0.6b")
        self.assertEqual(status, 200)
        self.assertEqual(self.asked("two"), ["qwen3-0.6b"])

    def test_wired_engine_uses_the_proxy_without_a_direct_fallback(self) -> None:
        proxy = Proxy()
        self.addCleanup(proxy.close)
        env = {**self.env, "HTTPS_PROXY": proxy.url}
        running = Running(**env)
        self.addCleanup(running.close)
        model = "local:qwen3-0.6b"
        self.assertEqual(running.chat(model)[0], 502)
        self.assertEqual(self.asked("one") + self.asked("two"), [])
        target = f"localhost:{self.engines['one'].port}"
        proxy.allowed.add(target)
        self.assertEqual(running.chat(model)[0], 200)
        self.assertIn(target, proxy.asked)
        self.assertEqual(self.asked("one"), ["qwen3-0.6b"])

    def test_another_authority_is_refused_and_is_not_an_outage(self) -> None:
        other = tls(Path(self.tmp.name) / "other").ca
        env = {**self.env, "OPSTEND_AI_ENGINE_1_CA_FILE": str(other), "OPSTEND_AI_ENGINE_2_CA_FILE": str(other)}
        running = Running(**env)
        self.addCleanup(running.close)
        status, found = running.chat("local:qwen3-0.6b")
        self.assertEqual((status, found["error"]["code"]), (502, "engine_untrusted"))
        self.assertTrue(running.gateway.engine.answers(5))
        self.assertEqual(self.asked("one") + self.asked("two"), [])

    def test_status_and_the_model_table_of_each(self) -> None:
        status = self.b.admin("GET", "/status")[1]["engine"]
        self.assertEqual([(e["name"], e["ready"]) for e in status["engines"]], [("one", True), ("two", True)])
        self.assertTrue(status["ready"])
        found = self.b.admin("GET", "/local/models?engine=two")[1]
        states = {m["id"]: m["state"] for m in found["models"]}
        self.assertEqual(states["local:qwen3.5-4b"], "loaded")
        self.assertEqual(self.b.admin("GET", "/local/models?engine=three")[0], 404)

    def test_unload_is_everywhere(self) -> None:
        self.engines["two"].state["models"]["qwen3-0.6b"] = "loaded"
        self.assertEqual(self.b.admin("POST", "/models/local:qwen3-0.6b/unload")[0], 200)
        self.assertEqual({e.state["models"]["qwen3-0.6b"] for e in self.engines.values()}, {"unloaded"})


class Configured(unittest.TestCase):
    base = {"GATEWAY_API_KEY": "k" * 40, "GATEWAY_ADMIN_PASSWORD": ADMIN, "GATEWAY_SECRET_KEY": "s" * 40}
    one = {"OPSTEND_AI_ENGINE_1_URL": "https://192.0.2.5:9444", "OPSTEND_AI_ENGINE_1_TOKEN": "t" * 40}

    def test_engines_from_the_environment(self) -> None:
        self.assertEqual(settings.load(self.base).engines, ())
        env = {**self.base, **self.one, "OPSTEND_AI_ENGINE_3_URL": "https://192.0.2.6:9444/v1",
               "OPSTEND_AI_ENGINE_3_TOKEN": "u" * 40, "OPSTEND_AI_ENGINE_3_NAME": "gpu-box",
               "GATEWAY_ENGINE_URL": "https://engine:9444", "GATEWAY_ENGINE_KEY": "e" * 40}  # fmt: skip
        found = settings.load(env).engines
        self.assertEqual([(e.name, e.url, e.control) for e in found],
                         [("engine", "https://engine:9444", 9446), ("engine-1", "https://192.0.2.5:9444", None),
                          ("gpu-box", "https://192.0.2.6:9444", None)])  # fmt: skip

    def test_the_proxy_applies_only_to_wired_engines_and_respects_bypass(self) -> None:
        env = {**self.base, **self.one, "HTTPS_PROXY": "http://egress:3128",
               "GATEWAY_ENGINE_URL": "https://engine:9444", "GATEWAY_ENGINE_KEY": "e" * 40}  # fmt: skip
        bundled, wired = settings.load(env).engines
        self.assertIsNone(bundled.proxy)
        self.assertEqual(wired.proxy, ("egress", 3128))
        _, bypassed = settings.load({**env, "NO_PROXY": "192.0.2.5"}).engines
        self.assertIsNone(bypassed.proxy)
        with self.assertRaisesRegex(Invalid, "HTTPS_PROXY"):
            settings.load({**env, "HTTPS_PROXY": "file://secret"})

    def test_refused(self) -> None:
        for wrong, said in (({"OPSTEND_AI_ENGINE_1_URL": "http://192.0.2.5:9444"}, "_URL"),
                            ({"OPSTEND_AI_ENGINE_1_TOKEN": "short"}, "_TOKEN"),
                            ({"OPSTEND_AI_ENGINE_1_NAME": "a b"}, "_NAME")):  # fmt: skip
            with self.assertRaisesRegex(Invalid, said):
                settings.load({**self.base, **self.one, **wrong})
