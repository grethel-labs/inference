"""The backends: official command-line tools, each signed in with its owner's account.

- `codex`: OpenAI's Codex CLI with a ChatGPT sign-in (`codex exec`, `codex login
  --device-auth`).
- `google`: Google's Antigravity CLI (`agy -p`), signed in with a Google account. At the
  account owner's own risk: see docs/bridge.md.
- `ollama`: Ollama's own server on loopback, signed in to ollama.com (`ollama signin`'s
  flow), for cloud models.

Nothing here talks to a model service directly: the unmodified tools do. A backend is
offered when it is signed in. Each has its own queue (the tools are slow) and every run
has a time limit.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bridge import tools
from bridge.settings import Settings

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>78]")
URL = re.compile(r"https://[^\s\"'<>\x1b]+")
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,120}")
SIGN_IN_WAIT = 45.0  # seconds a sign-in may take to show its address
SIGN_IN_KEEP = 900.0  # seconds a started sign-in waits for its owner
PROMPT_MAX = 120_000  # bytes of conversation for a tool that takes it as an argument


class BridgeError(Exception):
    """An answer to the client: HTTP status, an OpenAI-style error type and code."""

    def __init__(self, status: int, message: str, code: str = "bridge_error", kind: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.kind = kind or ("invalid_request_error" if 400 <= status < 500 else "server_error")

    def body(self) -> dict[str, Any]:
        return {"error": {"message": self.message, "type": self.kind, "param": None, "code": self.code}}


def not_signed_in(backend: Backend) -> BridgeError:
    return BridgeError(
        503,
        f"sign in first: {backend.label} is not signed in. Run the action \"Sign in: {backend.label}\" "
        f"(bridge sign-in {backend.name}).",
        "not_signed_in",
    )


@dataclass(frozen=True)
class Model:
    id: str
    backend: str
    context: int | None = None
    default: bool = False

    def listed(self) -> dict[str, Any]:
        found: dict[str, Any] = {"id": self.id, "object": "model", "created": 0, "owned_by": self.backend}
        if self.context:
            found["context_window"] = self.context
        return found


@dataclass
class Relay:
    """An answer of Ollama's server, passed on as it comes."""

    status: int
    content_type: str
    stream: Any  # a file-like object with read()


def log(text: str) -> None:
    """The service's log: standard error, one line, never a key, code or prompt."""
    print(text, file=sys.stderr, flush=True)


def plain(text: str) -> str:
    return ANSI.sub("", text).replace("\r", "")


def text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
            elif isinstance(part, dict):
                parts.append(f"[{part.get('type', 'part')} left out: this backend takes text only]")
            else:
                parts.append(str(part))
        return "\n".join(parts)
    return str(content)


ROLES = {"system": "System", "developer": "System", "user": "User", "assistant": "Assistant", "tool": "Result"}


def prompt(messages: list[dict[str, Any]]) -> str:
    """A conversation as one prompt for a tool that takes one: the roles in brackets."""
    lines = [
        "Below is a conversation between a user and an assistant, with the instructions the "
        "assistant follows. Write the assistant's next reply, as plain text, and nothing else. "
        "Do not run commands, read or change files, or browse: answer from the conversation.",
        "",
    ]
    for message in messages:
        role = ROLES.get(str(message.get("role", "user")), "User")
        lines += [f"[{role}]", text_of(message.get("content")).strip(), ""]
    lines.append("[Assistant]")
    return "\n".join(lines)


def completion(model: str, text: str) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
    }


