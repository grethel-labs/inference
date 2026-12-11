"""Validate a model's verified GGUF set and give numbered shards private filenames."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from inference import gguf, memory, screen
from inference.config import NUMBERED, Config, File, Model
if TYPE_CHECKING:
    from inference.render import Paths


def numbered_primary(model: Model) -> bool:
    return NUMBERED.fullmatch(model.model.name) is not None and bool(model.active("shard") or model.active("ple"))


def model_path(model: Model, paths: Paths) -> Path:
    if not numbered_primary(model):
        return paths.model_file(model.model.sha256)
    pins = [(f.name, f.sha256) for f in model.files()]
    folder = hashlib.sha256(json.dumps(pins).encode()).hexdigest()
    return paths.models / ".sets" / folder / model.model.name


def explicit_shards(model: Model, paths: Paths) -> list[Path]:
    return [
        paths.model_file(a.file.sha256)
        for a in model.active("shard") + model.active("ple")
        if a.type == "ple" or not (numbered_primary(model) and NUMBERED.fullmatch(a.file.name))
    ]


def _check_set(model: Model, headers: dict[File, gguf.Header]) -> list[File]:
    primary = headers[model.model]
    parts = model.active("shard")
    ple = model.active("ple")
    loading = [model.model, *(a.file for a in parts)]
    named = [model.model]
    arch = primary.metadata.get("general.architecture")

    def refuse(message: str) -> None:
        raise screen.Refused(f"{model.id}: {message}")

    total = primary.metadata.get("split.count", 1)
    if type(total) is not int or not 1 <= total <= 257:
        refuse("invalid GGUF split count")
    if total > 1:
        first = NUMBERED.fullmatch(model.model.name)
        if first is None or int(first[2]) != 1 or int(first[3]) != total or primary.metadata.get("split.no") != 0:
            raise screen.Refused(f"{model.id}: the primary file must be the first numbered GGUF shard")
        seen = {1}
        for part in parts:
            match = NUMBERED.fullmatch(part.file.name)
            meta = headers[part.file].metadata
            if match is None:
                if meta.get("split.count", 1) != 1:
                    refuse("numbered shards need their numbered GGUF filenames")
                continue
            index = int(match[2])
            if (match[1] != first[1] or int(match[3]) != total or not 2 <= index <= total or index in seen
                    or meta.get("split.no") != index - 1 or meta.get("split.count") != total
                    or meta.get("split.tensors.count") != primary.metadata.get("split.tensors.count")):
                refuse(f"{part.file.name} has incompatible split metadata")
            seen.add(index)
            named.append(part.file)

        tensors = sum(len(headers[f].tensors) for f in named)
        missing = total - len(named)
        if (missing not in (0, 1) or (missing and not ple)
                or primary.metadata.get("split.tensors.count") != tensors + missing):
            refuse("the numbered GGUF set is incomplete or its tensor count is inconsistent")
    elif any(NUMBERED.fullmatch(a.file.name) or headers[a.file].metadata.get("split.count", 1) != 1 for a in parts):
        refuse("numbered shards require a numbered primary file")

    tensors_by_name: dict[str, gguf.Tensor] = {}
    for file in loading:
        head = headers[file]
        if head.metadata.get("general.architecture", arch) != arch:
            refuse(f"{file.name} has an incompatible architecture")
        for tensor in head.tensors:
            if tensor.name in tensors_by_name:
                refuse(f"tensor {tensor.name} occurs in more than one model shard")
            tensors_by_name[tensor.name] = tensor

    if ple:
        part = ple[0]
        head = headers[part.file]
        if len(head.tensors) != 1 or head.tensors[0].name != gguf.PLE_TENSOR:
            refuse(f"{part.file.name} must contain just {gguf.PLE_TENSOR}")
        tensor = head.tensors[0]
        if head.metadata.get("general.architecture", arch) != arch:
            refuse(f"{part.file.name} has an incompatible architecture")
        if part.quantization and gguf.TYPES[tensor.kind][0] != part.quantization.upper():
            refuse(f"{part.file.name} does not match the declared embedding quantization")
        existing = tensors_by_name.get(gguf.PLE_TENSOR)
        if existing and existing.dims != tensor.dims:
            refuse(f"{part.file.name} has a different embedding shape than the model")
        if arch == "qwen4exp":
            width = primary.metadata.get(f"{arch}.embedding_length_per_layer_input")
            offsets = primary.metadata.get(f"{arch}.ple.head_offsets")
            sizes = primary.metadata.get(f"{arch}.ple.head_vocab_sizes")
            if (not isinstance(offsets, list) or not isinstance(sizes, list) or len(offsets) != len(sizes)
                    or not offsets or not all(type(v) is int and v >= 0 for v in offsets + sizes)
                    or len(tensor.dims) != 2 or tensor.dims[0] != width
                    or tensor.dims[1] < max(a + b for a, b in zip(offsets, sizes, strict=True))):
                refuse(f"{part.file.name} does not cover the model's PLE head ranges")
        tensors_by_name[tensor.name] = tensor
    if model.embedding_table and gguf.PLE_TENSOR not in tensors_by_name:
        refuse("embedding_table needs a per-layer embedding tensor in the model or an artifact")
    if unknown := model.tensor_placement.keys() - tensors_by_name.keys():
        refuse(f"tensor placement names an absent tensor {min(unknown)}")

    for kind in ("draft", "projector"):
        companion = model.companion(kind)
        if companion is None:
            continue
        meta = headers[companion].metadata
        if meta.get("split.count", 1) != 1:
            refuse(f"a {kind} must be a single GGUF")
        if model.active(kind) and (meta.get("general.architecture") == "clip") != (kind == "projector"):
            refuse(f"{companion.name} is incompatible with its {kind} role")
    return named


def admit(model: Model, paths: Paths, checks: screen.Screen) -> tuple[list[str], dict[File, gguf.Header]]:
    """Admit each pin before creating any filenames the engine can discover."""
    downloaded = []
    headers = {}
    for file in model.files():
        path = paths.model_file(file.sha256)
        if checks.admit(file, path, model.accept_template):
            downloaded.append(file.url.rsplit("/", 1)[-1])
        try:
            with path.open("rb") as stream:
                headers[file] = gguf.parse(gguf.file_prefix(stream))
        except gguf.Bad as exc:
            raise screen.Refused(f"{file.name}: {exc}") from exc
    named = _check_set(model, headers)
    if numbered_primary(model):
        folder = model_path(model, paths).parent
        for directory in (folder.parent, folder):
            directory.mkdir(mode=0o755, exist_ok=True)
            if directory.is_symlink() or not directory.is_dir():
                raise screen.Refused(f"{directory}: expected a managed shard directory")
        if {path.name for path in folder.iterdir()} - {f.name for f in named}:
            raise screen.Refused(f"{folder}: unexpected files in the managed shard directory")
        for file in named:
            link = folder / file.name
            target = Path("../..") / paths.model_file(file.sha256).name
            try:
                link.symlink_to(target)
            except FileExistsError:
                if not link.is_symlink() or link.readlink() != target:
                    raise screen.Refused(f"{link}: unexpected entry in the managed shard directory") from None
    return downloaded, headers


def prepare(config: Config, paths: Paths, checks: screen.Screen) -> tuple[list[str], dict[str, dict[str, Any]]]:
    downloaded: list[str] = []
    estimates = {}
    for model in config.models:
        names, headers = admit(model, paths, checks)
        downloaded.extend(names)
        estimates[model.id] = memory.estimate(model, config.engine.backend, config.unified_memory, config.defaults, headers)
    memory.enforce(config, list(estimates.values()))
    return downloaded, estimates
