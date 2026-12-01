"""The files the service runs with, from the configuration. Pure functions, so that
`plan` can say exactly what `apply` would change.
"""

from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Any

from inference.config import Config

USER = "inference"
PORTS_INTERNAL = "127.0.0.0/8"


class Paths:
    def __init__(self, root: Path = Path("/")) -> None:
        self.engines = root / "opt/inference/engine"
        self.current = root / "opt/inference/current"
        self.models = root / "var/lib/inference/models"
        self.etc = root / "etc/inference"
        self.presets = self.etc / "models.ini"
        self.keys = self.etc / "api-keys"  # one key per line, with its name before it
        self.cert = self.etc / "tls.crt"
        self.key = self.etc / "tls.key"
        self.fence = self.etc / "fence.nft"
        self.unit = root / "etc/systemd/system/inference.service"
        self.fence_unit = root / "etc/systemd/system/inference-fence.service"
        self.state = root / "var/lib/inference/state.json"

    def model_file(self, sha256: str) -> Path:
        return self.models / f"{sha256}.gguf"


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
        lines += ["", f"[{model.id}]", f"model = {paths.model_file(model.model.sha256)}"]
        if model.draft:
            lines.append(f"model-draft = {paths.model_file(model.draft.sha256)}")
        if model.projector:
            lines.append(f"mmproj = {paths.model_file(model.projector.sha256)}")
        lines += [_option(k, v) for k, v in model.options.items()]
        if model.default:
            lines.append("load-on-startup = true")
    return "\n".join(lines) + "\n"


def unit(config: Config, paths: Paths, groups: list[str] | None = None) -> str:
    server = paths.current / "llama-server"
    command = " ".join(
        [
            str(server),
            "--models-preset",
            str(paths.presets),
            "--models-max",
            str(config.models_max),
            "--host",
            config.host,
            "--port",
            str(config.port),
            "--ssl-cert-file",
            "${CREDENTIALS_DIRECTORY}/cert",
            "--ssl-key-file",
            "${CREDENTIALS_DIRECTORY}/tlskey",
            "--api-key-file",
            "${CREDENTIALS_DIRECTORY}/keys",
            "--metrics",
            "--no-slots",  # would show other people's prompts
            "--no-ui",
        ]
    )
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

[Install]
WantedBy=multi-user.target
"""


def fence(config: Config, uid: int) -> str:
    """The server answers; it never connects out. Neither a request nor a model can make
    it fetch anything: llama.cpp can otherwise download models on request.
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
