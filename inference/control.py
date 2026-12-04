"""The engine's control API in a container: which models of the model table it offers,
downloads of more with their progress, and what fits in its memory. The gateway of the
same application uses it; nothing else can reach it.

It listens with the engine's certificate on its own port (`INFERENCE_CONTROL_PORT`,
off unless set) and takes only the key given in `INFERENCE_API_KEY`. Every file is
checked against the table's SHA-256 before it is used (`files.fetch`).

    GET    /control/v1/models        the table: downloaded, offered, fits, progress
    POST   /control/v1/models        {"id": …}: download, then offer it
    DELETE /control/v1/models/{id}   offer it no longer and delete its files

Models added here are kept in `state/added.json` and offered next to those of
`INFERENCE_MODELS`; the engine restarts to offer them (the loaded model is unloaded).
With a mounted configuration file the list is the file's and cannot be changed here.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import ssl
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from inference import files, table
from inference.config import File
from inference.render import ContainerPaths

ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


def memory_mb(cgroup: Path = Path("/sys/fs/cgroup/memory.max"), meminfo: Path = Path("/proc/meminfo")) -> int | None:
    """The memory this container may use: its limit, or the machine's when it has none."""
    found: list[int] = []
    try:
        limit = cgroup.read_text().strip()
        if limit.isdigit():
            found.append(int(limit) // 2**20)
    except OSError:
        pass
    try:
        total = re.search(r"^MemTotal:\s+(\d+) kB", meminfo.read_text(), re.M)
        if total:
            found.append(int(total.group(1)) // 1024)
    except OSError:
        pass
    return min(found) if found else None


def entry_files(entry: dict[str, Any]) -> list[File]:
    model = table.model(entry)
    found = [File(**model["model"])]
    if "draft" in model:
        found.append(File(**model["draft"]))
    return found


class Control:
    def __init__(self, paths: ContainerPaths, models: dict[str, dict[str, Any]], environment: list[str], gpu: bool,
                 fixed: bool, changed: Callable[[], None]) -> None:  # fmt: skip
        self.paths = paths
        self.environment = environment  # the ids of INFERENCE_MODELS: not removed here
        self.gpu = gpu
        self.fixed = fixed  # a mounted configuration decides
        self.changed = changed
        self.table = models
        self.lock = threading.Lock()
        self.downloads: dict[str, dict[str, Any]] = {}

    @property
    def added_file(self) -> Path:
        return self.paths.etc / "added.json"

    def added(self) -> list[str]:
        try:
            found = json.loads(self.added_file.read_text())
        except (OSError, ValueError):
            return []
        return [i for i in found if isinstance(i, str) and i in self.table] if isinstance(found, list) else []

    def _save(self, ids: list[str]) -> None:
        files.write(self.added_file, json.dumps(ids) + "\n", 0o600)

    def _have(self, file: File) -> int:
        target = self.paths.model_file(file.sha256)
        if target.exists():
            return target.stat().st_size
        part = target.with_name(target.name + ".part")
        return part.stat().st_size if part.exists() else 0

    def models(self) -> dict[str, Any]:
        memory = memory_mb()
        offered = set(self.environment) | set(self.added())
        listed = []
        for mid, entry in self.table.items():
            needed = entry_files(entry)
            size = sum(f.size for f in needed)
            downloaded = all(self.paths.model_file(f.sha256).exists() and self._have(f) == f.size for f in needed)
            need = entry["needs"]
            found: dict[str, Any] = {
                "id": mid, "name": entry["name"], "purpose": entry["purpose"], "license": entry["license"],
                "size_bytes": size, "memory_mb": need["memory_mb"], "gpu": need["gpu"], "context": entry["context"],
                "tools": entry["tools"], "downloaded": downloaded, "offered": mid in offered,
                "fixed": mid in self.environment or self.fixed,
                "fits": (memory is None or need["memory_mb"] <= memory) and (self.gpu or not need["gpu"]),
            }  # fmt: skip
            with self.lock:
                running = self.downloads.get(mid)
                if running:
                    done = sum(min(self._have(f), f.size) for f in needed)
                    found["download"] = {**running, "bytes": done, "total": size}
            listed.append(found)
        return {"memory_mb": memory, "gpu": self.gpu, "fixed": self.fixed, "models": listed}

    def add(self, mid: str) -> tuple[int, dict[str, Any]]:
        if self.fixed:
            return 409, {"error": "a mounted configuration names the models; change it there"}
        if mid not in self.table:
            return 404, {"error": f"the model table has no {mid!r}; it has: {', '.join(sorted(self.table))}"}
        with self.lock:
            if self.downloads.get(mid, {}).get("state") == "downloading":
                return 202, {"id": mid, "state": "downloading"}
            self.downloads[mid] = {"state": "downloading"}
        threading.Thread(target=self._download, args=(mid,), daemon=True).start()
        return 202, {"id": mid, "state": "downloading"}

    def _download(self, mid: str) -> None:
        try:
            for file in entry_files(self.table[mid]):
                files.fetch(file, self.paths.model_file(file.sha256))
            with self.lock:
                ids = self.added()
                if mid not in ids and mid not in self.environment:
                    self._save([*ids, mid])
                self.downloads[mid] = {"state": "done"}
            files.say(f"{mid} was downloaded and checked; the engine restarts to offer it")
            self.changed()
        except (OSError, RuntimeError, ValueError) as exc:
            with self.lock:
                self.downloads[mid] = {"state": "failed", "error": str(exc)[:300]}
            files.say(f"downloading {mid} failed: {exc}")

    def remove(self, mid: str) -> tuple[int, dict[str, Any]]:
        if self.fixed or mid in self.environment:
            return 409, {"error": f"{mid} is set by the configuration (INFERENCE_MODELS); change it there"}
        with self.lock:
            ids = self.added()
            if mid not in ids:
                return 404, {"error": f"{mid} was not added here"}
            self._save([i for i in ids if i != mid])
            still = {f.sha256 for i in [*self.environment, *ids] if i != mid for f in entry_files(self.table[i])}
            for file in entry_files(self.table[mid]):
                if file.sha256 not in still:
                    target = self.paths.model_file(file.sha256)
                    for path in (target, target.with_name(target.name + ".verified")):
                        path.unlink(missing_ok=True)
            self.downloads.pop(mid, None)
        self.changed()
        return 200, {"id": mid, "offered": False}


class Handler(BaseHTTPRequestHandler):
    server: ControlServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class's name
        pass

    def _send(self, status: int, body: Any) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _allowed(self) -> bool:
        given = self.headers.get("authorization", "").removeprefix("Bearer ").encode()
        if hmac.compare_digest(given, self.server.key.encode()):
            return True
        self._send(401, {"error": "a valid key is needed"})
        return False

    def do_GET(self) -> None:  # noqa: N802 - the base class's name
        if not self._allowed():
            return
        if self.path == "/control/v1/models":
            self._send(200, self.server.control.models())
        else:
            self._send(404, {"error": "no such endpoint"})

    def do_POST(self) -> None:  # noqa: N802
        size = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(min(size, 4096)) if size else b""
        if not self._allowed():
            return
        if self.path != "/control/v1/models":
            self._send(404, {"error": "no such endpoint"})
            return
        try:
            mid = str(json.loads(raw or b"{}").get("id", ""))
        except (ValueError, AttributeError):
            mid = ""
        if not ID.fullmatch(mid):
            self._send(400, {"error": "name a model of the table: {\"id\": …}"})
            return
        self._send(*self.server.control.add(mid))

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._allowed():
            return
        found = re.fullmatch(r"/control/v1/models/([a-z0-9][a-z0-9._-]{0,63})", self.path)
        if found is None:
            self._send(404, {"error": "no such endpoint"})
            return
        self._send(*self.server.control.remove(found.group(1)))


class ControlServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], control: Control, key: str, cert: Path, key_file: Path) -> None:
        super().__init__(address, Handler)
        self.control = control
        self.key = key
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(str(cert), str(key_file))
        self.socket = context.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)

    def renew(self, cert: Path, key_file: Path) -> None:
        """Take a renewed certificate for new connections."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(str(cert), str(key_file))
        self.socket.context = context  # type: ignore[attr-defined]


def start(server: ControlServer) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="control")
    thread.start()
    files.say(f"control API on port {server.server_address[1]} (pid {os.getpid()})")
    return thread