def _stop(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        process.kill()
    process.wait(timeout=10)


def run(argv: list[str], env: dict[str, str], timeout: float, *, stdin: str | None = None,
        cwd: Path | None = None, label: str = "") -> subprocess.CompletedProcess[str]:  # fmt: skip
    """One run of a tool in its own process group, killed with all its children when it
    takes longer than `timeout`.
    """
    if timeout <= 0:
        raise BridgeError(504, f"{label or argv[0]} had no time left to answer", "timeout")
    process = subprocess.Popen(  # noqa: S603 - fixed argument lists
        argv, env=env, cwd=cwd, text=True, start_new_session=True,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )  # fmt: skip
    try:
        out, err = process.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        _stop(process)
        process.communicate()
        raise BridgeError(504, f"{label or argv[0]} did not answer within {int(timeout)} seconds", "timeout") from None
    return subprocess.CompletedProcess(argv, process.returncode, out, err)


def tail(text: str, size: int = 300) -> str:
    lines = [line.strip() for line in plain(text).splitlines() if line.strip() and "WARNING: proceeding" not in line]
    return " ".join(lines)[-size:]


class Lane:
    """One backend's queue: `parallel` runs at a time, `waiting` more may wait."""

    def __init__(self, parallel: int, waiting: int) -> None:
        self.slots = threading.BoundedSemaphore(parallel)
        self.limit = parallel + waiting
        self.lock = threading.Lock()
        self.inside = 0

    @contextmanager
    def turn(self, deadline: float, label: str) -> Iterator[None]:
        with self.lock:
            if self.inside >= self.limit:
                raise BridgeError(429, f"{label} is busy: too many requests are waiting", "busy", "rate_limit_error")
            self.inside += 1
        try:
            if not self.slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
                raise BridgeError(504, f"{label} was busy for longer than the time limit", "timeout")
            try:
                yield
            finally:
                self.slots.release()
        finally:
            with self.lock:
                self.inside -= 1


@dataclass
class Pending:
    """A sign-in that waits for its owner in a browser. Its output stays in memory and is
    never logged: it may hold codes.
    """

    process: subprocess.Popen[Any]
    started: float = field(default_factory=time.monotonic)
    text: list[str] = field(default_factory=list)
    master: int | None = None  # the terminal of a tool that needs one
    finished: threading.Event = field(default_factory=threading.Event)

    def output(self) -> str:
        return plain("".join(self.text))

    def alive(self) -> bool:
        return self.process.poll() is None and time.monotonic() - self.started < SIGN_IN_KEEP

    def stop(self) -> None:
        _stop(self.process)
        if self.master is not None:
            try:
                os.close(self.master)
            except OSError:
                pass
            self.master = None


class Backend:
    name = ""
    label = ""
    parallel = 1

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.lane = Lane(self.parallel, settings.queue)
        self.lock = threading.Lock()
        self.pending: Pending | None = None
        self._status: tuple[float, dict[str, Any]] | None = None
        self.status_seconds = 30.0

    # -- what every backend has ------------------------------------------------------

    @property
    def home(self) -> Path:
        return self.s.home(self.name)

    def env(self, **more: str) -> dict[str, str]:
        """The tool's environment: proxy and locale from the bridge's, its own home, and
        nothing else (the client's key never reaches a tool).
        """
        return {**self.s.passed_env, "HOME": str(self.home), "NO_COLOR": "1", **more}

    def installed(self) -> bool:
        return True

    def prepare(self) -> None:
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.home.chmod(0o700)

    def status(self, fresh: bool = False) -> dict[str, Any]:
        cached = self._status
        if not fresh and cached and time.monotonic() - cached[0] < self.status_seconds:
            found = dict(cached[1])
        else:
            found = {"name": self.name, "label": self.label, **self.check()}
            self._status = (time.monotonic(), found)
            found = dict(found)
        if self.pending is not None and self.pending.alive():
            found["sign_in_pending"] = True
        return found

    def forget_status(self) -> None:
        self._status = None

    def signed_in(self) -> bool:
        return bool(self.status().get("signed_in"))

    def stop(self) -> None:
        with self.lock:
            if self.pending is not None:
                self.pending.stop()
                self.pending = None

    def _replace_pending(self, pending: Pending | None) -> None:
        if self.pending is not None:
            self.pending.stop()
        self.pending = pending

    def _watch(self, pending: Pending, stream: Any) -> None:
        """Collect a sign-in's output until it ends; then the status is asked again."""

        def read() -> None:
            try:
                while True:
                    chunk = stream()
                    if not chunk:
                        break
                    pending.text.append(chunk)
                    if len(pending.text) > 2000:
                        del pending.text[:1000]
            except OSError:
                pass
            pending.process.wait()
            pending.finished.set()
            self.forget_status()
            log(f"bridge: sign-in of {self.name} ended with code {pending.process.returncode}")

        threading.Thread(target=read, daemon=True, name=f"sign-in-{self.name}").start()

    def _wait_for(self, pending: Pending, find: Any, nudge: Any = None) -> Any:
        """Wait until `find(output)` finds what the owner needs, the tool ends, or time is up."""
        start = time.monotonic()
        nudged = 0
        while time.monotonic() - start < SIGN_IN_WAIT:
            found = find(pending.output())
            if found:
                return found
            if pending.finished.is_set():
                break
            if nudge is not None and nudged < 3 and time.monotonic() - start > 4 * (nudged + 1):
                nudge()
                nudged += 1
            time.sleep(0.2)
        found = find(pending.output())
        if found:
            return found
        why = tail(pending.output()) or "no output"
        pending.stop()
        self.pending = None
        raise BridgeError(502, f"{self.label}: the sign-in did not show an address ({why})", "sign_in_failed")

    # -- per backend -----------------------------------------------------------------

    def check(self) -> dict[str, Any]:
        raise NotImplementedError

    def models(self) -> list[Model]:
        raise NotImplementedError

    def chat(self, slug: str | None, body: dict[str, Any], deadline: float) -> dict[str, Any] | Relay:
        raise NotImplementedError

    def sign_in(self) -> dict[str, Any]:
        raise NotImplementedError

    def sign_in_code(self, code: str) -> dict[str, Any]:
        raise BridgeError(400, f"{self.label} needs no code: its sign-in finishes in the browser", "no_code_needed")

    def sign_out(self) -> dict[str, Any]:
        raise NotImplementedError

    def tools_refused(self) -> BridgeError:
        return BridgeError(
            400,
            f"tools are not supported by the backend {self.name}: its command-line tool answers in text "
            "only. Send the request without tools.",
            "tools_unsupported",
        )


# -- Codex ---------------------------------------------------------------------------------

# Codex features that let its agent act or reach out; the bridge wants answers only.
CODEX_OFF = ("shell_tool", "unified_exec", "apps", "plugins", "remote_plugin", "browser_use", "browser_use_external",
             "computer_use", "image_generation", "multi_agent", "hooks", "goals", "view_image", "daemon_auto_start",
             "skill_mcp_dependency_install", "plugin_discovery_prefetch", "tool_suggest", "in_app_browser")  # fmt: skip
CODEX_CONFIG = ('cli_auth_credentials_store="file"', "check_for_update_on_startup=false")


def device_code(text: str) -> dict[str, Any] | None:
    """Address and one-time code from `codex login --device-auth`'s output."""
    text = plain(text)
    url = URL.search(text)
    code = None
    lines = [line.strip() for line in text.splitlines()]
    for n, line in enumerate(lines):
        if "one-time code" in line.lower():
            code = next((x for x in lines[n + 1 :] if x), None)
            break
    if code is None:
        found = re.search(r"\b[A-Z0-9]{4,}(?:-[A-Z0-9]{4,})+\b", text)
        code = found.group(0) if found else None
    if not url or not code:
        return None
    minutes = re.search(r"expires in (\d+) minutes", text)
    return {"url": url.group(0).rstrip(".,)"), "code": code, "expires_in": int(minutes.group(1)) * 60 if minutes else 900}


class Codex(Backend):
    name = "codex"
    label = "ChatGPT (Codex)"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self._models: tuple[float, list[Model]] | None = None

    def installed(self) -> bool:
        return self.s.codex.exists()

    def argv(self, *more: str) -> list[str]:
        config = [x for pair in CODEX_CONFIG for x in ("-c", pair)]
        return [str(self.s.codex), *more[:1], *config, *more[1:]]

    def codex_env(self) -> dict[str, str]:
        return self.env(CODEX_HOME=str(self.home))

    def check(self) -> dict[str, Any]:
        if not self.installed():
            return {"signed_in": False, "error": "the Codex CLI is not in this image"}
        done = run(self.argv("login", "status"), self.codex_env(), 30, label="codex login status")
        said = tail(done.stderr + done.stdout, 120)
        if done.returncode != 0:
            return {"signed_in": False}
        account = said.removeprefix("Logged in using ").strip() if said.startswith("Logged in using") else said
        return {"signed_in": True, "account": account or "signed in"}

    def models(self) -> list[Model]:
        cached = self._models
        if cached and time.monotonic() - cached[0] < 600:
            return cached[1]
        done = run(self.argv("debug", "models"), self.codex_env(), 60, label="codex debug models")
        listed: list[Model] = []
        if done.returncode == 0:
            try:
                catalog = json.loads(done.stdout)
            except ValueError:
                catalog = {}
            for entry in catalog.get("models", []) if isinstance(catalog, dict) else []:
                if not isinstance(entry, dict) or entry.get("visibility") != "list" or not entry.get("slug"):
                    continue
                window = entry.get("context_window")
                share = entry.get("effective_context_window_percent") or 100
                context = int(window * share / 100) if isinstance(window, int) else None
                listed.append(Model(f"codex/{entry['slug']}", self.name, context))
        known = [m.context for m in listed if m.context]
        found = [Model("codex", self.name, min(known) if known else None), *listed]
        self._models = (time.monotonic(), found)
        return found

    def chat(self, slug: str | None, body: dict[str, Any], deadline: float) -> dict[str, Any]:
        if body.get("tools"):
            raise self.tools_refused()
        if not self.signed_in():
            raise not_signed_in(self)
        text = prompt(body.get("messages") or [])
        with self.lane.turn(deadline, self.label), tempfile.TemporaryDirectory(prefix="codex-") as tmp:
            answer = Path(tmp) / "answer.txt"
            argv = self.argv("exec", "--skip-git-repo-check", "--sandbox", "read-only", "--ephemeral",
                             "--ignore-user-config", "--ignore-rules", "--color", "never",
                             *(x for f in CODEX_OFF for x in ("--disable", f)))  # fmt: skip
            if slug:
                argv += ["-m", slug]
            argv += ["-o", str(answer), "-"]
            work = Path(tmp) / "work"
            work.mkdir()
            done = run(argv, self.codex_env(), deadline - time.monotonic(), stdin=text, cwd=work, label="codex")
            said = answer.read_text(encoding="utf-8").strip() if answer.exists() else ""
        if done.returncode != 0 or not said:
            why = tail(done.stderr + "\n" + done.stdout)
            if re.search(r"not logged in|log ?in again|401|unauthori[sz]ed|refresh token", why, re.I):
                self.forget_status()
                raise not_signed_in(self)
            raise BridgeError(502, f"codex failed (code {done.returncode}): {why or 'no answer'}", "backend_failed")
        return completion(f"codex/{slug}" if slug else "codex", said)

    def sign_in(self) -> dict[str, Any]:
        with self.lock:
            state = self.status(fresh=True)
            if state.get("signed_in"):
                return {"backend": self.name, "signed_in": True, "account": state.get("account")}
            self.prepare()
            process = subprocess.Popen(  # noqa: S603
                self.argv("login", "--device-auth"), env=self.codex_env(), cwd=self.home, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
            )  # fmt: skip
            pending = Pending(process)
            self._replace_pending(pending)
            assert process.stdout is not None
            self._watch(pending, process.stdout.readline)
            found = self._wait_for(pending, device_code)
            return {"backend": self.name, **found,
                    "next": "Open the address, sign in with your ChatGPT account and enter the code. "
                            "The sign-in finishes by itself; the action \"Sign-in status\" shows it."}  # fmt: skip

    def sign_out(self) -> dict[str, Any]:
        self.stop()
        done = run(self.argv("logout"), self.codex_env(), 30, label="codex logout")
        self.forget_status()
        return {"backend": self.name, "signed_in": False, "said": tail(done.stderr + done.stdout, 120)}


# -- Google (Antigravity CLI) ------------------------------------------------------------------


def google_address(text: str) -> dict[str, Any] | None:
    found = [u.rstrip(".,)") for u in URL.findall(plain(text))]
    sign_in = [u for u in found if "accounts.google.com" in u or "oauth" in u.lower()]
    return {"url": sign_in[0]} if sign_in else None


class Google(Backend):
    name = "google"
    label = "Google (Antigravity CLI)"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.status_seconds = 120.0

    @property
    def binary(self) -> Path:
        if self.s.agy is not None:
            return self.s.agy
        found = tools.pin("antigravity", os.uname().machine)
        return self.s.tools / f"antigravity-{found.release}" / "antigravity"

    def installed(self) -> bool:
        return self.binary.exists()

    def install(self) -> None:
        if self.s.agy is not None or self.installed():
            return
        tools.install(tools.pin("antigravity", os.uname().machine), self.binary)

    def google_env(self, **more: str) -> dict[str, str]:
        home = str(self.home)
        found = {"XDG_CONFIG_HOME": f"{home}/.config", "XDG_DATA_HOME": f"{home}/.local/share",
                 "XDG_CACHE_HOME": f"{home}/.cache", "XDG_STATE_HOME": f"{home}/.local/state", "TERM": "dumb"}
        return self.env(**{**found, **more})  # fmt: skip

    def _models_run(self) -> subprocess.CompletedProcess[str]:
        return run([str(self.binary), "models"], self.google_env(), 60, cwd=self.home, label="agy models")

    def check(self) -> dict[str, Any]:
        if not self.installed():
            return {"signed_in": False}
        done = self._models_run()
        slugs = self._slugs(done.stdout)
        if done.returncode != 0 or not slugs:
            return {"signed_in": False}
        return {"signed_in": True}

    @staticmethod
    def _slugs(text: str) -> list[str]:
        found = []
        for line in plain(text).splitlines():
            words = line.replace("*", " ").replace("|", " ").split()
            if not words:
                continue
            word = words[0].strip("-•:")
            if SLUG.fullmatch(word) and any(c.isdigit() for c in word) and "-" in word:
                found.append(word)
        return list(dict.fromkeys(found))

    def models(self) -> list[Model]:
        done = self._models_run()
        return [Model("google", self.name), *(Model(f"google/{s}", self.name) for s in self._slugs(done.stdout))]

    def chat(self, slug: str | None, body: dict[str, Any], deadline: float) -> dict[str, Any]:
        if body.get("tools"):
            raise self.tools_refused()
        if not self.signed_in():
            raise not_signed_in(self)
        text = prompt(body.get("messages") or [])
        if len(text.encode()) > PROMPT_MAX:
            raise BridgeError(400, f"the conversation is longer than {PROMPT_MAX} bytes, more than this backend takes",
                              "context_length_exceeded")  # fmt: skip
        with self.lane.turn(deadline, self.label), tempfile.TemporaryDirectory(prefix="agy-") as tmp:
            left = int(deadline - time.monotonic())
            argv = [str(self.binary), "-p", text, "--output-format", "json", "--print-timeout", f"{max(left - 5, 1)}s",
                    "--disable-slash-commands", "--settings", self.s.google_settings]  # fmt: skip
            if slug:
                argv += ["--model", slug]
            done = run(argv, self.google_env(), left, cwd=Path(tmp), label="agy")
        said, error = "", ""
        for line in reversed(done.stdout.strip().splitlines()):
            try:
                envelope = json.loads(line)
            except ValueError:
                continue
            if isinstance(envelope, dict):
                said = str(envelope.get("response") or "").strip()
                error = str(envelope.get("error") or "")
                break
        if done.returncode != 0 or not said:
            why = tail(f"{error}\n{done.stderr}")
            if re.search(r"authentication required|not (signed|logged) in|sign in|unauthenticated|401", why, re.I):
                self.forget_status()
                raise not_signed_in(self)
            raise BridgeError(502, f"agy failed (code {done.returncode}): {why or 'no answer'}", "backend_failed")
        return completion(f"google/{slug}" if slug else "google", said)

    def sign_in(self) -> dict[str, Any]:
        with self.lock:
            self.prepare()
            self.install()
            state = self.status(fresh=True)
            if state.get("signed_in"):
                return {"backend": self.name, "signed_in": True}
            master, slave = os.openpty()
            # A wide terminal keeps the address on one line.
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 1000, 0, 0))
            # Without a browser here, the CLI's flow for SSH sessions applies: it shows an
            # address and asks for the code the browser shows after the sign-in.
            env = self.google_env(TERM="xterm-256color", SSH_CONNECTION="203.0.113.1 50000 203.0.113.2 22",
                                  SSH_CLIENT="203.0.113.1 50000 22", SSH_TTY="/dev/pts/0")  # fmt: skip
            process = subprocess.Popen(  # noqa: S603
                [str(self.binary)], env=env, cwd=self.home, start_new_session=True,
                stdin=slave, stdout=slave, stderr=slave,
            )  # fmt: skip
            os.close(slave)
            pending = Pending(process, master=master)
            self._replace_pending(pending)

            def chunk() -> str:
                fd = pending.master
                if fd is None:
                    return ""
                try:
                    return os.read(fd, 65536).decode("utf-8", "replace")
                except OSError:
                    return ""

            def nudge() -> None:  # the first choice of a menu: a personal Google account
                if pending.master is not None:
                    os.write(pending.master, b"\r")

            self._watch(pending, chunk)
            found = self._wait_for(pending, google_address, nudge)
            return {"backend": self.name, **found, "needs_code": True, "expires_in": int(SIGN_IN_KEEP),
                    "next": "Open the address and sign in with your Google account. Then give the code the browser "
                            "shows (or the address it ends at) to: bridge sign-in-code google CODE."}  # fmt: skip

    def sign_in_code(self, code: str) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z0-9/_.~:?=&%#+-]{4,4096}", code):
            raise BridgeError(400, "that is not a sign-in code or address", "invalid_code")
        with self.lock:
            pending = self.pending
            if pending is None or not pending.alive() or pending.master is None:
                raise BridgeError(409, "no Google sign-in is waiting for a code: start it again", "no_sign_in")
            os.write(pending.master, code.encode() + b"\r")
            start = time.monotonic()
            while time.monotonic() - start < 60 and not pending.finished.is_set():
                if self.status(fresh=True).get("signed_in"):
                    break
                time.sleep(3)
            state = self.status(fresh=True)
            if state.get("signed_in"):
                pending.stop()
                self.pending = None
            return {"backend": self.name, "signed_in": bool(state.get("signed_in"))}

    def sign_out(self) -> dict[str, Any]:
        self.stop()
        # The CLI signs out only in its interactive prompt; its sign-in lives in its home.
        shutil.rmtree(self.home, ignore_errors=True)
        self.prepare()
        self.forget_status()
        return {"backend": self.name, "signed_in": False}


