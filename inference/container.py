"""The service in a container: no systemd, no apt, no nftables. The engine is part of
the image; models, keys and certificates live in the data volume; this program is
process 1, prepares everything and keeps llama-server running under the same fixed
arguments as on a host.

What the nftables fence does on a host is the container runtime's job here: this
program can only keep llama-server from being told to use a proxy and pass llama.cpp's
own offline switch.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import dataclasses
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from inference import (artifacts, certs, control, discovery, files, keys, malware, manage, memory, profiles, render, screen,
                       table, templates)
from inference.api import Api
from inference.config import ARCHES, BACKENDS, KV_TYPES, LAZY_MODES, LOAD_MODES, SHA256, Config, Engine, Invalid, parse
from inference.render import ContainerPaths

PORT = 9444
CLIENT = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")
HOSTNAME = re.compile(r"[A-Za-z0-9.:-]{1,253}")
PINS = Path(__file__).resolve().parents[1] / "container" / "engine.json"
SCANNER_PINS = Path(__file__).resolve().parents[1] / "container" / "clamav.json"
APT_CACHE = Path("/var/cache/apt/archives")
RENEW_CHECK_SECONDS = 12 * 3600
STOP_SECONDS = 30


def paths_from(env: dict[str, str]) -> ContainerPaths:
    return ContainerPaths(
        data=Path(env.get("INFERENCE_DATA", "/data")),
        engine=Path(env.get("INFERENCE_ENGINE", "/opt/inference")),
        run=Path(env.get("INFERENCE_RUN", "/tmp/inference")),  # noqa: S108 - a tmpfs of the container
    )


@dataclass(frozen=True)
class Settings:
    """Everything the environment says, checked before anything happens."""

    config_file: Path | None
    models: list[str]
    context: int | None
    names: list[str]
    host: str
    port: int
    models_max: int
    threads: int | None
    vulkan_devices: str
    client: str
    api_key: str | None
    tls_cert: str | None
    tls_key: str | None
    prune: bool
    go_back: bool
    start_seconds: int
    control_port: int | None = None  # the control API (inference/control.py); off unless set
    control_clients: bool = False  # clients' keys may use the control API too
    malware_scan: bool | None = None  # INFERENCE_MALWARE_SCAN; None: as a mounted configuration says
    hub_catalog: tuple[discovery.Source, ...] = ()
    hub_ruleset: Path | None = None
    parallel: int | None = None
    cache_type: str | None = None
    embedding_placement: str | None = None
    embedding_lazy: str | None = None
    embedding_load_mode: str | None = None
    memory_budget_mib: int | None = None
    unified_memory: bool = False
    table: Path = table.TABLE  # the model table; another one for tests or an own list
    trial: bool = False  # INFERENCE_TRIAL: a copy that checks itself and loads, downloads and changes nothing


def _number(env: dict[str, str], name: str, default: int | None, low: int, high: int) -> int | None:
    given = env.get(name, "")
    if given == "":
        return default
    if not given.isdigit() or not low <= int(given) <= high:
        raise Invalid(f"{name} must be a number from {low} to {high}")
    return int(given)


def _choice(env: dict[str, str], name: str, values: tuple[str, ...]) -> str | None:
    given = env.get(name)
    if given and given not in values:
        raise Invalid(f"{name} must be one of {', '.join(values)}")
    return given or None


def _secret(env: dict[str, str], name: str) -> str | None:
    """A value given directly or as a mounted file (`NAME_FILE`)."""
    if env.get(name):
        return env[name]
    if env.get(name + "_FILE"):
        try:
            return Path(env[name + "_FILE"]).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise Invalid(f"{name}_FILE cannot be read: {exc.strerror}") from exc
    return None


def _list(env: dict[str, str], name: str) -> list[str]:
    return [part.strip() for part in env.get(name, "").split(",") if part.strip()]


def settings(env: dict[str, str]) -> Settings:
    given = env.get("INFERENCE_CONFIG", "")
    config_file = Path(given) if given else None
    if config_file is None and Path("/config/inference.json").is_file():
        config_file = Path("/config/inference.json")
    names = _list(env, "INFERENCE_NAMES")
    if not all(HOSTNAME.fullmatch(n) for n in names):
        raise Invalid("INFERENCE_NAMES: names and addresses clients use, separated by commas")
    client = env.get("INFERENCE_CLIENT", "client")
    if not CLIENT.fullmatch(client) or client == keys.OWN:
        raise Invalid("INFERENCE_CLIENT: a client name has small letters, digits, '.', '_' or '-'")
    api_key = _secret(env, "INFERENCE_API_KEY")
    if api_key is not None and not keys.GIVEN.fullmatch(api_key):
        raise Invalid("INFERENCE_API_KEY: 32 to 256 letters, digits or . _ ~ + / = -")
    cert, key = _secret(env, "INFERENCE_TLS_CERT"), _secret(env, "INFERENCE_TLS_KEY")
    if (cert is None) != (key is None):
        raise Invalid("INFERENCE_TLS_CERT and INFERENCE_TLS_KEY come together")
    if cert is not None and "BEGIN CERTIFICATE" not in cert:
        raise Invalid("INFERENCE_TLS_CERT must be a PEM certificate")
    devices = env.get("INFERENCE_VULKAN_DEVICES", "")
    if devices and not re.fullmatch(r"[0-9](,[0-9])*", devices):
        raise Invalid("INFERENCE_VULKAN_DEVICES: device numbers separated by commas, e.g. 0")
    for switch in ("INFERENCE_PRUNE", "INFERENCE_GO_BACK", "INFERENCE_CONTROL_CLIENTS", "INFERENCE_TRIAL"):
        if env.get(switch, "0") not in ("0", "1"):
            raise Invalid(f"{switch} is 0 or 1")
    port = _number(env, "INFERENCE_PORT", PORT, 1024, 65535)
    start = _number(env, "INFERENCE_START_SECONDS", 1800, 30, 86400)
    models_max = _number(env, "INFERENCE_MODELS_MAX", 1, 1, 16)
    control_port = _number(env, "INFERENCE_CONTROL_PORT", None, 1024, 65535)
    if control_port is not None and (control_port == port or api_key is None):
        raise Invalid("INFERENCE_CONTROL_PORT needs INFERENCE_API_KEY and a port of its own")
    scan = env.get("INFERENCE_MALWARE_SCAN", "")
    if scan not in ("", "off", "on"):
        raise Invalid("INFERENCE_MALWARE_SCAN is off or on: whether ClamAV scans model files")
    assert port is not None and start is not None and models_max is not None  # noqa: S101 - defaults given
    return Settings(
        config_file=config_file,
        models=_list(env, "INFERENCE_MODELS"),
        context=_number(env, "INFERENCE_CONTEXT", None, 1024, 4_194_304),
        names=names,
        host=env.get("INFERENCE_HOST", "0.0.0.0"),  # noqa: S104 - inside a container's own network
        port=port,
        models_max=models_max,
        threads=_number(env, "INFERENCE_THREADS", None, 1, 1024),
        vulkan_devices=devices,
        client=client,
        api_key=api_key,
        tls_cert=cert,
        tls_key=key,
        prune=env.get("INFERENCE_PRUNE", "0") == "1",
        go_back=env.get("INFERENCE_GO_BACK", "1") == "1",
        trial=env.get("INFERENCE_TRIAL", "0") == "1",
        start_seconds=start,
        control_port=control_port,
        control_clients=env.get("INFERENCE_CONTROL_CLIENTS", "0") == "1",
        malware_scan=None if scan == "" else scan == "on",
        hub_catalog=discovery.sources(_list(env, "INFERENCE_HUB_CATALOG")),
        hub_ruleset=Path(ruleset) if (ruleset := env.get("INFERENCE_HUB_RULESET")) else None,
        parallel=_number(env, "INFERENCE_PARALLEL", None, 1, 512),
        cache_type=_choice(env, "INFERENCE_CACHE_TYPE", KV_TYPES),
        embedding_placement=_choice(env, "INFERENCE_EMBEDDING_PLACEMENT", ("auto", "cpu")),
        embedding_lazy=_choice(env, "INFERENCE_EMBEDDING_LAZY", LAZY_MODES),
        embedding_load_mode=_choice(env, "INFERENCE_EMBEDDING_LOAD_MODE", LOAD_MODES),
        memory_budget_mib=_number(env, "INFERENCE_MEMORY_BUDGET_MIB", None, 1, 2**30),
        unified_memory=_choice(env, "INFERENCE_UNIFIED_MEMORY", ("0", "1")) == "1",
        table=Path(env.get("INFERENCE_TABLE") or table.TABLE),
    )


def engine_of(paths: ContainerPaths) -> dict[str, str]:
    """Which engine this image carries; written when the image was built."""
    try:
        found = json.loads(paths.engine_info.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"this image has no engine: {paths.engine_info}") from exc
    return {k: str(found[k]) for k in ("name", "build", "backend", "arch", "sha256")}


def selected_model(given: Settings, entry: dict[str, Any], default: bool = False,
                   profile: str | None = None) -> dict[str, Any]:  # fmt: skip
    """A model of the table with the environment's settings; a profile decides the context
    and the draft head (INFERENCE_CONTEXT then does not apply).
    """
    model = table.model(entry, default, None if profile else given.context)
    if given.parallel is not None:
        model["options"]["parallel"] = given.parallel
    if given.cache_type is not None:
        model["options"].update({"cache-type-k": given.cache_type, "cache-type-v": given.cache_type})
    if "embedding_table" in model or any(a["type"] == "ple" for a in model.get("artifacts", [])):
        embedding = dict(model.get("embedding_table", {}))
        for name, value in (("placement", given.embedding_placement), ("lazy_mode", given.embedding_lazy),
                            ("load_mode", given.embedding_load_mode)):
            if value is not None:
                embedding[name] = value
        model["embedding_table"] = embedding
    return profiles.apply(model, entry, profile) if profile else model


def raw_config(given: Settings, engine: dict[str, str], models: dict[str, dict[str, Any]],
               added: list[str] | None = None, active: dict[str, str] | None = None) -> dict[str, Any]:  # fmt: skip
    """The configuration, in the same form as on a host. From the mounted file if there
    is one, otherwise from the model table and the environment. The engine is always
    the image's, and `listen.allow_from` is not enforced here (the runtime decides who
    can reach the container).
    """
    names = given.names or ["localhost"]
    if given.config_file is not None:
        raw = json.loads(given.config_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise Invalid("the configuration must be an object")
        raw = dict(raw)
        listen = dict(raw.get("listen") or {}) if isinstance(raw.get("listen", {}), dict) else raw["listen"]
        if isinstance(listen, dict):
            listen.setdefault("host", given.host)
            listen.setdefault("port", given.port)
            listen.setdefault("names", names)
            listen.setdefault("allow_from", ["0.0.0.0/0", "::/0"])
            if given.names:
                listen["names"] = given.names
        raw["listen"] = listen
        raw.setdefault("environment", "container")
        raw["engine"] = engine
        if given.malware_scan is not None:
            raw.pop("malware_scan", None)
            if given.malware_scan:
                raw["malware_scan"] = "on"
        return raw
    if active is not None and active["id"] in models:
        # Chosen through the control API: INFERENCE_MODELS was only the first choice.
        first = [active["id"]]
    else:
        active = None
        if not given.models:
            raise Invalid("name the models: INFERENCE_MODELS (ids of the model table) or a configuration file")
        unknown = [m for m in given.models if m not in models]
        if unknown:
            raise Invalid(f"{unknown[0]!r} is not in the model table; it has: {', '.join(sorted(models))}")
        if len(set(given.models)) != len(given.models):
            raise Invalid("INFERENCE_MODELS names a model twice")
        first = given.models
    wanted = [*first, *(m for m in added or [] if m in models and m not in first)]
    # Only when on: a configuration without it is the same as before the option existed.
    scan = {"malware_scan": "on"} if given.malware_scan else {}
    return {
        **scan,
        **({"memory_budget_mib": given.memory_budget_mib} if given.memory_budget_mib is not None else {}),
        **({"unified_memory": True} if given.unified_memory else {}),
        "service": "inference",
        "environment": "container",
        "engine": engine,
        "listen": {
            "host": given.host,
            "port": given.port,
            "names": names,
            "allow_from": ["0.0.0.0/0", "::/0"],
        },
        "models_max": given.models_max,
        "defaults": {} if given.threads is None else {"threads": given.threads},
        "models": [
            selected_model(given, models[name], default=(i == 0), profile=active["profile"] if active and i == 0 else None)
            for i, name in enumerate(wanted)
        ],
    }


def load(env: dict[str, str], paths: ContainerPaths) -> tuple[Settings, Config]:
    given = settings(env)
    try:
        added = json.loads((paths.etc / "added.json").read_text())
    except (OSError, ValueError):
        added = []
    added = [m for m in added if isinstance(m, str)] if isinstance(added, list) else []
    models = {**table.load(given.table), **control.custom(paths)}  # with those added from Hugging Face
    if given.trial:
        # The configuration and the table are checked as for a start, then nothing is loaded.
        checked = parse(raw_config(given, engine_of(paths), models))
        return given, dataclasses.replace(checked, models=[])
    active = control.read_active(paths)
    if active is not None and active["id"] not in models and given.config_file is None:
        files.say(f"the active model {active['id']} is not known here; starting with INFERENCE_MODELS")
    return given, parse(raw_config(given, engine_of(paths), models, added, active))


def kept_files(given: Settings, paths: ContainerPaths) -> set[str]:
    """Names of every file of the active model, of the models added here and of the held
    ones (state/held.json): a prune keeps them. Every file of an entry, whatever its
    profile uses: the long profile leaves the draft head out, fast needs it again.
    """
    models = {**table.load(given.table), **control.custom(paths)}
    active = control.read_active(paths)
    ids = {*control.read_held(paths), *control.read_added(paths), *([active["id"]] if active else [])}
    return {paths.model_file(f.sha256).name for mid in ids if mid in models
            for f in control.entry_files(models[mid])}  # fmt: skip


def running_digests(given: Settings, paths: ContainerPaths, config: Config) -> dict[str, str]:
    """The digest of the entry each model of `config` starts with (`active.entry_sha256`)."""
    models = {**table.load(given.table), **control.custom(paths)}
    return {m.id: control.entry_digest(models[m.id]) for m in config.models if m.id in models}


def names_of(config: Config) -> list[str]:
    own = [] if config.host in ("0.0.0.0", "::") else [config.host]  # noqa: S104
    return [*config.names, *own, socket.gethostname(), "localhost", "127.0.0.1"]


def scanner_of(config: Config, paths: ContainerPaths) -> malware.Scanner | None:
    """ClamAV, if the configuration turns it on; its signatures live in the state volume."""
    return malware.for_container(paths.etc) if config.malware_scan else None


def update_signatures(scanner: malware.Scanner, paths: ContainerPaths, env: dict[str, str]) -> dict[str, Any]:
    """freshclam, into the state volume, through the environment's proxy."""
    files.say("ClamAV: updating its signatures (freshclam)")
    result = scanner.update(env, paths.run)
    if result["result"] == "updated":
        files.say(f"ClamAV: signatures {result['signatures']}")
    else:
        why = scanner.problem()
        after = f"; until there are, model files ClamAV would scan are refused ({why})" if why else ""
        files.say(f"ClamAV: the signatures could not be updated: {result['reason']}{after}")
    return result


