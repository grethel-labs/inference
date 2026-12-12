"""The stable interface, pinned (docs/interfaces.md, "Compatibility").

Everything other programs rely on is read from the code and compared with
`tests/contract.json`:

- something pinned that is gone or changed fails: within a major version it may not be
  removed or renamed; it is deprecated first (release notes, "Deprecated");
- something new that is not pinned fails too, so that each addition to the interface
  is a decision: add it to docs/interfaces.md and run

      python3 tests/test_contract.py --write

  which writes what the code has now into tests/contract.json (`env_internal` is kept:
  variables there are for tests and image builds, not part of the interface).
"""

from __future__ import annotations

import ast
import json
import re
import sys
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from inference import config, container, manage, memory  # noqa: E402

try:
    import yaml
except ImportError:  # pragma: no cover - CI installs tests/requirements.txt
    yaml = None
try:
    from gateway import cli as gateway_cli
    from gateway.common import Model
except ImportError:  # pragma: no cover - the gateway needs cryptography (tests/requirements.txt)
    gateway_cli = None  # type: ignore[assignment]

CONTRACT = ROOT / "tests" / "contract.json"
DOCS = ROOT / "docs" / "interfaces.md"
ADAPTERS = ("adapter.yaml", "adapter-vulkan.yaml", "inference-gateway.yaml", "inference-gateway-vulkan.yaml",
            "inference-gateway-remote.yaml", "inference-engine.yaml", "inference-engine-vulkan.yaml")  # fmt: skip
VARIABLE = re.compile(r"(INFERENCE|GATEWAY)_[A-Z_]+")


def _constants(path: Path) -> list[str]:
    return [n.value for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.Constant)
            and isinstance(n.value, str)]  # fmt: skip


