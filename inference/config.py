"""The configuration: which engine, which models, how they run. Checked strictly, since
it decides what is downloaded and which options a server gets.
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from inference import templates

ENGINE_RELEASES = "https://github.com/ggml-org/llama.cpp/releases/download"
BACKENDS = ("vulkan", "rocm", "cuda", "cpu")
ARCHES = ("x64", "arm64")
MODEL_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
SHA256 = re.compile(r"[0-9a-f]{64}")
# Options a configuration may pass to llama-server. Everything about where it listens,
# who may use it, where files come from and what it may reach is set by this service;
# llama-server's built-in agent tools and file access are never turned on.
TUNING: dict[str, type] = {
    "ctx-size": int,
    "n-gpu-layers": int,
    "flash-attn": str,
    "batch-size": int,
    "ubatch-size": int,
    "threads": int,
    "threads-batch": int,
    "parallel": int,
    "kv-unified": bool,
    "cache-type-k": str,
    "cache-type-v": str,
    "cache-reuse": int,
    "cache-ram": int,
    "ctx-checkpoints": int,
    "spec-type": str,
    "spec-draft-n-max": int,
    "spec-draft-n-min": int,
    "n-gpu-layers-draft": int,
    "mmap": bool,
    "mlock": bool,
    "reasoning": str,  # on, off or auto: whether the model thinks before answering
    "reasoning-effort": str,
    "reasoning-budget": int,
    "n-predict": int,
    "fit": str,
    "sleep-idle-seconds": int,
    "embedding": bool,
    "pooling": str,
}
VALUE = re.compile(r"[A-Za-z0-9._:,-]{1,64}")
# Formats that run code when loaded (pickle) or that llama.cpp does not read: refused by name.
PICKLE = re.compile(r"\.(bin|pt|pth|ckpt|pkl|pickle|joblib|npy|npz|safetensors)$", re.I)


class Invalid(ValueError):
    pass


@dataclass(frozen=True)
class File:
    url: str
    sha256: str
    size: int


@dataclass(frozen=True)
class Model:
    id: str
    model: File
    draft: File | None = None
    projector: File | None = None
    options: dict[str, Any] = field(default_factory=dict)
    default: bool = False  # loaded when the service starts
    license: str = ""
    tools: bool = True  # whether it is expected to call tools; `bench` checks it
    template: str = ""  # the reviewed chat template (templates/) the engine uses for it
    accept_template: tuple[str, ...] = ()  # SHA-256 of shipped templates accepted despite a finding

    def files(self) -> list[File]:
        return [f for f in (self.model, self.draft, self.projector) if f is not None]


@dataclass(frozen=True)
class Engine:
    build: str
    backend: str
    arch: str
    sha256: str

    @property
    def url(self) -> str:
        flavour = "" if self.backend == "cpu" else f"{self.backend}-"
        if self.backend == "rocm":
            flavour = "rocm-10.0-"
        if self.backend == "cuda":
            flavour = "cuda-13.5-"
        return f"{ENGINE_RELEASES}/{self.build}/llama-{self.build}-bin-ubuntu-{flavour}{self.arch}.tar.gz"


@dataclass(frozen=True)
class Config:
    environment: str
    engine: Engine
    host: str
    port: int
    names: list[str]  # names and addresses the TLS certificate is for
    allow_from: list[str]  # networks that may connect
    models_max: int
    defaults: dict[str, Any]
    models: list[Model]
    source: dict[str, Any] = field(default_factory=dict, compare=False)  # as it was given
    malware_scan: bool = False  # ClamAV on every model file that fits (inference/malware.py)

    def canonical(self) -> str:
        """The configuration as text that is the same for the same content."""
        return json.dumps(self.source, sort_keys=True, separators=(",", ":"))


def _exactly(value: Any, what: str, required: set[str], optional: frozenset[str] | set[str] = frozenset()) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise Invalid(f"{what} must be an object")
    keys = set(value)
    if missing := required - keys:
        raise Invalid(f"{what} lacks {sorted(missing)[0]!r}")
    if unknown := keys - required - set(optional):
        raise Invalid(f"{what} has no {sorted(unknown)[0]!r}")
    return value


def _file(value: Any, what: str) -> File:
    d = _exactly(value, what, {"url", "sha256", "size"})
    if not str(d["url"]).startswith("https://"):
        raise Invalid(f"{what}: the url must begin with https://")
    if not SHA256.fullmatch(str(d["sha256"])):
        raise Invalid(f"{what}: sha256 must be 64 hex digits")
    if not isinstance(d["size"], int) or d["size"] <= 0:
        raise Invalid(f"{what}: size must be the file's length in bytes")
    return File(d["url"], d["sha256"], d["size"])


def options(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise Invalid(f"{what} must be an object")
    for name, given in value.items():
        kind = TUNING.get(name)
        if kind is None:
            raise Invalid(f"{what}: {name!r} is not a tuning option this service passes on")
        if type(given) is not kind:
            raise Invalid(f"{what}: {name!r} must be a {kind.__name__}")
        if isinstance(given, str) and not VALUE.fullmatch(given):
            raise Invalid(f"{what}: {name!r} has an unexpected value")
    return dict(value)


def parse(raw: Any) -> Config:
    top = _exactly(
        raw,
        "the configuration",
        {"service", "environment", "engine", "listen", "models"},
        {"models_max", "defaults", "malware_scan"},
    )
    if top["service"] != "inference":
        raise Invalid("service must be 'inference'")
    if not MODEL_ID.fullmatch(str(top["environment"])):
        raise Invalid("environment must be a short name")
    e = _exactly(top["engine"], "engine", {"name", "build", "backend", "arch", "sha256"})
    if e["name"] != "llama.cpp":
        raise Invalid("the only engine is llama.cpp")
    if not re.fullmatch(r"b[0-9]{1,7}", str(e["build"])):
        raise Invalid("engine.build is a llama.cpp build such as b12835")
    if e["backend"] not in BACKENDS or e["arch"] not in ARCHES:
        raise Invalid(f"engine.backend is one of {BACKENDS}, engine.arch one of {ARCHES}")
    if not SHA256.fullmatch(str(e["sha256"])):
        raise Invalid("engine.sha256 must be the checksum of that release file")
    listen = _exactly(top["listen"], "listen", {"host", "port", "names", "allow_from"})
    try:
        ipaddress.ip_address(listen["host"])
        allow = [str(ipaddress.ip_network(n)) for n in listen["allow_from"]]
    except (ValueError, TypeError) as exc:
        raise Invalid(f"listen: {exc}") from exc
    if not isinstance(listen["port"], int) or not 1024 <= listen["port"] <= 65535:
        raise Invalid("listen.port must be between 1024 and 65535")
    names = listen["names"]
    if not isinstance(names, list) or not names or not all(
        isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9.:-]{1,253}", n) for n in names
    ):
        raise Invalid("listen.names: the names and addresses clients use, for the certificate")
    if not allow:
        raise Invalid("listen.allow_from: name the networks that may connect")
    models: list[Model] = []
    if not isinstance(top["models"], list) or not top["models"]:
        raise Invalid("models must be a list with at least one model")
    for entry in top["models"]:
        d = _exactly(
            entry,
            "a model",
            {"id", "model", "license"},
            {"draft", "projector", "options", "default", "tools", "template", "accept_template"},
        )
        if not MODEL_ID.fullmatch(str(d["id"])):
            raise Invalid("a model id has small letters, digits, '.', '_' or '-'")
        what = f"model {d['id']}"
        if "template" not in d:
            raise Invalid(f"{what}: name its reviewed chat template (templates/index.json), e.g. \"template\": "
                          "\"qwen3\"; the template inside a model file is never used")  # fmt: skip
        if str(d["template"]) not in templates.index():
            raise Invalid(f"{what}: no reviewed chat template {d['template']!r}; there are: "
                          f"{', '.join(sorted(templates.index()))}")  # fmt: skip
        accepted = d.get("accept_template", [])
        if not isinstance(accepted, list) or not all(SHA256.fullmatch(str(a)) for a in accepted):
            raise Invalid(f"{what}: accept_template is a list of SHA-256 sums of shipped chat templates")
        for part in ("model", "draft", "projector"):
            if isinstance(d.get(part), dict) and PICKLE.search(str(d[part].get("url", "")).split("?")[0]):
                raise Invalid(f"{what}: {part}: only GGUF files are used; this format can run code when loaded")
        models.append(
            Model(
                id=d["id"],
                model=_file(d["model"], f"{what}: model"),
                draft=_file(d["draft"], f"{what}: draft") if d.get("draft") else None,
                projector=_file(d["projector"], f"{what}: projector") if d.get("projector") else None,
                options=options(d.get("options", {}), f"{what}: options"),
                default=bool(d.get("default", False)),
                license=str(d["license"]),
                tools=bool(d.get("tools", True)),
                template=str(d["template"]),
                accept_template=tuple(str(a) for a in accepted),
            )
        )
    if len({m.id for m in models}) != len(models):
        raise Invalid("model ids must be different")
    models_max = top.get("models_max", 1)
    if not isinstance(models_max, int) or not 1 <= models_max <= 16:
        raise Invalid("models_max is how many models stay loaded at once, 1 to 16")
    if sum(m.default for m in models) > models_max:
        raise Invalid("more default models than may be loaded at once")
    if top.get("malware_scan", "off") not in ("off", "on"):
        raise Invalid("malware_scan is off or on: whether ClamAV scans model files (docs/model-files.md)")
    return Config(
        environment=top["environment"],
        engine=Engine(e["build"], e["backend"], e["arch"], e["sha256"]),
        host=listen["host"],
        port=listen["port"],
        names=list(names),
        allow_from=allow,
        models_max=models_max,
        defaults=options(top.get("defaults", {}), "defaults"),
        models=models,
        source=json.loads(json.dumps(raw)),
        malware_scan=top.get("malware_scan") == "on",
    )


def load(path: str | Path) -> Config:
    return parse(json.loads(Path(path).read_text(encoding="utf-8")))
