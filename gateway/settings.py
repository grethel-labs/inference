"""What the environment says, checked before anything starts."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import proxy_bypass_environment  # type: ignore[attr-defined]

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
class EngineAt:
    """One engine: the one of this application, or one that runs as a service of its own."""

    name: str  # in answers and the management API
    url: str  # https://NAME:PORT
    key: str
    ca_file: str  # the authority to trust; "": the certificate is trusted on first use
    control: int | None  # the port of its control API, or None
    proxy: tuple[str, int] | None = None  # HTTP CONNECT for a separately wired engine


@dataclass(frozen=True)
class Settings:
    api_key: str  # the client's key: the API under /v1, nothing else
    admin_password: str  # the management API and page; never the chat API
    secret_key: str  # encrypts the keys of cloud connections at rest
    default_scope: str  # GET /v1/models without ?scope=
    key_scope: str  # the farthest class the client's key may use
    engines: tuple[EngineAt, ...]  # the local engines (llama.cpp router); may be none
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
    public_port: int | None = None  # the port of the public entry (person keys, local models); None: not served
    person_rate: int = 30  # requests a minute per person key
    person_tokens_day: int = 2_000_000  # tokens a day per person key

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


# An engine OpsTend connected the gateway to: `OPSTEND_AI_ENGINE_<n>_URL`, `_TOKEN`,
# `_CA_FILE`, `_NAME`, `_CONTROL_PORT`.
WIRED = re.compile(r"OPSTEND_AI_ENGINE_([1-9][0-9]?)_URL")
ENGINE_URL = re.compile(r"https://[A-Za-z0-9.-]+(:\d+)?")
ENGINE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")


def _engine_proxy(env: dict[str, str], url: str) -> tuple[str, int] | None:
    raw = env.get("https_proxy") or env.get("HTTPS_PROXY")
    bypass = {"no": env.get("no_proxy") or env.get("NO_PROXY", "")}
    if not raw or proxy_bypass_environment(urlsplit(url).netloc, bypass):
        return None
    try:
        proxy = urlsplit(raw)
        port = proxy.port
    except ValueError:
        raise Invalid("HTTPS_PROXY: expected http://HOST:PORT for wired engines") from None
    if (proxy.scheme != "http" or not proxy.hostname or proxy.username is not None
            or proxy.path not in ("", "/") or proxy.query or proxy.fragment or port == 0):  # fmt: skip
        raise Invalid("HTTPS_PROXY: expected http://HOST:PORT for wired engines")
    return proxy.hostname, 80 if port is None else port


def _engines(env: dict[str, str], rule: str) -> tuple[EngineAt, ...]:
    found = []
    url = env.get("GATEWAY_ENGINE_URL", "").rstrip("/")
    if url:
        if not ENGINE_URL.fullmatch(url):
            raise Invalid("GATEWAY_ENGINE_URL: https://NAME:PORT of the engine, e.g. https://engine:9444")
        key = _secret(env, "GATEWAY_ENGINE_KEY") or ""
        if not KEY.fullmatch(key):
            raise Invalid(f"GATEWAY_ENGINE_KEY (or GATEWAY_ENGINE_KEY_FILE), the engine's key: {rule}")
        found.append(EngineAt("engine", url, key, "", _number(env, "GATEWAY_ENGINE_CONTROL_PORT", 9446, 1024, 65535)))
    for number in sorted(int(m.group(1)) for name in env if (m := WIRED.fullmatch(name))):
        base = f"OPSTEND_AI_ENGINE_{number}"
        url = env[f"{base}_URL"].rstrip("/").removesuffix("/v1")
        if not ENGINE_URL.fullmatch(url):
            raise Invalid(f"{base}_URL: https://NAME:PORT of the engine")
        key = env.get(f"{base}_TOKEN", "").strip()
        if not KEY.fullmatch(key):
            raise Invalid(f"{base}_TOKEN, the key for that engine: {rule}")
        name = env.get(f"{base}_NAME", "") or f"engine-{number}"
        if not ENGINE_NAME.fullmatch(name) or name in {e.name for e in found}:
            raise Invalid(f"{base}_NAME: a name of its own: letters, digits, '.', '_' or '-'")
        control = _number(env, f"{base}_CONTROL_PORT", 0, 1024, 65535) or None
        found.append(EngineAt(name, url, key, env.get(f"{base}_CA_FILE", ""), control,
                              _engine_proxy(env, url)))  # fmt: skip
    return tuple(found)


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
    engines = _engines(env, rule)
    names = [n.strip() for n in env.get("GATEWAY_NAMES", "localhost").split(",") if n.strip()]
    if not names or not all(NAME.fullmatch(n) for n in names):
        raise Invalid("GATEWAY_NAMES: names and addresses the client uses, separated by commas")
    backends = tuple(b.strip() for b in env.get("GATEWAY_BACKENDS", ",".join(BACKENDS)).split(",") if b.strip())
    if not set(backends) <= set(BACKENDS):
        raise Invalid(f"GATEWAY_BACKENDS: some of {', '.join(BACKENDS)}, separated by commas, or empty for none")
    port = _number(env, "GATEWAY_PORT", PORT, 1024, 65535)
    public = _number(env, "GATEWAY_PUBLIC_PORT", 0, 1024, 65535) or None
    if public == port:
        raise Invalid("GATEWAY_PUBLIC_PORT must differ from GATEWAY_PORT: the management API must not be on the public port")
    opt = Path(env.get("GATEWAY_OPT", "/opt/gateway"))
    agy = env.get("GATEWAY_AGY", "")
    return Settings(
        api_key=key,
        admin_password=admin,
        secret_key=secret,
        default_scope=scopes["GATEWAY_DEFAULT_SCOPE"],
        key_scope=scopes["GATEWAY_KEY_SCOPE"],
        engines=engines,
        names=names,
        port=port,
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
        public_port=public,
        person_rate=_number(env, "GATEWAY_PERSON_RATE", 30, 1, 100_000),
        person_tokens_day=_number(env, "GATEWAY_PERSON_TOKENS_DAY", 2_000_000, 1, 10**12),
    )
