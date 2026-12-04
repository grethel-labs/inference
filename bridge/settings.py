"""What the environment says, checked before anything starts."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from inference.config import Invalid

PORT = 9445
BACKENDS = ("codex", "google", "ollama")
KEY = re.compile(r"[A-Za-z0-9._~+/=-]{32,256}")
NAME = re.compile(r"[A-Za-z0-9.:-]{1,253}")
# Passed on to the command-line tools; nothing else of the bridge's environment is.
PASS_ON = ("PATH", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR",
           "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy")  # fmt: skip


def _secret(env: dict[str, str], name: str) -> str | None:
    """A value given directly or as a mounted file (`NAME_FILE`)."""
    if env.get(name):
        return env[name].strip()
    if env.get(name + "_FILE"):
        try:
            return Path(env[name + "_FILE"]).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise Invalid(f"{name}_FILE cannot be read: {exc.strerror}") from exc
    return None


def _number(env: dict[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name, "")
    if not raw:
        return default
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise Invalid(f"{name}: a whole number from {low} to {high}")
    return int(raw)


@dataclass(frozen=True)
class Settings:
    api_key: str
    names: list[str]
    port: int
    host: str
    data: Path
    opt: Path
    backends: tuple[str, ...]
    timeout: int  # seconds a CLI may take for one answer, waiting in the queue included
    queue: int  # requests that may wait per backend
    codex: Path
    ollama: Path
    agy: Path | None  # None: the pinned release, downloaded into the tools volume
    ollama_port: int
    ollama_catalog: str
    google_settings: str
    passed_env: dict[str, str] = field(default_factory=dict)

    @property
    def state(self) -> Path:
        return self.data / "state"

    @property
    def tools(self) -> Path:
        return self.data / "tools"

    @property
    def tls(self) -> Path:
        return self.state / "tls"

    def home(self, backend: str) -> Path:
        """Where a backend keeps its sign-in and settings: in the state volume, 0700."""
        return self.state / backend


# Antigravity CLI settings for every headless run: every action of its agent needs a
# review, which headless mode refuses ("soft-denied"); its terminal sandbox on.
GOOGLE_SETTINGS = '{"toolPermission": "strict", "enableTerminalSandbox": true}'


def load(env: dict[str, str] | None = None, need_key: bool = True) -> Settings:
    env = dict(os.environ) if env is None else env
    key = _secret(env, "BRIDGE_API_KEY") or ""
    if need_key and not KEY.fullmatch(key):
        raise Invalid("BRIDGE_API_KEY (or BRIDGE_API_KEY_FILE): the client's key, 32 to 256 letters, digits or . _ ~ + / = -")
    names = [n.strip() for n in env.get("BRIDGE_NAMES", "localhost").split(",") if n.strip()]
    if not names or not all(NAME.fullmatch(n) for n in names):
        raise Invalid("BRIDGE_NAMES: names and addresses the client uses, separated by commas")
    backends = tuple(b.strip() for b in env.get("BRIDGE_BACKENDS", ",".join(BACKENDS)).split(",") if b.strip())
    if not backends or not set(backends) <= set(BACKENDS):
        raise Invalid(f"BRIDGE_BACKENDS: some of {', '.join(BACKENDS)}, separated by commas")
    opt = Path(env.get("BRIDGE_OPT", "/opt/bridge"))
    agy = env.get("BRIDGE_AGY", "")
    return Settings(
        api_key=key,
        names=names,
        port=_number(env, "BRIDGE_PORT", PORT, 1024, 65535),
        host=env.get("BRIDGE_HOST", "0.0.0.0"),  # noqa: S104 - the runtime decides who can reach it
        data=Path(env.get("BRIDGE_DATA", "/data")),
        opt=opt,
        backends=backends,
        timeout=_number(env, "BRIDGE_TIMEOUT", 240, 5, 3600),
        queue=_number(env, "BRIDGE_QUEUE", 4, 0, 100),
        codex=Path(env.get("BRIDGE_CODEX", str(opt / "codex"))),
        ollama=Path(env.get("BRIDGE_OLLAMA", str(opt / "ollama"))),
        agy=Path(agy) if agy else None,
        ollama_port=_number(env, "BRIDGE_OLLAMA_PORT", 11434, 1024, 65535),
        ollama_catalog=env.get("BRIDGE_OLLAMA_CATALOG", "https://ollama.com/api/tags"),
        google_settings=env.get("BRIDGE_GOOGLE_SETTINGS", GOOGLE_SETTINGS),
        passed_env={k: env[k] for k in PASS_ON if k in env},
    )
