"""The files the service runs with, from the configuration. Pure functions, so that
`plan` can say exactly what `apply` would change.
"""

from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Any

from inference import artifacts, gguf
from inference.certs import Store
from inference.config import Config

USER = "inference"
MARK = "0x696e66"  # connections the service itself opened on loopback


class Paths:
    """Where things are on a host that `bin/service` installs to."""

    container = False

    def __init__(self, root: Path = Path("/")) -> None:
        self.engines = root / "opt/inference/engine"
        self.current = root / "opt/inference/current"
        self.tool = root / "opt/inference/tool"  # a copy of this program, for the renewal timer
        self.models = root / "var/lib/inference/models"
        self.etc = root / "etc/inference"
        self.presets = self.etc / "models.ini"
        self.keys = self.etc / "api-keys"  # one key per line, with its name before it
        self.tls = Store(self.etc)
        self.cert = self.tls.cert
        self.key = self.tls.key
        self.fence = self.etc / "fence.nft"
        self.applied = self.etc / "applied.json"  # the configuration that last ran healthy
        self.unit = root / "etc/systemd/system/inference.service"
        self.fence_unit = root / "etc/systemd/system/inference-fence.service"
        self.renew_unit = root / "etc/systemd/system/inference-renew.service"
        self.renew_timer = root / "etc/systemd/system/inference-renew.timer"
        self.cache = root / "var/cache/inference"

    def model_file(self, sha256: str) -> Path:
        return self.models / f"{sha256}.gguf"

    def template_file(self, name: str) -> Path:
        """Where the engine reads a reviewed chat template (copied from templates/)."""
        return self.etc / "templates" / f"{name}.jinja"


class ContainerPaths(Paths):
    """Where things are in the image: the engine in the image, everything that must
    last in the data volume, everything else in memory.
    """

    container = True

    def __init__(self, data: Path, engine: Path, run: Path) -> None:
        super().__init__(Path("/nonexistent"))
        self.engines = engine
        self.current = engine / "current"
        self.engine_info = engine / "engine.json"
        self.models = data / "models"
        self.etc = data / "state"  # keys, authority, certificate, last good configuration
        self.keys = self.etc / "api-keys"
        self.tls = Store(self.etc)
        self.cert = self.tls.cert
        self.key = self.tls.key
        self.applied = self.etc / "applied.json"
        self.status = self.etc / "status.json"
        self.run = run
        self.presets = run / "models.ini"
        self.pid = run / "supervisor.pid"
        self.reloads = run / "reloads"  # counts the restarts a command asked for
        self.given = Store(run / "given")  # a certificate somebody else provides
        self.cache = self.models / ".cache"


def _value(value: Any) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


def _option(name: str, value: Any) -> str:
    # llama.cpp negates flags with "no-"; for the others the value is written.
    if value is False and name in ("mmap", "kv-unified"):
        return f"no-{name} = true"
    return f"{name} = {_value(value)}"


def presets(config: Config, paths: Paths) -> str:
    """llama.cpp's router presets: every model a section, shared options in [*]."""
    common = {"jinja": True, **config.defaults}
    lines = ["version = 1", "", "[*]", *(_option(k, v) for k, v in common.items())]
    for model in config.models:
        lines += ["", f"[{model.id}]", f"model = {artifacts.model_path(model, paths)}"]
        # Never the template inside the file: the reviewed one of this repository.
        lines.append(f"chat-template-file = {paths.template_file(model.template)}")
        if draft := model.companion("draft"):
            lines.append(f"model-draft = {paths.model_file(draft.sha256)}")
        if projector := model.companion("projector"):
            lines.append(f"mmproj = {paths.model_file(projector.sha256)}")
        if shards := artifacts.explicit_shards(model, paths):
            if any(set(str(path)) & set(',\r\n"') for path in shards):
                raise ValueError("the managed shard paths contain unsupported punctuation")
            lines.append("shard = " + ",".join(str(path) for path in shards))
        placement = dict(model.tensor_placement)
        if embedding := model.embedding_table:
            if embedding.placement == "cpu":
                placement[gguf.PLE_TENSOR] = "CPU"
            if embedding.load_mode is not None:
                lines.append(_option("load-mode", embedding.load_mode))
            if embedding.lazy_mode is not None:
                lines.append(_option("lazy-mode", embedding.lazy_mode))
        if placement:
            encoded = ",".join(f"^{name.replace('.', '[.]')}$={buffer}" for name, buffer in placement.items())
            lines.append(f"override-tensor = {encoded}")
        lines += [_option(k, v) for k, v in model.options.items()]
        if model.default:
            lines.append("load-on-startup = true")
    return "\n".join(lines) + "\n"


