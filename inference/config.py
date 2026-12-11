"""The configuration: which engine, which models, how they run. Checked strictly, since
it decides what is downloaded and which options a server gets.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from inference import templates

ENGINE_RELEASES = "https://github.com/ggml-org/llama.cpp/releases/download"
HUB = "https://huggingface.co"
REPOSITORY = re.compile(r"[A-Za-z0-9._-]{1,96}/[A-Za-z0-9._-]{1,96}")
REVISION = re.compile(r"[0-9a-f]{40}")
FILENAME = re.compile(r"[A-Za-z0-9._+/-]{1,255}")
NUMBERED = re.compile(r"([A-Za-z0-9._+-]+)-(\d{5})-of-(\d{5})\.gguf")
ARTIFACT_TYPES = ("shard", "ple", "draft", "projector")
LOAD_MODES = ("auto", "none", "mmap", "mlock", "mmap+mlock", "dio")
LAZY_MODES = ("auto", "on", "off")
KV_TYPES = ("f32", "f16", "bf16", "q8_0", "q4_0", "q4_1", "iq4_nl", "q5_0", "q5_1")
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

    @property
    def name(self) -> str:
        return urlsplit(self.url).path.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class Artifact:
    type: str
    file: File
    required: bool
    enabled: bool
    quantization: str = ""


@dataclass(frozen=True)
class EmbeddingTable:
    placement: str = "auto"
    lazy_mode: str | None = None
    load_mode: str | None = None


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

    artifacts: tuple[Artifact, ...] = ()
    embedding_table: EmbeddingTable | None = None
    tensor_placement: dict[str, str] = field(default_factory=dict)
    quantization: str = ""

    def active(self, kind: str) -> list[Artifact]:
        return [artifact for artifact in self.artifacts if artifact.type == kind and artifact.enabled]

    def companion(self, kind: str) -> File | None:
        active = self.active(kind)
        return active[0].file if active else self.draft if kind == "draft" else self.projector

    def files(self) -> list[File]:
        return [f for f in (self.model, self.draft, self.projector) if f is not None] + [
            a.file for a in self.artifacts if a.enabled
        ]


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
    memory_budget_mib: int | None = None
    unified_memory: bool = False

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
    if not isinstance(d["url"], str) or not d["url"].startswith("https://"):
        raise Invalid(f"{what}: the url must begin with https://")
    return _pinned(d, d["url"], what)


def _pinned(d: dict[str, Any], url: str, what: str) -> File:
    if PICKLE.search(urlsplit(url).path):
        raise Invalid(f"{what}: only GGUF files are used; this format can run code when loaded")
    if not isinstance(d["sha256"], str) or not SHA256.fullmatch(d["sha256"]):
        raise Invalid(f"{what}: sha256 must be 64 hex digits")
    if type(d["size"]) is not int or d["size"] <= 0:
        raise Invalid(f"{what}: size must be the file's length in bytes")
    return File(url, d["sha256"], d["size"])


def repository_file(d: dict[str, Any], what: str, source: str = HUB) -> File:
    repository, revision, filename = (d.get(key) for key in ("repository", "revision", "file"))
    if not isinstance(repository, str) or not REPOSITORY.fullmatch(repository) or ".." in repository:
        raise Invalid(f"{what}: repository must be OWNER/NAME")
    if not isinstance(revision, str) or not REVISION.fullmatch(revision):
        raise Invalid(f"{what}: revision must be a full lowercase commit SHA")
    if (not isinstance(filename, str) or not FILENAME.fullmatch(filename)
            or any(part in ("", ".", "..") for part in filename.split("/"))
            or not filename.endswith((".gguf", ".gguf_file"))):
        raise Invalid(f"{what}: file must be a relative GGUF filename in the repository")
    return _pinned(d, f"{source}/{repository}/resolve/{revision}/{filename}", what)


def _quantization(value: Any, what: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", value):
        raise Invalid(f"{what}: invalid quantization name")
    return value


def _artifact(value: Any, what: str, source: str) -> Artifact:
    d = _exactly(value, "an artifact", {"type", "repository", "revision", "file", "sha256", "size", "required"},
                 {"quantization", "enabled"})
    if d["type"] not in ARTIFACT_TYPES or type(d["required"]) is not bool:
        raise Invalid(f"{what}: artifact needs a type from {ARTIFACT_TYPES} and a boolean required flag")
    enabled = d.get("enabled", d["required"])
    if type(enabled) is not bool or (d["required"] and not enabled):
        raise Invalid(f"{what}: a required artifact cannot be disabled")
    quant = _quantization(d["quantization"], what) if "quantization" in d else ""
    return Artifact(d["type"], repository_file(d, what, source), d["required"], enabled, quant)


def _embedding(value: Any, what: str) -> EmbeddingTable:
    d = _exactly(value, "embedding_table", set(), {"placement", "lazy_mode", "load_mode"})
    placement, lazy, load_mode = d.get("placement", "auto"), d.get("lazy_mode"), d.get("load_mode")
    if placement not in ("auto", "cpu"):
        raise Invalid(f"{what}: embedding_table.placement is auto or cpu")
    if "lazy_mode" in d and lazy not in LAZY_MODES:
        raise Invalid(f"{what}: embedding_table.lazy_mode is one of {LAZY_MODES}")
    if "load_mode" in d and load_mode not in LOAD_MODES:
        raise Invalid(f"{what}: embedding_table.load_mode is one of {LOAD_MODES}")
    if lazy == "on" and (placement != "cpu" or load_mode != "mmap"):
        raise Invalid(f"{what}: lazy loading needs CPU placement and mmap")
    return EmbeddingTable(placement, lazy, load_mode)


def _tensor_placement(value: Any, what: str) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > 256:
        raise Invalid(f"{what}: tensor_placement must map up to 256 tensor names to buffer types")
    for tensor, buffer in value.items():
        if not isinstance(tensor, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,63}", tensor):
            raise Invalid(f"{what}: tensor_placement needs exact tensor names")
        if not isinstance(buffer, str) or not re.fullmatch(r"CPU|(?:Vulkan|CUDA|ROCm)[0-9]{1,2}", buffer):
            raise Invalid(f"{what}: unsupported tensor buffer type {buffer!r}")
    return dict(value)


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
        {"models_max", "defaults", "malware_scan", "memory_budget_mib", "unified_memory"},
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
    source = os.environ.get("INFERENCE_HUB", HUB).rstrip("/")
    models = [parse_model(entry, source) for entry in top["models"]]
    defaults = options(top.get("defaults", {}), "defaults")
    if len({m.id for m in models}) != len(models):
        raise Invalid("model ids must be different")
    models_max = top.get("models_max", 1)
    if not isinstance(models_max, int) or not 1 <= models_max <= 16:
        raise Invalid("models_max is how many models stay loaded at once, 1 to 16")
    if sum(m.default for m in models) > models_max:
        raise Invalid("more default models than may be loaded at once")
    if top.get("malware_scan", "off") not in ("off", "on"):
        raise Invalid("malware_scan is off or on: whether ClamAV scans model files (docs/model-files.md)")
    budget = top.get("memory_budget_mib")
    if "memory_budget_mib" in top and (type(budget) is not int or not 1 <= budget <= 2**30):
        raise Invalid("memory_budget_mib must be a positive number of MiB")
    for model in models:
        validate_model_settings(model, e["backend"], defaults, budget)
    unified = top.get("unified_memory", False)
    if type(unified) is not bool:
        raise Invalid("unified_memory must be a boolean")
    return Config(
        environment=top["environment"],
        engine=Engine(e["build"], e["backend"], e["arch"], e["sha256"]),
        host=listen["host"],
        port=listen["port"],
        names=list(names),
        allow_from=allow,
        models_max=models_max,
        defaults=defaults,
        models=models,
        source=json.loads(json.dumps(raw)),
        malware_scan=top.get("malware_scan") == "on",
        memory_budget_mib=budget,
        unified_memory=unified,
    )


def validate_model_settings(
    model: Model, backend: str, defaults: dict[str, Any], budget: int | None = None
) -> None:
    if budget is not None and model.options.get("cache-ram", defaults.get("cache-ram")) == -1:
        raise Invalid(f"{model.id}: an unlimited prompt cache cannot be used with a memory budget")
    load = model.embedding_table and model.embedding_table.load_mode
    if load and {"mmap", "mlock"} & (defaults.keys() | model.options.keys()):
        raise Invalid(f"{model.id}: load_mode cannot be combined with legacy mmap or mlock options")
    for buffer in model.tensor_placement.values():
        if buffer != "CPU" and buffer.rstrip("0123456789").lower() != backend:
            raise Invalid(f"{model.id}: tensor buffer {buffer} does not match the engine backend")


def parse_model(entry: Any, source: str = HUB) -> Model:
    d = _exactly(
        entry,
        "a model",
        {"id", "model", "license"},
        {"draft", "projector", "options", "default", "tools", "template", "accept_template",
         "artifacts", "embedding_table", "tensor_placement", "quantization"},
    )
    if not isinstance(d["id"], str) or not MODEL_ID.fullmatch(d["id"]):
        raise Invalid("a model id has small letters, digits, '.', '_' or '-'")
    what = f"model {d['id']}"
    if not isinstance(d.get("template"), str) or d["template"] not in templates.index():
        raise Invalid(f"{what}: choose a reviewed chat template from {', '.join(sorted(templates.index()))}; "
                      "the template inside a model file is never used")
    accepted = d.get("accept_template", [])
    if not isinstance(accepted, list) or not all(isinstance(a, str) and SHA256.fullmatch(a) for a in accepted):
        raise Invalid(f"{what}: accept_template is a list of SHA-256 sums of shipped chat templates")
    raw_file = d["model"]
    if isinstance(raw_file, dict) and "repository" in raw_file:
        pinned = _exactly(raw_file, "a repository model file", {"repository", "revision", "file", "sha256", "size"})
        primary = repository_file(pinned, what, source)
    else:
        primary = _file(raw_file, f"{what}: model")
    parts = d.get("artifacts", [])
    if not isinstance(parts, list) or len(parts) > 256:
        raise Invalid(f"{what}: artifacts must be a list of up to 256 files")
    model = Model(
        id=d["id"],
        model=primary,
        draft=_file(d["draft"], f"{what}: draft") if d.get("draft") else None,
        projector=_file(d["projector"], f"{what}: projector") if d.get("projector") else None,
        options=options(d.get("options", {}), f"{what}: options"),
        default=bool(d.get("default", False)),
        license=str(d["license"]),
        tools=bool(d.get("tools", True)),
        template=d["template"],
        accept_template=tuple(accepted),
        artifacts=tuple(_artifact(part, what, source) for part in parts),
        embedding_table=_embedding(d["embedding_table"], what) if "embedding_table" in d else None,
        tensor_placement=_tensor_placement(d.get("tensor_placement", {}), what),
        quantization=_quantization(d["quantization"], what) if "quantization" in d else "",
    )
    for kind in ("ple", "draft", "projector"):
        if len(model.active(kind)) > 1 or (model.active(kind) and d.get(kind)):
            raise Invalid(f"{what}: choose one active {kind} file")
    selected = model.files()
    if len({f.sha256 for f in selected}) != len(selected) and model.artifacts:
        raise Invalid(f"{what}: active artifacts must be distinct files")
    if model.embedding_table and model.embedding_table.placement == "cpu" and "per_layer_token_embd.weight" in model.tensor_placement:
        raise Invalid(f"{what}: embedding_table already sets the placement of per_layer_token_embd.weight")
    return model


def load(path: str | Path) -> Config:
    return parse(json.loads(Path(path).read_text(encoding="utf-8")))
