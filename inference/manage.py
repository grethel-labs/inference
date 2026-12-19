"""The operations of `bin/service`, and those `bin/container` shares with it."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from inference import backup as archive
from inference import artifacts, bench, certs, host, keys, malware, render, screen, templates
from inference.api import Api
from inference.config import Config, Model, parse
from inference.render import Paths


def _paths(args: argparse.Namespace) -> Paths:
    given = getattr(args, "paths", None)
    return given if isinstance(given, Paths) else Paths(Path(args.root))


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
    if config.malware_scan and args.root == "/" and malware.for_host().problem():
        steps.append(f"ClamAV: install {' and '.join(host.SCAN_PACKAGES)} and wait for its signatures")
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
    if not paths.cert.exists():
        steps.append("make a certificate authority and a server certificate")
    return {
        "result": "planned",
        "changes_nothing": True,
        "download_bytes": missing,
        "steps": steps or ["nothing to do"],
    }


def local_address(config: Config) -> str:
    """Where this machine reaches its own server: where it listens, or loopback."""
    if config.host == "::":
        return "::1"
    return "127.0.0.1" if config.host == "0.0.0.0" else config.host


def _api(config: Config, paths: Paths) -> Api:
    known = keys.read(paths.keys)
    if keys.OWN not in known:
        raise RuntimeError("the service is not installed: run apply")
    given = getattr(paths, "given", None)
    if given is not None and given.cert.exists():
        return Api(config.port, given.cert, known[keys.OWN], local_address(config), pinned=True)
    return Api(config.port, paths.tls.trust(), known[keys.OWN], local_address(config))


RESTART_SECONDS = 120
SIGNATURES_SECONDS = 900  # how long apply waits for clamav-freshclam's first download


def _restart(config: Config, args: argparse.Namespace) -> str:
    """Make the server read keys and certificate again, and wait until it answers, so
    that a key printed by this command works when the command returns. Returns what
    happened.
    """
    paths = _paths(args)
    if not paths.container:
        if host.systemctl("restart", "inference.service", check=False).returncode != 0:
            return "not running: run apply"
    else:
        reloads = getattr(paths, "reloads")
        seen = _text(reloads)
        try:
            os.kill(int(getattr(paths, "pid").read_text()), signal.SIGHUP)
        except (OSError, ValueError):
            return "restart the container to use it"
        for _ in range(RESTART_SECONDS * 5):  # the supervisor looks once a second
            if _text(reloads) != seen:
                break
            time.sleep(0.2)
        else:
            return "asked for a restart; it has not happened yet"
    try:
        api = _api(config, paths)
    except RuntimeError:
        return "restarted"
    for _ in range(RESTART_SECONDS):
        if api.healthy():
            return "restarted"
        time.sleep(1)
    return "restarted; the API does not answer yet"


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _wait_healthy(api: Api, failed: Callable[[], bool], seconds: int = 600) -> None:
    for _ in range(seconds):
        if api.healthy():
            return
        if failed():
            raise RuntimeError("the service failed: journalctl -u inference")
        time.sleep(1)
    raise RuntimeError("the API did not become healthy: journalctl -u inference")


def _unit_failed() -> bool:
    return host.systemctl("is-failed", "-q", "inference.service", check=False).returncode == 0


def apply(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    live = args.root == "/"
    if live:
        host.packages(config)
        uid = host.user()
    else:
        uid = 999
    changed: list[str] = []
    # Everything from elsewhere first: a download that fails changes nothing that runs.
    folder = host.install_engine(config, paths)
    paths.models.mkdir(parents=True, exist_ok=True)
    scanner = malware.for_host() if config.malware_scan else None
    checks = screen.Screen(paths.models, scanner)
    scans = [f for m in config.models for f in m.files()
             if f.size <= malware.MAX_FILE and not checks.passed(f, paths.model_file(f.sha256))]  # fmt: skip
    if scanner is not None and scans and live:
        why = malware.wait(scanner, SIGNATURES_SECONDS)  # the service fetches them after the install
        if why:
            host.say(f"ClamAV: {why}")
    artifacts.prepare(config, paths, checks)
    for directory in (paths.models, paths.models.parent):
        directory.chmod(0o755)
    for found in paths.models.glob("*.gguf"):
        if not found.is_symlink() and (found.stat().st_mode & 0o777) != 0o644:
            found.chmod(0o644)
    if host.link(folder, paths.current):
        changed.append("engine")
    paths.etc.mkdir(parents=True, exist_ok=True)
    paths.etc.chmod(0o755)
    changed += host.certificate(config, paths)
    if keys.OWN not in keys.read(paths.keys):
        keys.add(paths.keys, keys.OWN)  # this tool's own, for health and bench
        changed.append("keys")
    if templates.install({m.template for m in config.models}, paths.etc / "templates"):
        changed.append("chat templates")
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
    if (
        host.install_tool(paths)
        | host.write(paths.renew_unit, render.renew_unit(paths))
        | host.write(paths.renew_timer, render.renew_timer())
    ):
        changed.append("renewal timer")
    if not live:
        host.write(paths.applied, config.canonical())
        return {"result": "written", "changed": changed}
    host.systemctl("daemon-reload")
    host.systemctl("enable", "-q", "inference-fence.service", "inference.service")
    host.systemctl("enable", "-q", "--now", "inference-renew.timer")
    host.systemctl("restart", "inference-fence.service")
    active = host.systemctl("is-active", "-q", "inference.service", check=False).returncode == 0
    if [c for c in changed if c != "renewal timer"] or not active:
        host.systemctl("restart", "inference.service")
    _wait_healthy(_api(config, paths), _unit_failed)
    host.write(paths.applied, config.canonical())
    result: dict[str, Any] = {"result": "applied", "changed": changed or ["nothing"]}
    if "authority" in changed:
        result["note"] = "a new certificate authority: give clients the ca_pem that connect shows"
    return result


def previous(paths: Paths) -> Config | None:
    """The configuration that last ran healthy here."""
    try:
        return parse(json.loads(paths.applied.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def describe(config: Config) -> dict[str, Any]:
    return {"engine": f"{config.engine.build}-{config.engine.backend}", "models": [m.id for m in config.models]}


def switch(
    old: Config | None,
    new: Config,
    do_apply: Callable[[Config], dict[str, Any]],
    do_health: Callable[[Config], dict[str, Any]],
) -> dict[str, Any]:
    """Move to `new`; if it does not come up healthy, go back to `old`. The engine and
    the model files of `old` are still on the machine, so going back downloads nothing.
    """
    if old is None:
        raise RuntimeError("nothing is installed yet: run apply")
    try:
        applied = do_apply(new)
        checked = do_health(new)
        reason = checked.get("reason", "") if checked["result"] != "healthy" else ""
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        applied, reason = {}, str(exc) or type(exc).__name__
    if not reason:
        return {
            "result": "upgraded",
            "from": describe(old),
            "to": describe(new),
            "changed": applied.get("changed", []),
        }
    host.say(f"the new configuration is not healthy ({reason}); going back")
    do_apply(old)
    back = do_health(old)
    return {
        "result": "rolled_back",
        "reason": reason,
        "running": describe(old),
        "running_healthy": back["result"] == "healthy",
    }


def unused(config: Config, paths: Paths, kept: Iterable[str] = ()) -> list[Path]:
    """Engines and model files the configuration no longer names (nor `kept`, file names)."""
    keep = {paths.model_file(f.sha256).name for m in config.models for f in m.files()} | set(kept)
    found = [
        f
        for f in sorted(paths.models.glob("*.gguf*"))
        if f.name.removesuffix(".verified").removesuffix(".part") not in keep
    ]
    if not paths.container:
        current = host.engine_folder(config, paths)
        found += [e for e in sorted(paths.engines.glob("*")) if e.is_dir() and e != current]
    return found


def prune(config: Config, paths: Paths, kept: Iterable[str] = ()) -> list[str]:
    removed = []
    for found in unused(config, paths, kept):
        if found.is_dir():
            shutil.rmtree(found, ignore_errors=True)
        else:
            found.unlink(missing_ok=True)
        removed.append(found.name)
    return removed


def upgrade(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    """`apply` with a way back: to a newer pinned engine, to other models or options."""
    paths = _paths(args)
    result = switch(previous(paths), config, lambda c: apply(c, args), lambda c: health(c, args))
    if result["result"] == "upgraded" and args.prune:
        result["removed"] = prune(config, paths)
    return result


def status(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    active = host.run("systemctl", "is-active", "inference.service", check=False).stdout.strip()
    found: dict[str, Any] = {
        "result": "observed",
        "observed": True,
        "service_state": active or "unknown",
        "certificate": certs.describe(paths.tls),
        "malware_scan": malware.for_host().describe() if config.malware_scan else {"enabled": False},
    }
    if active == "active":
        api = _api(config, paths)
        found["models"] = [
            {"id": m["id"], "state": (m.get("status") or {}).get("value")} for m in api.models()
        ]
    return found


def health(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    """The API answers, the default model answers, and it calls a tool if it should."""
    paths = _paths(args)
    api = _api(config, paths)
    if not api.healthy():
        return {"result": "unhealthy", "reason": "the API does not answer"}
    default = next((m for m in config.models if m.default), config.models[0])
    quiet = {"temperature": 0, "chat_template_kwargs": {"enable_thinking": False}}
    try:
        said = api.chat(default.id, [{"role": "user", "content": "Say OK."}], max_tokens=4, **quiet)
        if not said.get("choices"):
            raise RuntimeError("no answer")
    except (OSError, RuntimeError, ValueError) as exc:
        return {"result": "unhealthy", "reason": f"{default.id} does not answer: {exc}"}
    if not default.tools:
        return {"result": "healthy", "model": default.id, "tools": "not expected"}
    checked = bench.tool_check(api, default.id, quiet)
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


def key(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    if args.add:
        value = keys.add(paths.keys, args.add)
        return {"result": "added", "client": args.add, "api_key": value, "server": _restart(config, args)}
    if args.revoke:
        if args.revoke == keys.OWN:
            raise ValueError("the service's own key stays")
        keys.revoke(paths.keys, args.revoke)
        return {"result": "revoked", "client": args.revoke, "server": _restart(config, args)}
    return {"result": "listed", "clients": sorted(keys.read(paths.keys))}


def connection(config: Config, paths: Paths, client: str | None, api_key: str | None) -> dict[str, Any]:
    """What a client needs. `ca_pem` is what it must trust; it stays the same when the
    server certificate is renewed. It is null when somebody else provides the certificate.
    """
    name = config.names[0]
    shown = f"[{name}]" if ":" in name else name
    given = getattr(paths, "given", None)
    provided = given is not None and given.cert.exists()
    trust = paths.tls.trust()
    return {
        "result": "connection",
        "api": "openai",
        "url": f"https://{shown}:{config.port}/v1",
        "ca_pem": None if provided or not trust.exists() else trust.read_text(),
        "client": client,
        "api_key": api_key,
        "models": [
            {"id": m.id, "context_tokens": context_of(config, m), "tools": m.tools, "default": m.default}
            for m in config.models
        ],
    }


def connect(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    known = keys.read(paths.keys)
    if args.client not in known:
        known[args.client] = keys.add(paths.keys, args.client)
        _restart(config, args)
    return connection(config, paths, args.client, known[args.client])


def certificate(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    """Show the certificate, or renew it: `--renew` now, `--renew-if-due` when it is
    close to its end (the timer's daily call), `--new-authority` to replace the authority.
    """
    paths = _paths(args)
    names = getattr(args, "names", None) or host.names(config)
    changed: list[str] = []
    if args.new_authority:
        changed = certs.new_authority(paths.tls, names)
    elif args.renew or args.renew_if_due:
        if not paths.cert.exists():
            raise RuntimeError("the service is not installed: run apply")
        changed = certs.ensure(paths.tls, names, renew=bool(args.renew))
    found: dict[str, Any] = {"result": "certificate", **certs.describe(paths.tls)}
    if changed:
        found.update(result="renewed", changed=changed, server=_restart(config, args))
        if "authority" in changed:
            found["note"] = "a new certificate authority: give clients the ca_pem that connect shows"
    return found


def backup(_config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    if not args.to:
        raise ValueError("backup needs --to FILE (or - for standard output)")
    if args.to == "-":
        held = archive.save(paths.etc, sys.stdout.buffer)
        sys.stdout.buffer.flush()
    else:
        held = archive.save_to(paths.etc, Path(args.to))
    return {"result": "saved", "to": args.to, "files": held, "note": "holds the keys: keep it private"}


def restore(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    if not args.source:
        raise ValueError("restore needs --from FILE (or - for standard input)")
    if args.source == "-":
        held = archive.restore(sys.stdin.buffer, paths.etc)
    else:
        with Path(args.source).open("rb") as source:
            held = archive.restore(source, paths.etc)
    return {"result": "restored", "files": held, "server": _restart(config, args)}


def destroy(_config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths = _paths(args)
    for name in ("inference-renew.timer", "inference.service", "inference-fence.service"):
        host.systemctl("disable", "--now", "-q", name, check=False)
    for file in (paths.unit, paths.fence_unit, paths.renew_unit, paths.renew_timer):
        file.unlink(missing_ok=True)
    host.systemctl("daemon-reload", check=False)
    paths.current.unlink(missing_ok=True)
    shutil.rmtree(paths.engines, ignore_errors=True)
    shutil.rmtree(paths.tool, ignore_errors=True)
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
    "upgrade": upgrade,
    "status": status,
    "health": health,
    "bench": measure,
    "models": models,
    "key": key,
    "connect": connect,
    "certificate": certificate,
    "backup": backup,
    "restore": restore,
    "destroy": destroy,
}
QUIET_JSON = ("measured", "connection", "listed", "certificate", "observed")


def show(result: dict[str, Any]) -> None:
    """For people. Keys appear only when somebody asked for one (key --add, connect)."""
    if result["result"] in QUIET_JSON:
        print(json.dumps(result, indent=2))
        return
    line = f"{result['operation']}: {result['result']}"
    if "error" in result or "reason" in result:
        line += f" ({result.get('error') or result.get('reason')})"
    print(line)
    for step in result.get("steps", []) + result.get("changed", []) + result.get("removed", []):
        print(f"  {step}")
    for model in result.get("models", []):
        print(f"  {model}")
    if "note" in result:
        print(f"  {result['note']}")
    if "api_key" in result:
        print(f"  key for {result['client']}: {result['api_key']}")
