"""The operations of `bin/service`."""

from __future__ import annotations

import argparse
import json
import shutil
import time
from pathlib import Path
from typing import Any

from inference import bench, host, keys, render
from inference.api import Api
from inference.config import Config, Model
from inference.render import Paths


def _paths(args: argparse.Namespace) -> Paths:
    return Paths(Path(args.root))


def context_of(config: Config, model: Model) -> int | None:
    """The window one request gets: the context is shared between parallel slots."""
    given = {**config.defaults, **model.options}
    size = given.get("ctx-size")
    parallel = max(1, int(given.get("parallel", 1)))
    if not size:
        return None
    return int(size) if given.get("kv-unified") else int(size) // parallel


def validate(config: Config, _args: argparse.Namespace) -> dict[str, Any]:
    return {
        "result": "valid",
        "scope": "configuration only",
        "engine": f"llama.cpp {config.engine.build} ({config.engine.backend}, {config.engine.arch})",
        "models": [m.id for m in config.models],
    }


def plan(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    steps = []
    if not (host.engine_folder(config, paths) / "llama-server").exists():
        steps.append(f"download the engine {config.engine.url}")
    missing = 0
    for model in config.models:
        for file in model.files():
            target = paths.model_file(file.sha256)
            if not (target.exists() and target.stat().st_size == file.size):
                steps.append(f"download {file.url.rsplit('/', 1)[-1]} for {model.id} ({file.size / 1e9:.1f} GB)")
                missing += file.size
    wanted = render.presets(config, paths)
    if not paths.presets.exists() or paths.presets.read_text() != wanted:
        steps.append("write the model presets")
    groups = host.gpu_groups() if args.root == "/" else None
    wanted_unit = render.unit(config, paths, groups).replace("${CREDENTIALS_DIRECTORY}", "%d")
    if not paths.unit.exists() or paths.unit.read_text() != wanted_unit:
        steps.append("write the service and restart it")
    return {
        "result": "planned",
        "changes_nothing": True,
        "download_bytes": missing,
        "steps": steps or ["nothing to do"],
    }


def _api(config: Config, paths: Paths) -> Api:
    known = keys.read(paths.keys)
    if "service" not in known:
        raise RuntimeError("the service is not installed: run apply")
    return Api(config.port, paths.cert, known["service"], local_address(config))


def local_address(config: Config) -> str:
    """Where this machine reaches its own server: where it listens, or loopback."""
    return "127.0.0.1" if config.host in ("0.0.0.0", "::") else config.host


def apply(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    live = args.root == "/"
    if live:
        host.packages(config)
        uid = host.user()
    else:
        uid = 999
    changed: list[str] = []
    folder = host.install_engine(config, paths)
    if host.link(folder, paths.current):
        changed.append("engine")
    paths.models.mkdir(parents=True, exist_ok=True)
    for model in config.models:
        for file in model.files():
            host.fetch(file, paths.model_file(file.sha256))
    for directory in (paths.models, paths.models.parent):
        directory.chmod(0o755)
    for file in paths.models.glob("*.gguf"):
        file.chmod(0o644)
    paths.etc.mkdir(parents=True, exist_ok=True)
    paths.etc.chmod(0o755)
    if host.certificate(config, paths):
        changed.append("certificate")
    if "service" not in keys.read(paths.keys):
        keys.add(paths.keys, "service")  # this tool's own, for health and bench
        changed.append("keys")
    if host.write(paths.presets, render.presets(config, paths)):
        changed.append("models")
    groups = host.gpu_groups() if live else None
    unit = render.unit(config, paths, groups).replace("${CREDENTIALS_DIRECTORY}", "%d")
    if host.write(paths.unit, unit):
        changed.append("service")
    if host.write(paths.fence, render.fence(config, uid), 0o644) | host.write(
        paths.fence_unit, render.fence_unit(paths)
    ):
        changed.append("fence")
    if not live:
        return {"result": "written", "changed": changed}
    host.systemctl("daemon-reload")
    host.systemctl("enable", "-q", "inference-fence.service", "inference.service")
    host.systemctl("restart", "inference-fence.service")
    active = host.systemctl("is-active", "-q", "inference.service", check=False).returncode == 0
    if changed or not active:
        host.systemctl("restart", "inference.service")
    api = _api(config, paths)
    for _ in range(600):
        if api.healthy():
            break
        if host.systemctl("is-failed", "-q", "inference.service", check=False).returncode == 0:
            raise RuntimeError("the service failed: journalctl -u inference")
        time.sleep(1)
    else:
        raise RuntimeError("the API did not become healthy: journalctl -u inference")
    return {"result": "applied", "changed": changed or ["nothing"]}


def status(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    active = host.run("systemctl", "is-active", "inference.service", check=False).stdout.strip()
    found: dict[str, Any] = {"result": "observed", "observed": True, "service_state": active or "unknown"}
    if active == "active":
        api = _api(config, paths)
        found["models"] = [
            {"id": m["id"], "state": (m.get("status") or {}).get("value")} for m in api.models()
        ]
    return found


def health(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    api = _api(config, paths)
    if not api.healthy():
        return {"result": "unhealthy", "reason": "the API does not answer"}
    default = next((m for m in config.models if m.default), config.models[0])
    if not default.tools:
        return {"result": "healthy", "model": default.id, "tools": "not expected"}
    checked = bench.tool_check(
        api, default.id, {"temperature": 0, "chat_template_kwargs": {"enable_thinking": False}}
    )
    if not checked["works"]:
        return {"result": "unhealthy", "reason": f"{default.id} did not call a tool correctly", **checked}
    return {"result": "healthy", "model": default.id, "tool_seconds": checked.get("seconds")}


def measure(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    api = _api(config, _paths(args))
    chosen = [m for m in config.models if args.model in (None, m.id)]
    if not chosen:
        raise ValueError(f"there is no model {args.model}")
    return {"result": "measured", "measurements": [bench.measure(api, m.id) for m in chosen]}


def models(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    api = _api(config, _paths(args))
    # Asking for what is already so changes nothing, and is no error.
    already = {"load": ("loaded", "loading"), "unload": ("unloaded",)}
    for action, wanted in (("load", args.load), ("unload", args.unload)):
        if wanted:
            if wanted not in {m.id for m in config.models}:
                raise ValueError(f"there is no model {wanted}")
            state = next(
                ((s.get("status") or {}).get("value") for s in api.models() if s["id"] == wanted),
                None,
            )
            if state not in already[action]:
                api.request(f"/models/{action}", {"model": wanted})
    return {
        "result": "listed",
        "models": [
            {
                "id": m.id,
                "default": m.default,
                "context": context_of(config, m),
                "license": m.license,
                "state": next(
                    ((s.get("status") or {}).get("value") for s in api.models() if s["id"] == m.id),
                    None,
                ),
            }
            for m in config.models
        ],
    }


def key(_config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    if args.add:
        value = keys.add(paths.keys, args.add)
        host.systemctl("restart", "inference.service", check=False)
        return {"result": "added", "client": args.add, "api_key": value}
    if args.revoke:
        if args.revoke == "service":
            raise ValueError("the service's own key stays")
        keys.revoke(paths.keys, args.revoke)
        host.systemctl("restart", "inference.service", check=False)
        return {"result": "revoked", "client": args.revoke}
    return {"result": "listed", "clients": sorted(keys.read(paths.keys))}


def connect(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    known = keys.read(paths.keys)
    if args.client not in known:
        known[args.client] = keys.add(paths.keys, args.client)
        host.systemctl("restart", "inference.service", check=False)
    name = config.names[0]
    shown = f"[{name}]" if ":" in name else name
    return {
        "result": "connection",
        "api": "openai",
        "url": f"https://{shown}:{config.port}/v1",
        "ca_pem": paths.cert.read_text(),
        "api_key": known[args.client],
        "models": [
            {"id": m.id, "context_tokens": context_of(config, m), "tools": m.tools, "default": m.default}
            for m in config.models
        ],
    }


def destroy(_config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    for name in ("inference.service", "inference-fence.service"):
        host.systemctl("disable", "--now", "-q", name, check=False)
    for file in (paths.unit, paths.fence_unit):
        file.unlink(missing_ok=True)
    host.systemctl("daemon-reload", check=False)
    paths.current.unlink(missing_ok=True)
    shutil.rmtree(paths.engines, ignore_errors=True)
    kept = ["models in " + str(paths.models), "keys and certificate in " + str(paths.etc)]
    if args.purge:
        shutil.rmtree(paths.models, ignore_errors=True)
        shutil.rmtree(paths.etc, ignore_errors=True)
        kept = []
    return {"result": "destroyed", "kept": kept}


OPERATIONS = {
    "validate": validate,
    "plan": plan,
    "apply": apply,
    "status": status,
    "health": health,
    "bench": measure,
    "models": models,
    "key": key,
    "connect": connect,
    "destroy": destroy,
}


def show(result: dict[str, Any]) -> None:
    """For people. Keys appear only when somebody asked for one (key --add, connect)."""
    if result["result"] in ("measured", "connection", "listed"):
        print(json.dumps(result, indent=2))
        return
    line = f"{result['operation']}: {result['result']}"
    if "error" in result or "reason" in result:
        line += f" ({result.get('error') or result.get('reason')})"
    print(line)
    for step in result.get("steps", []) + result.get("changed", []):
        print(f"  {step}")
    for model in result.get("models", []):
        print(f"  {model}")
    if "api_key" in result:
        print(f"  key for {result['client']}: {result['api_key']}")