def environment() -> list[str]:
    """Every variable the code reads by name. `NAME_FILE` is read for each secret (see
    `_secret`); those are listed in the contract as well.
    """
    found = set()
    for path in [*(ROOT / "inference").glob("*.py"), *(ROOT / "gateway").glob("*.py")]:
        found |= {c for c in _constants(path) if VARIABLE.fullmatch(c)}
    for path in (ROOT / "inference" / "container.py", ROOT / "gateway" / "settings.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_secret":
                name = node.args[1]
                assert isinstance(name, ast.Constant), f"{path.name}: _secret is called with a name, not a variable"
                found.add(f"{name.value}_FILE")
    return sorted(found)


def config_keys() -> dict[str, list[str]]:
    """The keys of the host's configuration file: the sets `config._exactly` is given."""
    found: dict[str, list[str]] = {}
    tree = ast.parse((ROOT / "inference" / "config.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_exactly":
            what = node.args[1]
            name = what.value if isinstance(what, ast.Constant) else "a file (model, draft, projector)"
            keys: list[str] = []
            for part in node.args[2:]:
                keys += [e.value for e in getattr(part, "elts", []) if isinstance(e, ast.Constant)]
            found[str(name)] = sorted(keys)
    return found


def control_api() -> list[str]:
    """The engine's control API: the paths each handler of inference/control.py answers."""
    found = []
    tree = ast.parse((ROOT / "inference" / "control.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name.startswith("do_"):
            for c in ast.walk(node):
                if isinstance(c, ast.Constant) and isinstance(c.value, str) and c.value.startswith("/control/v1/"):
                    path = re.sub(r"\(.*\)", "{id}", c.value)
                    found.append(f"{node.name[3:]} {path}")
    return sorted(set(found))


def gateway_api() -> list[str]:
    document = json.loads((ROOT / "gateway" / "openapi.json").read_text())
    return sorted(f"{m.upper()} {p}" for p, ops in document["paths"].items() for m in ops
                  if m in ("get", "post", "delete", "put", "patch"))  # fmt: skip


def gateway_errors() -> list[str]:
    """The `code` of every error the gateway answers with (OpenAI's error object)."""
    found = {"gateway_error"}
    for path in (ROOT / "gateway").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "GatewayError":
                code = node.args[2] if len(node.args) > 2 else next((k.value for k in node.keywords if k.arg == "code"),
                                                                     None)  # fmt: skip
                if isinstance(code, ast.Constant):
                    found.add(code.value)
    return sorted(found)


def model_fields() -> dict[str, list[str]]:
    full = Model("local:x", "engine", "local", context=1, tools=True, loaded=True, default=True, performance=1,
                 price=1, value=1, size=1, memory_mb=1)  # fmt: skip
    alias = Model("local:high", "engine", "local", alias=True, resolves_to="local:x", performance=1, price=1, value=1)
    remote = Model("account:x", "account", "cloud", catalog_state="fresh", catalog_access="account",
                   catalog_checked_at="2026-12-11T00:00:00Z")  # fmt: skip
    return {"model": sorted(set(full.listed()) | remote.listed().keys()),
            "alias": sorted(set(alias.listed()) | remote.but(alias=True).listed().keys()),
            "managed": sorted(set(full.managed()) | remote.managed().keys())}  # fmt: skip


def adapters() -> dict[str, Any]:
    found: dict[str, Any] = {}
    for name in ADAPTERS:
        manifest = yaml.safe_load((ROOT / "integration" / "opstend" / name).read_text())
        found[name] = {
            "id": manifest["id"],
            "provides": manifest.get("provides", []),
            "settings": {s["name"]: {k: s[k] for k in ("type", "env", "service", "options") if k in s}
                         for s in manifest.get("settings", [])},
            "actions": {a["id"]: a["command"] for a in manifest.get("actions", [])},
            "services": {s["name"]: {"ports": sorted(p["container"] for p in s.get("ports", [])),
                                     "volumes": {v["name"]: v["path"] for v in s.get("volumes", [])}}
                         for s in manifest.get("services", [])},
        }  # fmt: skip
    return found


def current() -> dict[str, Any]:
    from inference import table

    return {
        "gateway_api": gateway_api(),
        "gateway_error_codes": gateway_errors(),
        "gateway_model_fields": model_fields(),
        "gateway_commands": [o for o in gateway_cli.OPERATIONS if not o.startswith("build-")],
        "control_api": control_api(),
        "artifact_types": sorted(config.ARTIFACT_TYPES),
        "embedding_placement": ["auto", "cpu"],
        "lazy_modes": sorted(config.LAZY_MODES),
        "load_modes": sorted(config.LOAD_MODES),
        "memory_estimate_fields": sorted(memory.estimate(
            config.Model("contract", config.File("https://example.invalid/test.gguf", "a" * 64, 1)), "cpu", False, {}
        )),
        "service_commands": sorted(manage.OPERATIONS),
        "container_commands": sorted(["run", *container.OPERATIONS]),
        "config_keys": config_keys(),
        "tuning_options": sorted(config.TUNING),
        "model_table": {"schema": 1, "required": sorted(table.REQUIRED), "optional": sorted(table.OPTIONAL)},
        "env": environment(),
        "adapters": adapters(),
    }


def _flat(value: Any, prefix: str = "") -> set[str]:
    """Every item as one line, so that a difference names exactly what differs."""
    if isinstance(value, dict):
        return {line for k, v in value.items() for line in _flat(v, f"{prefix}{k}.")} or {prefix.rstrip(".")}
    if isinstance(value, list):
        return {f"{prefix}{json.dumps(v) if not isinstance(v, str) else v}" for v in value} or {prefix.rstrip(".")}
    return {f"{prefix.rstrip('.')} = {json.dumps(value)}"}


@unittest.skipIf(yaml is None or gateway_cli is None, "needs PyYAML and cryptography (tests/requirements.txt)")
class Contract(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        self.pinned = json.loads(CONTRACT.read_text())
        self.found = current()
        internal = set(self.pinned["env_internal"])
        self.found["env"] = [v for v in self.found["env"] if v not in internal]

    def test_nothing_stable_is_gone_or_changed(self) -> None:
        pinned = {k: v for k, v in self.pinned.items() if not k.startswith("_") and k != "env_internal"}
        gone = sorted(_flat(pinned) - _flat(self.found))
        self.assertEqual(gone, [], "part of the stable interface (docs/interfaces.md#compatibility) is gone or "
                                   "changed; that needs a new major version, after a deprecation")  # fmt: skip

    def test_nothing_is_added_without_a_decision(self) -> None:
        pinned = {k: v for k, v in self.pinned.items() if not k.startswith("_") and k != "env_internal"}
        new = sorted(_flat(self.found) - _flat(pinned))
        self.assertEqual(new, [], "new in the interface: document it in docs/interfaces.md, then "
                                  "python3 tests/test_contract.py --write")  # fmt: skip

    def test_the_internal_variables_are_still_read(self) -> None:
        self.assertLessEqual(set(self.pinned["env_internal"]), set(environment()))

    def test_every_stable_name_is_documented(self) -> None:
        text = DOCS.read_text()
        names = [*self.found["env"], *self.found["service_commands"], *self.found["container_commands"],
                 *self.found["gateway_commands"], *self.found["gateway_error_codes"], *self.found["tuning_options"]]
        names += self.found["control_api"]
        for adapter in self.found["adapters"].values():
            names += list(adapter["settings"])
        missing = sorted({n for n in names if f"`{n}`" not in text and f"`{n} " not in text})
        self.assertEqual(missing, [], f"not in {DOCS.relative_to(ROOT)}")

    def test_the_documented_paths_are_the_routed_ones(self) -> None:
        text = DOCS.read_text()
        for line in self.found["gateway_api"]:
            method, path = line.split(" ", 1)
            self.assertIn(path, text, line)


def write() -> None:
    pinned = json.loads(CONTRACT.read_text()) if CONTRACT.exists() else {}
    found = current()
    internal = pinned.get("env_internal", [])
    found["env"] = [v for v in found["env"] if v not in internal]
    out = {"_about": pinned.get("_about", "The stable interface; see tests/test_contract.py and docs/interfaces.md."),
           **found, "env_internal": internal}  # fmt: skip
    CONTRACT.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
    print(f"wrote {CONTRACT.relative_to(ROOT)}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        write()
    else:
        unittest.main()
