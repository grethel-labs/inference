"""What the environment says, checked before anything starts."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from inference.config import Invalid

PORT = 9445
BACKENDS = ("codex", "gemini", "ollama")  # the subscription backends
SCOPES = ("local", "subscription", "cloud")
KEY = re.compile(r"[A-Za-z0-9._~+/=-]{32,256}")
NAME = re.compile(r"[A-Za-z0-9.:-]{1,253}")
# Passed on to the command-line tools; nothing else of the gateway's environment is.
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
    api_key: str  # the client's key: the API under /v1, nothing else
    admin_password: str  # the management API and page; never the chat API
    secret_key: str  # encrypts the keys of cloud connections at rest
    default_scope: str  # GET /v1/models without ?scope=
    key_scope: str  # the farthest class the client's key may use
    engine_url: str  # the local engine (llama.cpp router) in the application's network, or ""
    engine_key: str
    engine_control: int  # the engine's control API (downloads), on the same host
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
    key = _secret(env, "GATEWAY_API_KEY") or ""
    admin = _secret(env, "GATEWAY_ADMIN_PASSWORD") or ""
    secret = _secret(env, "GATEWAY_SECRET_KEY") or ""
    rule = "32 to 256 letters, digits or . _ ~ + / = -"
    if need_key:
        for name, value in (("GATEWAY_API_KEY", key), ("GATEWAY_ADMIN_PASSWORD", admin), ("GATEWAY_SECRET_KEY", secret)):
            if not KEY.fullmatch(value):
                raise Invalid(f"{name} (or {name}_FILE): {rule}")
        if len({key, admin, secret}) != 3:
            raise Invalid("GATEWAY_API_KEY, GATEWAY_ADMIN_PASSWORD and GATEWAY_SECRET_KEY must differ")
    scopes = {}
    for name, default in (("GATEWAY_DEFAULT_SCOPE", "local"), ("GATEWAY_KEY_SCOPE", "cloud")):
        scopes[name] = env.get(name, default)
        if scopes[name] not in SCOPES:
            raise Invalid(f"{name}: one of {', '.join(SCOPES)}")
    engine_url = env.get("GATEWAY_ENGINE_URL", "").rstrip("/")
    if engine_url and not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?", engine_url):
        raise Invalid("GATEWAY_ENGINE_URL: https://NAME:PORT of the engine, e.g. https://engine:9444")
    engine_key = _secret(env, "GATEWAY_ENGINE_KEY") or ""
    if engine_url and not KEY.fullmatch(engine_key):
        raise Invalid(f"GATEWAY_ENGINE_KEY (or GATEWAY_ENGINE_KEY_FILE), the engine's key: {rule}")
    names = [n.strip() for n in env.get("GATEWAY_NAMES", "localhost").split(",") if n.strip()]
    if not names or not all(NAME.fullmatch(n) for n in names):
        raise Invalid("GATEWAY_NAMES: names and addresses the client uses, separated by commas")
    backends = tuple(b.strip() for b in env.get("GATEWAY_BACKENDS", ",".join(BACKENDS)).split(",") if b.strip())
    if not set(backends) <= set(BACKENDS):
        raise Invalid(f"GATEWAY_BACKENDS: some of {', '.join(BACKENDS)}, separated by commas, or empty for none")
    opt = Path(env.get("GATEWAY_OPT", "/opt/gateway"))
    agy = env.get("GATEWAY_AGY", "")
    return Settings(
        api_key=key,
        admin_password=admin,
        secret_key=secret,
        default_scope=scopes["GATEWAY_DEFAULT_SCOPE"],
        key_scope=scopes["GATEWAY_KEY_SCOPE"],
        engine_url=engine_url,
        engine_key=engine_key,
        engine_control=_number(env, "GATEWAY_ENGINE_CONTROL_PORT", 9446, 1024, 65535),
        names=names,
        port=_number(env, "GATEWAY_PORT", PORT, 1024, 65535),
        host=env.get("GATEWAY_HOST", "0.0.0.0"),  # noqa: S104 - the runtime decides who can reach it
        data=Path(env.get("GATEWAY_DATA", "/data")),
        opt=opt,
        backends=backends,
        timeout=_number(env, "GATEWAY_TIMEOUT", 240, 5, 3600),
        queue=_number(env, "GATEWAY_QUEUE", 4, 0, 100),
        codex=Path(env.get("GATEWAY_CODEX", str(opt / "codex"))),
        ollama=Path(env.get("GATEWAY_OLLAMA", str(opt / "ollama"))),
        agy=Path(agy) if agy else None,
        ollama_port=_number(env, "GATEWAY_OLLAMA_PORT", 11434, 1024, 65535),
        ollama_catalog=env.get("GATEWAY_OLLAMA_CATALOG", "https://ollama.com/api/tags"),
        google_settings=env.get("GATEWAY_GOOGLE_SETTINGS", GOOGLE_SETTINGS),
        passed_env={k: env[k] for k in PASS_ON if k in env},
    )