def gpu_visible(dev: Path = Path("/dev/dri")) -> bool:
    return any(dev.glob("renderD*"))


def server_env(paths: ContainerPaths, given: Settings) -> dict[str, str]:
    """What llama-server sees of the environment: nothing it was not meant to see.
    llama.cpp reads options from `LLAMA_ARG_*` variables and proxies from the usual
    ones; neither reaches it. Downloads are this program's job, not the server's.
    """
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(paths.run),
        "LD_LIBRARY_PATH": str(paths.current),
        "XDG_CACHE_HOME": str(paths.cache),
        "LLAMA_CACHE": str(paths.run / "llama-cache"),
    }
    if given.vulkan_devices:
        env["GGML_VK_VISIBLE_DEVICES"] = given.vulkan_devices
    return env


def _content(config: Config) -> str:
    """The configuration without the engine: the engine belongs to the image."""
    return json.dumps({k: v for k, v in config.source.items() if k != "engine"}, sort_keys=True)


class Unhealthy(RuntimeError):
    pass


class Supervisor:
    def __init__(self, env: dict[str, str]) -> None:
        self.env = env
        self.paths = paths_from(env)
        self.child: subprocess.Popen[bytes] | None = None
        self.wanted: str | None = None  # a signal asked for "stop" or "reload"
        self.reloads = 0
        self.serving = False
        self.signed = -60.0  # when it was last looked whether freshclam is due (monotonic)
        self.signing: threading.Thread | None = None
        self.estimates: dict[str, dict[str, Any]] = {}
        self.loaded_keys = b""  # the keys llama-server was started with
        self.trial = env.get("INFERENCE_TRIAL", "0") == "1"  # no signature downloads in a trial
        self.stage = ""  # how far a start got: files, start, answer
        # A switch asked for by the control API: (id, profile, done, answer), run by process 1.
        self.pending: tuple[str, str, threading.Event, list[tuple[int, dict[str, Any]]]] | None = None
        self.pending_lock = threading.Lock()

    # -- preparing ---------------------------------------------------------------

    def prepare(self, given: Settings, config: Config) -> None:
        """Downloads, keys, certificate and presets for `config`."""
        paths = self.paths
        for folder in (paths.models, paths.etc, paths.run, paths.cache, paths.run / "llama-cache"):
            folder.mkdir(parents=True, exist_ok=True)
        paths.etc.chmod(0o700)
        checks = screen.Screen(paths.models, scanner_of(config, paths))
        _, estimates = artifacts.prepare(config, paths, checks)
        self.estimates = estimates
        templates.install({m.template for m in config.models}, paths.etc / "templates")
        if keys.OWN not in keys.read(paths.keys):
            keys.add(paths.keys, keys.OWN)
        if given.api_key is not None and keys.put(paths.keys, given.client, given.api_key):
            files.say(f"the key of client {given.client} was set from the environment")
        if given.tls_cert is not None and given.tls_key is not None:
            paths.given.folder.mkdir(parents=True, exist_ok=True)
            files.write(paths.given.cert, given.tls_cert.strip() + "\n", 0o644)
            files.write(paths.given.key, given.tls_key.strip() + "\n", 0o600)
            left = certs.days_left(paths.given.cert)
            files.say(f"using the certificate that was provided ({left} days left)")
        else:
            if given.trial:
                self.scratch_tls()
            changed = certs.ensure(paths.tls, names_of(config))
            if changed:
                files.say(f"new {' and '.join(changed)} for {certs.san(names_of(config))}")
        files.write(paths.presets, render.presets(config, paths))

    def scratch_tls(self) -> None:
        """A trial keeps its server certificate in memory: the copy's host name differs, and
        the state volume stays as it was. Signed by the same authority when there is one.
        """
        scratch = certs.Store(self.paths.run / "trial-tls")
        if self.paths.tls.folder == scratch.folder:
            return
        scratch.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for source, target in ((self.paths.tls.ca, scratch.ca), (self.paths.tls.ca_key, scratch.ca_key),
                               (self.paths.tls.cert, scratch.cert), (self.paths.tls.key, scratch.key),
                               (self.paths.tls.names, scratch.names)):  # fmt: skip
            if source.exists():
                files.write(target, source.read_text(), 0o600)
        self.paths.tls, self.paths.cert, self.paths.key = scratch, scratch.cert, scratch.key

    def tls(self) -> certs.Store:
        return self.paths.given if self.paths.given.cert.exists() else self.paths.tls

    def api(self, config: Config) -> Api:
        return manage._api(config, self.paths)

    # -- the server --------------------------------------------------------------

    def start(self, given: Settings, config: Config) -> None:
        store = self.tls()
        self.loaded_keys = self.keys_now()
        # In the state volume: a command in another container waits for it.
        files.write(taken(self.paths), hashlib.sha256(self.loaded_keys).hexdigest(), 0o600)
        argv = [
            str(self.paths.current / "llama-server"),
            *render.server_args(
                config, self.paths.presets, str(store.cert), str(store.key), str(keys.plain(self.paths.keys))
            ),
        ]
        # Its own process group, so that the model processes it starts end with it.
        self.child = subprocess.Popen(  # noqa: S603
            argv, env=server_env(self.paths, given), cwd=str(self.paths.run), start_new_session=True
        )

    def keys_now(self) -> bytes:
        try:
            return keys.plain(self.paths.keys).read_bytes()
        except OSError:
            return b""

    def stop(self) -> None:
        child, self.child = self.child, None
        if child is None:
            return
        for number in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(child.pid, number)
            except ProcessLookupError:
                break
            try:
                child.wait(STOP_SECONDS)
            except subprocess.TimeoutExpired:
                continue
            time.sleep(0.2)  # the model processes follow the router
        child.wait()
        try:  # this is process 1: collect what the router left behind
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass

    def verify(self, given: Settings, config: Config) -> None:
        """The API answers and the default model answers; raises `Unhealthy` otherwise."""
        api = self.api(config)
        end = time.monotonic() + given.start_seconds
        self.stage = "start"
        while not api.healthy():
            if self.child is None or self.child.poll() is not None:
                raise Unhealthy("llama-server stopped while starting")
            if time.monotonic() > end:
                raise Unhealthy("the API did not answer in time")
            time.sleep(1)
        if given.trial:
            try:
                listed = api.request("/v1/models", None, timeout=30)
            except (OSError, RuntimeError, ValueError) as exc:
                raise Unhealthy(f"the model list does not answer: {exc}") from exc
            if not isinstance(listed.get("data"), list):
                raise Unhealthy("the model list does not answer")
            return
        default = next((m for m in config.models if m.default), config.models[0])
        self.stage = "answer"
        try:
            said = api.request(
                "/v1/chat/completions",
                {"model": default.id, "messages": [{"role": "user", "content": "Say OK."}], "max_tokens": 4},
                timeout=max(30.0, end - time.monotonic()),
            )
            if not said.get("choices"):
                raise Unhealthy(f"{default.id} gave no answer")
        except (OSError, RuntimeError, ValueError) as exc:
            if isinstance(exc, Unhealthy):
                raise
            raise Unhealthy(f"{default.id} does not answer: {exc}") from exc

    def note(self, **state: Any) -> None:
        files.write(self.paths.status, json.dumps({"at": int(time.time()), **state}, sort_keys=True) + "\n", 0o644)

    def bring_up(self, given: Settings, config: Config) -> Config:
        """Start with `config`. If it does not come up healthy and another configuration
        last ran healthy on this data, go back to that one. Returns what runs.
        """
        wanted = manage.describe(config)
        last = manage.previous(self.paths)
        self.note(result="starting", **wanted)
        try:
            self.prepare(given, config)
            self.start(given, config)
            self.verify(given, config)
        except (RuntimeError, ValueError, OSError) as exc:
            self.stop()
            reason = str(exc) or type(exc).__name__
            same = last is not None and _content(last) == _content(config)
            if last is None or same or not given.go_back:
                self.note(result="failed", reason=reason, **wanted)
                hint = ""
                if same and last is not None and last.engine.build != config.engine.build:
                    hint = f" (it ran with engine {last.engine.build}: start the previous image again)"
                raise Unhealthy(reason + hint) from exc
            files.say(f"not healthy with the new configuration ({reason}); going back to the last one that was")
            old = parse({**last.source, "engine": config.source["engine"]})
            try:
                self.prepare(given, old)
                self.start(given, old)
                self.verify(given, old)
            except (RuntimeError, ValueError, OSError) as again:
                self.stop()
                self.note(result="failed", reason=f"{reason}; the previous configuration: {again}", **wanted)
                raise
            control.write_running(self.paths, {})  # the last good configuration: not from the stored entries
            self.note(result="rolled_back", reason=reason, wanted=wanted["models"], estimated_memory=self.estimates, **manage.describe(old))
            return old
        control.write_running(self.paths, running_digests(given, self.paths, config))
        if given.trial:  # not the last good configuration, and nothing is deleted
            self.note(result="trial", **wanted)
            return config
        files.write(self.paths.applied, config.canonical(), 0o644)
        removed = manage.prune(config, self.paths, kept_files(given, self.paths)) if given.prune else []
        self.note(result="running", removed=removed, estimated_memory=self.estimates, **wanted)
        return config

    def request_switch(self, mid: str, profile: str) -> tuple[int, dict[str, Any]]:
        """From the control API's thread: hand the switch to process 1 and wait for it."""
        done: threading.Event = threading.Event()
        answer: list[tuple[int, dict[str, Any]]] = []
        with self.pending_lock:
            if self.pending is not None:
                return 409, {"error": "a switch is running"}
            self.pending = (mid, profile, done, answer)
        if not done.wait(STOP_SECONDS * 4 + 2 * int(self.env.get("INFERENCE_START_SECONDS", "1800"))):
            return 504, {"error": "the switch takes longer than the start time allows", "stage": "start"}
        return answer[0]

    def switch(self, given: Settings, running: Config, mid: str, profile: str) -> tuple[Settings, Config, int, dict[str, Any]]:
        """llama-server again with only `mid` in `profile`: the old model is unloaded first
        (the whole process group ends) and comes back if the new one fails.
        """
        before = control.read_active(self.paths)
        control.write_active(self.paths, {"id": mid, "profile": profile})
        try:
            new_given, wanted = load(self.env, self.paths)
        except (Invalid, json.JSONDecodeError, UnicodeError, OSError) as exc:
            control.write_active(self.paths, before)
            return given, running, 400, {"error": f"not a valid configuration: {exc}", "stage": "configuration"}
        digests = running_digests(new_given, self.paths, wanted)  # the entry as loaded, not as it may change meanwhile
        began = time.monotonic()
        files.say(f"switching to {mid} ({profile}): unloading {', '.join(m.id for m in running.models)} first")
        self.stop()
        self.serving = False
        self.stage = "files"
        self.note(result="switching", wanted=[mid], profile=profile, **manage.describe(running))
        try:
            self.prepare(new_given, wanted)
            self.start(new_given, wanted)
            self.verify(new_given, wanted)
        except (RuntimeError, ValueError, OSError) as exc:
            stage, reason = self.stage, str(exc) or type(exc).__name__
            self.stop()
            control.write_active(self.paths, before)
            files.say(f"{mid} failed at {stage} ({reason}); loading {', '.join(m.id for m in running.models)} again")
            restored = True
            try:
                self.prepare(given, running)
                self.start(given, running)
                self.verify(given, running)
            except (RuntimeError, ValueError, OSError) as again:
                self.stop()
                restored = False
                reason += f"; the previous model did not come back: {again}"
            self.serving = restored
            self.note(result="running" if restored else "failed", reason=reason, wanted=[mid],
                      estimated_memory=self.estimates, **manage.describe(running))  # fmt: skip
            return given, running, 502, {"error": reason, "stage": stage, "restored": restored}
        files.write(self.paths.applied, wanted.canonical(), 0o644)
        control.write_running(self.paths, digests)
        previous = [m.id for m in running.models if m.id != mid]
        control.write_held(self.paths, [*(i for i in control.read_held(self.paths) if i != mid), *previous])
        self.serving = True
        removed = manage.prune(wanted, self.paths, kept_files(new_given, self.paths)) if new_given.prune else []
        self.note(result="running", removed=removed, estimated_memory=self.estimates, profile=profile,
                  **manage.describe(wanted))  # fmt: skip
        loaded = round(time.monotonic() - began, 1)
        files.say(f"serving {mid} ({profile}) after {loaded} s")
        return new_given, wanted, 200, {"id": mid, "profile": profile, "loaded_s": loaded}

    def control(self, given: Settings, config: Config) -> control.ControlServer | None:
        """The control API for the gateway, if a port is set (inference/control.py)."""
        if given.control_port is None or given.api_key is None:
            return None

        def changed() -> None:
            self.wanted = "reconfigure"

        gpu = config.engine.backend == "vulkan" and gpu_visible()
        own = control.Control(self.paths, table.load(given.table), given.models, gpu, given.config_file is not None,
                              changed, scanner_of(config, self.paths), given.hub_catalog, given.hub_ruleset,
                              backend=config.engine.backend,
                              configuration=lambda entry: selected_model(given, entry), budget=config.memory_budget_mib,
                              unified=config.unified_memory,
                              profiled=lambda entry, name: selected_model(given, entry, profile=name),
                              switch=self.request_switch, trial=given.trial)  # fmt: skip
        store = self.tls()
        def clients() -> list[str]:
            return [v for name, v in keys.read(self.paths.keys).items() if name != keys.OWN]

        server = control.ControlServer((given.host, given.control_port), own, given.api_key, store.cert, store.key,
                                       clients if given.control_clients else list, store.ca)
        control.start(server)
        return server

    def signatures(self, config: Config, wait: bool = False) -> None:
        """ClamAV's signatures: at start (before any download) and then daily, beside
        the running server.
        """
        scanner = None if self.trial else scanner_of(config, self.paths)
        busy = self.signing is not None and self.signing.is_alive()
        if scanner is None or busy or time.monotonic() - self.signed < 60:
            return
        starting = self.signed < 0
        self.signed = time.monotonic()  # looked at once a minute; the record says when it is due
        if not scanner.due(starting=starting):
            return
        if wait:
            update_signatures(scanner, self.paths, self.env)
            return
        self.signing = threading.Thread(target=update_signatures, args=(scanner, self.paths, self.env), daemon=True,
                                        name="freshclam")  # fmt: skip
        self.signing.start()

    # -- process 1 ---------------------------------------------------------------

    def _signal(self, number: int, _frame: Any) -> None:
        self.wanted = "reload" if number == signal.SIGHUP else "stop"
        if self.wanted == "stop" and not self.serving:
            raise KeyboardInterrupt  # out of a download or a wait, at once

    def run(self) -> int:
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, self._signal)
        try:
            given, config = load(self.env, self.paths)
        except (Invalid, json.JSONDecodeError, UnicodeError, OSError) as exc:
            files.say(f"invalid configuration: {exc}")
            return 2
        self.paths.run.mkdir(parents=True, exist_ok=True)
        files.write(self.paths.pid, str(os.getpid()), 0o644)
        try:
            self.signatures(config, wait=True)
            running = self.bring_up(given, config)
        except KeyboardInterrupt:
            self.stop()
            return 0
        except (Unhealthy, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            files.say(f"failed: {exc}")
            return 1
        self.serving = True
        files.say(f"serving {', '.join(m.id for m in running.models)} on port {running.port}")
        controls = self.control(given, running)
        checked = time.monotonic()
        while True:
            if self.wanted == "stop":
                self.stop()
                return 0
            if self.child is None or self.child.poll() is not None:
                code = self.child.returncode if self.child else 1
                files.say(f"llama-server stopped with {code}")
                return code or 1
            if self.wanted == "reconfigure":
                self.wanted = None
                try:
                    given, wanted = load(self.env, self.paths)
                except (Invalid, json.JSONDecodeError, UnicodeError, OSError) as exc:
                    files.say(f"the new list of models is not valid, keeping the old one: {exc}")
                else:
                    self.stop()
                    self.serving = False
                    try:
                        running = self.bring_up(given, wanted)
                    except KeyboardInterrupt:
                        self.stop()
                        return 0
                    except (Unhealthy, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                        files.say(f"failed: {exc}")
                        return 1
                    self.serving = True
                    files.say(f"serving {', '.join(m.id for m in running.models)} on port {running.port}")
            with self.pending_lock:
                asked, self.pending = self.pending, None
            if asked is not None:
                mid, profile, done, answer = asked
                try:
                    given, running, code, body = self.switch(given, running, mid, profile)
                except KeyboardInterrupt:
                    answer.append((503, {"error": "the engine stops", "stage": "start", "restored": False}))
                    done.set()
                    self.stop()
                    return 0
                answer.append((code, body))
                done.set()
                if code != 200 and not body.get("restored", True):
                    files.say("no model answers after the failed switch")
                    return 1
            if controls is not None:
                controls.control.remove_unused(running)
            self.signatures(running)
            # A command in another container (it cannot signal this process) added or
            # revoked a key: llama-server reads them at its start only.
            if self.wanted is None and self.keys_now() != self.loaded_keys:
                self.wanted = "reload"
            due = time.monotonic() - checked > RENEW_CHECK_SECONDS
            if self.wanted == "reload" or due:
                reload, self.wanted, checked = self.wanted == "reload", None, time.monotonic()
                renewed = [] if self.paths.given.cert.exists() else certs.ensure(self.paths.tls, names_of(running))
                if renewed and controls is not None:
                    controls.renew(self.tls().cert, self.tls().key)
                if reload or renewed:
                    files.say("restarting llama-server: " + (", ".join(renewed) or "keys or certificate changed"))
                    self.stop()
                    self.start(given, running)
                if reload:  # tell the command that asked
                    self.reloads += 1
                    files.write(self.paths.reloads, str(self.reloads), 0o644)
            time.sleep(1)


# -- operations beside the running server --------------------------------------------


def build_engine(args: argparse.Namespace, paths: ContainerPaths) -> dict[str, Any]:
    """While the image is built: fetch the pinned engine, check it, unpack it."""
    pins = json.loads(PINS.read_text(encoding="utf-8"))
    arch = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(args.arch, args.arch)
    if args.backend not in BACKENDS or arch not in ARCHES:
        raise Invalid(f"backend is one of {BACKENDS}, arch one of {ARCHES}")
    checksum = pins["archives"].get(f"{args.backend}-{arch}", "")
    if not SHA256.fullmatch(checksum):
        raise Invalid(f"no pinned engine for {args.backend} on {arch}")
    engine = Engine(pins["build"], args.backend, arch, checksum)
    folder = files.install_engine(engine.url, checksum, paths.engines / f"{engine.build}-{engine.backend}-{arch}")
    files.link(folder, paths.current)
    info = {"name": "llama.cpp", "build": engine.build, "backend": engine.backend, "arch": arch, "sha256": checksum}
    files.write(paths.engine_info, json.dumps(info, sort_keys=True) + "\n")
    return {"result": "built", **info}


def build_scanner(args: argparse.Namespace, cache: Path = APT_CACHE) -> dict[str, Any]:
    """While the image is built (as root): ClamAV from Debian, the pinned version, kept
    only if its packages have their pinned SHA-256. It is in every image and runs only
    with INFERENCE_MALWARE_SCAN=on.
    """
    pins = json.loads(SCANNER_PINS.read_text(encoding="utf-8"))
    arch = {"x64": "amd64", "x86_64": "amd64", "aarch64": "arm64"}.get(args.arch, args.arch)
    wanted: dict[str, str] = pins["packages"].get(arch, {})
    if not wanted:
        raise Invalid(f"no pinned ClamAV packages for {arch}")
    version = pins["debian"]
    # clamav-base needs a sysusers tool: the small one, not all of systemd.
    names = [f"{name}={version}" for name in sorted(wanted)] + ["systemd-standalone-sysusers"]
    apt = ["apt-get", "install", "-y", "-q", "--no-install-recommends"]
    files.run(*apt, "--download-only", *names)
    for name, checksum in wanted.items():
        kind = "all" if name == "clamav-base" else arch
        deb = cache / f"{name}_{version.replace(':', '%3a')}_{kind}.deb"
        if not deb.is_file() or files.sha256(deb) != checksum:
            raise RuntimeError(f"{deb.name} is missing or not the pinned file")
    policy = Path("/usr/sbin/policy-rc.d")  # no service starts while an image is built
    ours = not policy.exists()
    if ours:
        files.write(policy, "#!/bin/sh\nexit 101\n", 0o755)
    try:
        files.run(*apt, *names)
    finally:
        if ours:
            policy.unlink(missing_ok=True)
    found = files.run("clamscan", "--version").stdout.strip()
    if not found.startswith(f"ClamAV {pins['upstream']}"):
        raise RuntimeError(f"clamscan says {found!r}, pinned is {pins['upstream']}")
    return {"result": "built", "clamav": found, "debian": version, "arch": arch}


def status(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths: ContainerPaths = args.paths
    try:
        last = json.loads(paths.status.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = {"result": "not started"}
    found: dict[str, Any] = {"result": "observed", "observed": True, "last_start": last,
                             "observed_memory": memory.observed()}  # fmt: skip
    store = paths.given if paths.given.cert.exists() else paths.tls
    found["certificate"] = (
        {"kind": "provided", "certificate_days_left": certs.days_left(store.cert)}
        if store is paths.given
        else certs.describe(store)
    )
    scanner = scanner_of(config, paths)
    found["malware_scan"] = scanner.describe() if scanner else {"enabled": False}
    try:
        api = manage._api(config, paths)
        if api.healthy():
            found["models"] = [{"id": m["id"], "state": (m.get("status") or {}).get("value")} for m in api.models()]
    except RuntimeError:
        pass
    return found


def fetch(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    """Download the configured models and nothing else (e.g. before the first start)."""
    paths: ContainerPaths = args.paths
    scanner = scanner_of(config, paths)
    if scanner is not None and scanner.due(starting=True):
        update_signatures(scanner, paths, dict(os.environ))
    checks = screen.Screen(paths.models, scanner)
    got, _ = artifacts.prepare(config, paths, checks)
    return {"result": "fetched", "downloaded": got}


def connect(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    """Address, authority and models. A key is shown only with `--client NAME`; the key
    an orchestrator provided is its own and is never printed without being asked for.
    """
    paths: ContainerPaths = args.paths
    if not args.client:
        return manage.connection(config, paths, None, None)
    return manage.connect(config, args)


def prune(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    return {"result": "pruned", "removed": manage.prune(config, args.paths)}


def certificate(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    paths: ContainerPaths = args.paths
    if paths.given.cert.exists():
        raise RuntimeError("the certificate is provided from outside; renew it there")
    args.names = names_of(config)
    return manage.certificate(config, args)


KEY_SECONDS = 30  # how long a command waits for the server to be restarted with its keys


def taken(paths: ContainerPaths) -> Path:
    """Which keys the server was last started with, as a digest."""
    return paths.etc / "api-keys.taken"


def _wait_taken(paths: ContainerPaths) -> bool:
    """Whether the running server was restarted with the keys as they are now. It runs in
    another container, so it looks at the keys itself; this only waits for what it says."""
    wanted = hashlib.sha256(keys.plain(paths.keys).read_bytes()).hexdigest()
    end = time.monotonic() + KEY_SECONDS
    while taken(paths).exists():
        if taken(paths).read_text() == wanted:
            return True
        if time.monotonic() > end:
            break
        time.sleep(0.2)
    return False


def client_key_add(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    """A key for one client of an orchestrator, written once, alone, to standard output:
    that line is the interface, so the key is in no report. The server is restarted with
    it: answers in progress end."""
    if not args.name:
        raise ValueError("client-key-add needs the client's name")
    value = keys.add(args.paths.keys, args.name)
    _wait_taken(args.paths)
    os.write(sys.stdout.fileno(), f"{value}\n".encode())
    return {"result": "added", "client": args.name}


def client_key_revoke(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    """Switch off a client's key. A name without a key is no error."""
    if not args.name:
        raise ValueError("client-key-revoke needs the client's name")
    if args.name == keys.OWN:
        raise ValueError("the service's own key stays")
    if args.name in keys.read(args.paths.keys):
        keys.revoke(args.paths.keys, args.name)
        if not _wait_taken(args.paths) and taken(args.paths).exists():
            raise RuntimeError("the server was not restarted yet; the key works until it is: run this again")
    return {"result": "revoked", "client": args.name}


OPERATIONS = {
    "client-key-add": client_key_add,
    "client-key-revoke": client_key_revoke,
    "validate": manage.validate,
    "fetch": fetch,
    "status": status,
    "health": manage.health,
    "bench": manage.measure,
    "models": manage.models,
    "key": manage.key,
    "connect": connect,
    "certificate": certificate,
    "backup": manage.backup,
    "restore": manage.restore,
    "prune": prune,
}