def server_args(config: Config, presets_file: Path, cert: str, key: str, keys: str) -> list[str]:
    """Every argument llama-server gets, on a host and in a container. Nothing here comes
    from a request or from a model; tuning reaches the server through the presets only.
    """
    return [
        "--models-preset", str(presets_file),
        "--models-max", str(config.models_max),
        "--host", config.host,
        "--port", str(config.port),
        "--ssl-cert-file", cert,
        "--ssl-key-file", key,
        "--api-key-file", keys,
        "--metrics",  # llama.cpp's own /metrics, behind the API key
        "--no-slots",  # would show other people's prompts
        "--no-ui",
        "--offline",  # llama.cpp's own switch against downloads; the network fence is the other
    ]  # fmt: skip


def unit(config: Config, paths: Paths, groups: list[str] | None = None) -> str:
    command = " ".join(
        [
            str(paths.current / "llama-server"),
            *server_args(
                config,
                paths.presets,
                "${CREDENTIALS_DIRECTORY}/cert",
                "${CREDENTIALS_DIRECTORY}/tlskey",
                "${CREDENTIALS_DIRECTORY}/keys",
            ),
        ]
    )
    limit = f"MemoryMax={config.memory_budget_mib}M\n" if config.memory_budget_mib is not None else ""
    return f"""[Unit]
Description=Model API (llama.cpp router, OpenAI compatible)
After=network-online.target inference-fence.service
Wants=network-online.target
Requires=inference-fence.service

[Service]
User={USER}
Group={USER}
SupplementaryGroups={' '.join(groups or ['render', 'video'])}
Environment=LD_LIBRARY_PATH={paths.current}
Environment=XDG_CACHE_HOME=/var/cache/inference
Environment=LLAMA_CACHE=/var/cache/inference/llama
CacheDirectory=inference
LoadCredential=cert:{paths.cert}
LoadCredential=tlskey:{paths.key}
LoadCredential=keys:{paths.etc}/api-keys.plain
ExecStart={command}
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
InaccessiblePaths=-{paths.models}/.quarantine
ProtectHome=yes
PrivateTmp=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
UMask=0077
LimitMEMLOCK=infinity
{limit}
[Install]
WantedBy=multi-user.target
"""


def fence(config: Config, uid: int) -> str:
    """The server answers; it never connects out. Neither a request nor a model can make
    it fetch anything: llama.cpp can otherwise download models on request.

    In router mode every loaded model is a child process that listens on loopback
    without a key. Only the service itself (the router) and root may talk to them:
    connections the service opens on loopback are marked, and a listener of the service
    other than the API port answers only marked connections.
    """
    v4 = [n for n in config.allow_from if ipaddress.ip_network(n).version == 4]
    v6 = [n for n in config.allow_from if ipaddress.ip_network(n).version == 6]
    allowed = []
    if v4:
        allowed.append(f"    tcp dport {config.port} ip saddr {{ {', '.join(v4)} }} accept")
    if v6:
        allowed.append(f"    tcp dport {config.port} ip6 saddr {{ {', '.join(v6)} }} accept")
    rules = "\n".join(allowed)
    return f"""#!/usr/sbin/nft -f
table inet inference
delete table inet inference
table inet inference {{
  chain input {{
    type filter hook input priority -10; policy accept;
    iifname "lo" accept
    ct state established,related accept
{rules}
    tcp dport {config.port} counter drop
  }}
  chain output {{
    type filter hook output priority -10; policy accept;
    oifname "lo" meta skuid {{ 0, {uid} }} tcp flags & (syn | ack) == syn ct mark set {MARK}
    oifname "lo" meta skuid {uid} tcp sport != {config.port} tcp flags & (syn | ack) == (syn | ack) ct mark != {MARK} counter reject with tcp reset
    meta skuid != {uid} accept
    oifname "lo" accept
    ct state established,related accept
    counter reject
  }}
}}
"""


def fence_unit(paths: Paths) -> str:
    return f"""[Unit]
Description=Network fence of the model API
Before=inference.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f {paths.fence}
ExecStop=/usr/sbin/nft delete table inet inference

[Install]
WantedBy=multi-user.target
"""


def renew_unit(paths: Paths) -> str:
    """Runs the installed copy of this program against the configuration that last ran
    healthy; it renews the server certificate when it is close to its end.
    """
    return f"""[Unit]
Description=Renew the certificate of the model API when it is due
After=inference.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 {paths.tool}/bin/service certificate --renew-if-due --config {paths.applied} --format json
"""


def renew_timer() -> str:
    return """[Unit]
Description=Daily check of the model API's certificate

[Timer]
OnCalendar=daily
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
"""
