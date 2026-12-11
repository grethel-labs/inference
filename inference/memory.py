"""Memory estimates for admission and display. Byte counts are physical allocations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from inference import gguf
from inference.config import Config, File, Model

MIB = 2**20
CACHE_TYPES = {name.lower(): (block, size) for name, block, size in gguf.TYPES.values()}


def _row(width: int, kind: str) -> int:
    block, size = CACHE_TYPES.get(kind, (1, 4))
    return (width + block - 1) // block * size


def estimate(
    model: Model,
    backend: str,
    unified: bool,
    defaults: dict[str, Any],
    headers: dict[File, gguf.Header] | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Full-residency estimate. Mapped bytes are reported as a subset of weights."""
    opts = {**defaults, **model.options}
    placement = model.embedding_table
    main = model.model.size + sum(a.file.size for a in model.active("shard"))
    extras = sum(f.size for kind in ("draft", "projector") if (f := model.companion(kind)) is not None)
    weights = main
    external = sum(a.file.size for a in model.active("ple"))
    table = external
    if headers:
        embedded = sum(
            t.nbytes for file in [model.model, *(a.file for a in model.active("shard"))]
            for t in headers[file].tensors if t.name == gguf.PLE_TENSOR
        )
        table = external or embedded
        weights -= embedded

    is_cpu = backend == "cpu" or opts.get("n-gpu-layers") == 0
    table_on_cpu = (is_cpu or (placement is not None and placement.placement == "cpu")
                    or model.tensor_placement.get(gguf.PLE_TENSOR) == "CPU")
    cpu_weights = (weights + extras if is_cpu else 0) + (table if table_on_cpu else 0)
    gpu_weights = table if not table_on_cpu and gguf.PLE_TENSOR in model.tensor_placement else 0
    if headers and not is_cpu:
        all_layers = opts.get("n-gpu-layers", 0) >= 999
        for file in [model.model, *(a.file for a in model.active("shard"))]:
            for t in headers[file].tensors:
                if t.name == gguf.PLE_TENSOR:
                    continue
                buffer = model.tensor_placement.get(t.name)
                if buffer == "CPU" or t.name == "token_embd.weight":
                    cpu_weights += t.nbytes
                elif buffer or all_layers:
                    gpu_weights += t.nbytes
    gpu_weights = min(gpu_weights, weights + table + extras - cpu_weights)
    mapped = not (placement and placement.load_mode in ("none", "mlock", "dio")) and opts.get("mmap", True)
    lazy = bool(placement and placement.lazy_mode in ("auto", "on") and table_on_cpu and mapped)
    token_count = opts.get("ctx-size") or None
    primary = headers.get(model.model) if headers else None
    if token_count is None and primary:
        arch = primary.metadata.get("general.architecture")
        token_count = primary.metadata.get(f"{arch}.context_length")
    parallel = opts.get("parallel", 4)
    if parallel < 1:
        parallel = 4
    kv = recurrent = compute = overhead = total = None
    if (profile == "qwen4-35b-a3b" or (primary and primary.metadata.get("general.name") == "Qwen4-35B-A3B")) and token_count:
        # Ten full-attention layers in the trunk, each with a two-head K/V cache
        # and a separate indexer cache containing keys and pooled keys.
        attention_layers = 11 if opts.get("spec-type") == "draft-mtp" else 10
        cache_k = opts.get("cache-type-k", "f16")
        cache_v = opts.get("cache-type-v", "f16")
        kv = attention_layers * token_count * (_row(512, cache_k) + _row(512, cache_v) + _row(256, cache_k))
        # Thirty recurrent layers with F32 convolution and SSM state per slot.
        checkpoints = max(0, opts.get("ctx-checkpoints", 32))
        recurrent = 4 * parallel * (30 * (3 * (4096 + 2 * 16 * 128) + 128 * 4096) + 3 * 4 * 2048)
        recurrent *= 1 + checkpoints
        # Reserve workspace for sparse attention and prefill. The backend decides the actual graph buffers.
        compute = 2 * 2**30 + token_count * max(1, opts.get("ubatch-size", 512)) * 4
        overhead = 2**30 + max(0, opts.get("cache-ram", 8192)) * MIB
        total = weights + table + extras + kv + recurrent + compute + overhead
    return {
        "primary_weights_bytes": weights,
        "embedding_table_bytes": table,
        "companion_weights_bytes": extras,
        "cpu_weights_bytes": cpu_weights,
        "gpu_weights_bytes": gpu_weights,
        "unassigned_weights_bytes": weights + table + extras - cpu_weights - gpu_weights,
        "mapped_file_bytes": main + external if mapped else 0,
        "lazy_embedding_bytes": table if lazy else 0,
        "kv_cache_bytes": kv,
        "recurrent_state_bytes": recurrent,
        "compute_buffer_allowance_bytes": compute,
        "runtime_overhead_allowance_bytes": overhead,
        "estimated_total_bytes": total,
        "estimated_shared_physical_bytes": total if unified else None,
        "unified_memory": unified,
    }


def enforce(config: Config, estimates: list[dict[str, Any]]) -> None:
    if config.memory_budget_mib is None:
        return
    sizes = [item["estimated_total_bytes"] or (
        item["primary_weights_bytes"] + item["embedding_table_bytes"] + item["companion_weights_bytes"]
    ) for item in estimates]
    need = sum(sorted(sizes, reverse=True)[:config.models_max])
    if need > config.memory_budget_mib * MIB:
        raise RuntimeError(f"the models may need {(need + MIB - 1) // MIB} MiB, over the {config.memory_budget_mib} MiB memory budget")


def observed(path: Path = Path("/sys/fs/cgroup/memory.current")) -> dict[str, Any] | None:
    """Linux cgroup memory includes charged page cache. Device accounting varies by driver."""
    try:
        value = int(path.read_text().strip())
    except (OSError, ValueError):
        return None
    return {"scope": "container_cgroup", "bytes": value}