# -- Ollama ------------------------------------------------------------------------------------


def cloud_name(slug: str) -> str:
    """Ollama's name for a cloud model: an explicit `:cloud` or `-cloud` tag."""
    if slug.endswith((":cloud", "-cloud")):
        return slug
    return f"{slug}-cloud" if ":" in slug.rsplit("/", 1)[-1] else f"{slug}:cloud"


class Ollama(Backend):
    name = "ollama"
    label = "Ollama"
    parallel = 4

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.server: subprocess.Popen[bytes] | None = None
        self.local = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback, never a proxy
        self._catalog: tuple[float, list[str]] | None = None
        self.started = threading.Lock()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.s.ollama_port}"

    def installed(self) -> bool:
        return self.s.ollama.exists()

    def start(self) -> None:
        """Ollama's server, on loopback only: it has no keys of its own and is never published."""
        with self.started:
            if self.server is not None and self.server.poll() is None:
                return
            self.prepare()
            env = self.env(OLLAMA_HOST=f"127.0.0.1:{self.s.ollama_port}", OLLAMA_MODELS=str(self.home / "models"),
                           OLLAMA_NOHISTORY="1")  # fmt: skip
            self.server = subprocess.Popen(  # noqa: S603
                [str(self.s.ollama), "serve"], env=env, cwd=self.home, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )  # fmt: skip
            for _ in range(150):
                if self.server.poll() is not None:
                    raise BridgeError(502, f"Ollama's server ended at start with code {self.server.returncode}")
                try:
                    with self.local.open(f"{self.base}/api/version", timeout=2):
                        return
                except OSError:
                    time.sleep(0.1)
            raise BridgeError(502, "Ollama's server did not start within 15 seconds")

    def stop(self) -> None:
        super().stop()
        if self.server is not None:
            _stop(self.server)
            self.server = None

    def call(self, path: str, body: Any = None, timeout: float = 30) -> tuple[int, Any]:
        self.start()
        request = urllib.request.Request(  # noqa: S310 - loopback http
            self.base + path,
            data=json.dumps(body if body is not None else {}).encode(),
            headers={"content-type": "application/json"},
            method="POST",
        )
        try:
            with self.local.open(request, timeout=timeout) as answer:
                return answer.status, json.loads(answer.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read() or b"{}")
            except ValueError:
                return exc.code, {}

    def check(self) -> dict[str, Any]:
        if not self.installed():
            return {"signed_in": False, "error": "Ollama is not in this image"}
        try:
            code, me = self.call("/api/me")
        except (OSError, BridgeError) as exc:
            return {"signed_in": False, "error": str(exc)[:200]}
        if code == 200 and isinstance(me, dict) and me.get("name"):
            return {"signed_in": True, "account": str(me["name"])}
        return {"signed_in": False}

    def models(self) -> list[Model]:
        cached = self._catalog
        if not cached or time.monotonic() - cached[0] > 3600:
            names: list[str] = []
            try:  # the public list of cloud models; through the proxy, if there is one
                with urllib.request.urlopen(self.s.ollama_catalog, timeout=20) as answer:  # noqa: S310
                    catalog = json.loads(answer.read())
                names = [str(m["name"]) for m in catalog.get("models", []) if isinstance(m, dict) and m.get("name")]
            except (OSError, ValueError, AttributeError) as exc:
                log(f"bridge: the list of Ollama's cloud models could not be read: {exc}")
                if cached:
                    names = cached[1]
            cached = (time.monotonic(), names)
            if names:
                self._catalog = cached
        return [Model(f"ollama/{n}", self.name) for n in cached[1]]

    def chat(self, slug: str | None, body: dict[str, Any], deadline: float) -> Relay:
        if not slug:
            raise BridgeError(404, "name an Ollama model: ollama/NAME, as GET /v1/models lists them", "model_not_found")
        forward = {**body, "model": cloud_name(slug)}
        with self.lane.turn(deadline, self.label):
            self.start()
            request = urllib.request.Request(  # noqa: S310 - loopback http
                f"{self.base}/v1/chat/completions",
                data=json.dumps(forward).encode(),
                headers={"content-type": "application/json"},
                method="POST",
            )
            try:
                answer = self.local.open(request, timeout=max(1.0, deadline - time.monotonic()))
            except urllib.error.HTTPError as exc:
                if exc.code == 401:
                    self.forget_status()
                    raise not_signed_in(self) from None
                return Relay(exc.code, exc.headers.get("content-type", "application/json"), exc)
            except OSError as exc:
                raise BridgeError(502, f"Ollama's server did not answer: {exc}", "backend_failed") from exc
            return Relay(answer.status, answer.headers.get("content-type", "application/json"), answer)

    def sign_in(self) -> dict[str, Any]:
        with self.lock:
            code, me = self.call("/api/me")
            self.forget_status()
            if code == 200 and isinstance(me, dict) and me.get("name"):
                return {"backend": self.name, "signed_in": True, "account": str(me["name"])}
            url = me.get("signin_url") if isinstance(me, dict) else None
            if not url:
                raise BridgeError(502, f"Ollama gave no sign-in address (status {code})", "sign_in_failed")
            return {"backend": self.name, "url": str(url),
                    "next": "Open the address and sign in to ollama.com; it connects this container's Ollama "
                            "key to your account. No code is needed."}  # fmt: skip

    def sign_out(self) -> dict[str, Any]:
        code, _ = self.call("/api/signout")
        self.forget_status()
        return {"backend": self.name, "signed_in": False, "status": code}


KINDS: dict[str, type[Backend]] = {"codex": Codex, "google": Google, "ollama": Ollama}
