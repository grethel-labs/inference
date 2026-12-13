"""The engine's control API in a container: which models of the model table it offers,
downloads of more with their progress, and what fits in its memory. The gateway of the
same application uses it; nothing else can reach it.

It listens with the engine's certificate on its own port (`INFERENCE_CONTROL_PORT`,
off unless set) and takes only the key given in `INFERENCE_API_KEY`. Every file is
checked against the table's SHA-256 before it is used (`files.fetch`).

    GET    /control/v1/models        the table: downloaded, offered, fits, progress, checks (with
                                     ClamAV's result per file), and `malware_scan`: whether
                                     ClamAV scans, its signatures and their age
    POST   /control/v1/models        {"id": …}: download, check, then offer it; or a GGUF file
                                     of Hugging Face: {"repository", "revision", "file",
                                     "template"[, "id", "accept_template"]}, pinned first
    DELETE /control/v1/models/{id}   offer it no longer and delete its files
    GET    /control/v1/templates     the reviewed chat templates a model can be given
    GET    /control/v1/authority     {"ca_pem": …}: the authority that signs the engine's
                                     certificate, so that a client that pinned the
                                     certificate takes the renewed ones (404 without one)

Every file goes through inference/screen.py: checked before the download by range
requests, downloaded into quarantine, checked whole, and only then put where the
engine reads models. A model of Hugging Face is pinned before anything else: its
commit, size and SHA-256 from the Hub's API, kept in `state/custom.json`.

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
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from inference import admission, artifacts, discovery, files, malware, memory, screen, table, templates
from inference.config import PICKLE, Config, File, Invalid, parse_model, validate_model_settings
from inference.render import ContainerPaths

ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
BODY_MAX = 64 * 1024  # a request names a model; nothing large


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


def custom(paths: ContainerPaths) -> dict[str, dict[str, Any]]:
    """Models added from Hugging Face, as entries of the model table."""
    try:
        found = json.loads((paths.etc / "custom.json").read_text())
        return table.check({"schema": 1, "models": list(found.values())}) if isinstance(found, dict) else {}
    except (OSError, ValueError):
        return {}


def entry_files(entry: dict[str, Any]) -> list[File]:
    return parse_model(table.model(entry), table.SOURCE).files()


class Control:
    def __init__(self, paths: ContainerPaths, models: dict[str, dict[str, Any]], environment: list[str], gpu: bool,
                 fixed: bool, changed: Callable[[], None], scanner: malware.Scanner | None = None,
                 hub_catalog: tuple[discovery.Source, ...] = (), hub_ruleset: Path | None = None, *,
                 backend: str = "cpu", configuration: Callable[[dict[str, Any]], dict[str, Any]] = table.model,
                 budget: int | None = None, unified: bool = False) -> None:  # fmt: skip
        self.paths = paths
        self.environment = environment  # the ids of INFERENCE_MODELS: not removed here
        self.gpu = gpu
        self.fixed = fixed  # a mounted configuration decides
        self.changed = changed
        self.base = set(models)  # the model table's own; the rest came from Hugging Face
        self.table = {**models, **custom(paths)}
        self.screen = screen.Screen(paths.models, scanner)
        self.discovery = discovery.Catalog(hub_catalog, scanner)
        self.hub_ruleset = hub_ruleset
        self.verification: dict[str, Any] = {"state": "idle" if hub_ruleset else "scanner_disabled"}
        self.backend = backend
        self.configuration = configuration
        self.budget = budget
        self.unified = unified
        self.lock = threading.Lock()
        self.downloads: dict[str, dict[str, Any]] = {}
        self.removed: set[str] = set()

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
        held = self.screen.quarantine / target.name
        for found in (held, held.with_name(held.name + ".part")):
            if found.exists():
                return found.stat().st_size
        return 0

    def models(self) -> dict[str, Any]:
        limit = memory_mb()
        if self.budget is not None:
            limit = min(limit, self.budget) if limit is not None else self.budget
        with self.lock:
            offered = set(self.environment) | set(self.added())
            entries = dict(self.table)
            downloads = dict(self.downloads)
        checked = self.screen.results()
        listed = []
        for mid, entry in entries.items():
            needed = entry_files(entry)
            size = sum(f.size for f in needed)
            downloaded = all(self.paths.model_file(f.sha256).exists() and self._have(f) == f.size for f in needed)
            need = entry["needs"]
            try:
                selected = parse_model(self.configuration(entry), table.SOURCE)
                validate_model_settings(selected, self.backend, {}, self.budget)
                problem = None
            except ValueError as exc:
                selected = parse_model(table.model(entry), table.SOURCE)
                problem = str(exc)
            estimate = memory.estimate(selected, self.backend, self.unified, {}, profile=entry.get("memory_profile"))
            estimated = estimate["estimated_total_bytes"]
            memory_needed = max(need["memory_mb"], (estimated + memory.MIB - 1) // memory.MIB) if estimated else need["memory_mb"]
            found: dict[str, Any] = {
                "id": mid, "name": entry["name"], "purpose": entry["purpose"], "license": entry["license"],
                "size_bytes": size, "memory_mb": memory_needed, "gpu": need["gpu"], "context": selected.options["ctx-size"],
                "tools": entry["tools"], "downloaded": downloaded, "offered": mid in offered,
                "fixed": mid in self.environment or self.fixed,
                "fits": problem is None and (limit is None or memory_needed <= limit) and (self.gpu or not need["gpu"]),
                "estimated_memory": estimate, "configuration_error": problem,
                "quantization": selected.quantization or None,
                "embedding_quantization": next((a.quantization for a in selected.active("ple")), None),
                "artifacts": [{"type": a.type, "size_bytes": a.file.size, "sha256": a.file.sha256,
                               "required": a.required, "quantization": a.quantization or None,
                               "checks": checked.get(a.file.sha256)} for a in selected.artifacts if a.enabled],
                "template": entry["template"], "source": f"{entry['repository']}@{entry['revision']} {entry['file']}",
                "custom": mid not in self.base,
            }  # fmt: skip
            result = checked.get(entry["sha256"])
            if result:
                found["checks"] = result
            running = downloads.get(mid)
            if running:
                done = sum(min(self._have(f), f.size) for f in needed)
                found["download"] = {**running, "bytes": done, "total": size}
            listed.append(found)
        refused = {i: d for i, d in downloads.items() if d.get("state") == "failed" and i not in entries}
        scan = self.screen.scanner.describe() if self.screen.scanner else {"enabled": False}
        return {"memory_mb": limit, "gpu": self.gpu, "fixed": self.fixed, "models": listed, "refused": refused,
                "observed_memory": memory.observed(), "malware_scan": scan, "discovery": self.discovery.listed(),
                "discovery_verification": self.verification}  # fmt: skip

    def verify_discovered(self, given: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if self.hub_ruleset is None:
            return 409, {"error": "configure the engine's approved YARA-X rules manifest first"}
        names = given.get("files")
        repository, revision = given.get("repository"), given.get("revision")
        if (not isinstance(repository, str) or not isinstance(revision, str) or not isinstance(names, list)
                or not 1 <= len(names) <= 16 or not all(isinstance(name, str) for name in names)):
            return 400, {"error": "name an approved repository, immutable revision and a list of artifact paths"}
        try:
            manifest = self.discovery.manifest(repository, revision, names)
            scanner = admission.Scanner(admission.Rules.load(self.hub_ruleset))
        except Invalid as exc:
            return 400, {"error": str(exc)}
        except malware.Unavailable as exc:
            return 409, {"error": str(exc)}
        with self.lock:
            if self.verification["state"] == "checking":
                return 409, {"error": "the engine is already checking a discovered artifact manifest"}
            waiting = {"state": "checking", "repository": repository, "revision": revision, "files": names}
            self.verification = waiting
        threading.Thread(target=self._verify_discovered, args=(manifest, scanner, waiting), daemon=True).start()
        return 202, waiting

    def _verify_discovered(self, manifest: list[File], scanner: admission.Scanner, waiting: dict[str, Any]) -> None:
        try:
            checked = admission.Admission(self.paths.models, scanner).verify(manifest)
        except (OSError, RuntimeError) as exc:
            checked = {"artifacts_verified": False, "error": str(exc)[:500]}
        # The registry inventory does not say which artifact roles a runtime requires.
        # Keep these bytes in quarantine pending a compatible, reviewed runtime manifest.
        with self.lock:
            self.verification = {**waiting, **checked, "state": "done", "installable": False}

    def add_from_hub(self, given: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """A GGUF file of Hugging Face: pinned (commit, size, SHA-256) before it is
        downloaded, then the same way as a model of the table.
        """
        if self.fixed:
            return 409, {"error": "a mounted configuration names the models; change it there"}
        repository, path = str(given.get("repository", "")), str(given.get("file", ""))
        revision, template = str(given.get("revision") or "main"), str(given.get("template", ""))
        if not re.fullmatch(r"[\w.-]{1,96}/[\w.-]{1,96}", repository) or ".." in repository:
            return 400, {"error": "repository: OWNER/NAME on Hugging Face"}
        if PICKLE.search(path) or not path.lower().endswith(".gguf"):
            return 400, {"error": f"{path or 'file'}: only GGUF files are used; formats such as .bin, .pt, .pth or "
                                  ".ckpt (pickle) can run code when they are loaded"}  # fmt: skip
        if ".." in path.split("/") or path.startswith("/") or not re.fullmatch(r"[\w./+-]{1,255}", path):
            return 400, {"error": "file: the path of the file in the repository"}
        if template not in templates.index():
            return 400, {"error": f"template: one of the reviewed templates ({', '.join(sorted(templates.index()))}); "
                                  "the template inside a file is never used"}  # fmt: skip
        accepted = given.get("accept_template") or []
        if not isinstance(accepted, list) or not all(re.fullmatch(r"[0-9a-f]{64}", str(a)) for a in accepted):
            return 400, {"error": "accept_template: SHA-256 sums of shipped templates whose findings were looked at"}
        mid = str(given.get("id") or re.sub(r"[^a-z0-9._-]+", "-", path.rsplit("/", 1)[-1].lower().removesuffix(".gguf")))
        mid = mid.strip("-._")[:64]
        if not ID.fullmatch(mid) or mid in self.table:
            return 409 if mid in self.table else 400, {"error": f"the id {mid!r} is taken or not valid"}
        try:
            commit = screen.hub_commit(repository, revision)
            found = screen.hub_file(repository, commit, path)
        except RuntimeError as exc:
            return 404, {"error": str(exc)}
        sha, size = str(found["lfs"].get("oid", "")), found["lfs"].get("size")
        if not re.fullmatch(r"[0-9a-f]{64}", sha) or not isinstance(size, int) or size <= 0:
            return 502, {"error": "Hugging Face gave no SHA-256 and size for the file"}
        entry: dict[str, Any] = {
            "id": mid, "name": f"{repository} {path}", "purpose": "chat", "repository": repository,
            "revision": commit, "file": path, "size": size, "sha256": sha, "license": "see the repository",
            "context": given.get("context", 4096), "context_max": given.get("context_max", 4096),
            "tools": False, "template": template,
            "needs": {"memory_mb": size * 6 // 5 // 2**20 + 512, "gpu": False},
            "checked": time.strftime("%Y-%m-%d", time.gmtime()), "note": "added on the management page",
            **({"accept_template": accepted} if accepted else {}),
            **{key: given[key] for key in ("artifacts", "embedding_table", "tensor_placement", "quantization", "options")
               if key in given},
        }  # fmt: skip
        try:
            table.check({"schema": 1, "models": [entry]})
            selected = parse_model(table.model(entry), table.SOURCE)
            validate_model_settings(selected, self.backend, {}, self.budget)
            entry["needs"]["memory_mb"] = sum(f.size for f in selected.files()) * 6 // 5 // memory.MIB + 512
        except ValueError as exc:
            return 400, {"error": str(exc)}
        with self.lock:
            if mid in self.table or self.downloads.get(mid, {}).get("state") == "downloading":
                return 409, {"error": f"the id {mid!r} is taken"}
            self.downloads[mid] = {"state": "downloading", "pinned": {"revision": commit, "sha256": sha, "size": size},
                                   "hugging_face_scan": screen.hub_scan(found)}  # fmt: skip
        threading.Thread(target=self._download, args=(mid, entry), daemon=True).start()
        return 202, {"id": mid, "state": "downloading", "pinned": {"revision": commit, "sha256": sha, "size": size}}

    def templates(self) -> dict[str, Any]:
        return {"templates": [{"name": k, "for": v.get("for", ""), "source": v.get("source", "")}
                              for k, v in sorted(templates.index().items())]}  # fmt: skip

    def add(self, mid: str) -> tuple[int, dict[str, Any]]:
        if self.fixed:
            return 409, {"error": "a mounted configuration names the models; change it there"}
        if mid not in self.table:
            return 404, {"error": f"the model table has no {mid!r}; it has: {', '.join(sorted(self.table))}"}
        with self.lock:
            if self.downloads.get(mid, {}).get("state") == "downloading":
                return 202, {"id": mid, "state": "downloading"}
            self.downloads[mid] = {"state": "downloading"}
        threading.Thread(target=self._download, args=(mid, self.table[mid]), daemon=True).start()
        return 202, {"id": mid, "state": "downloading"}

    def _download(self, mid: str, entry: dict[str, Any]) -> None:
        try:
            model = parse_model(self.configuration(entry), table.SOURCE)
            validate_model_settings(model, self.backend, {}, self.budget)
            estimate = memory.estimate(model, self.backend, self.unified, {}, profile=entry.get("memory_profile"))
            if self.budget is not None and (estimate["estimated_total_bytes"] or sum(f.size for f in model.files())) > self.budget * memory.MIB:
                raise RuntimeError(f"{mid} exceeds the {self.budget} MiB memory budget")
            artifacts.admit(model, self.paths, self.screen)
            with self.lock:
                if mid not in self.table:  # from Hugging Face: kept with its pins
                    kept = {k: v for k, v in custom(self.paths).items()}
                    kept[mid] = entry
                    files.write(self.paths.etc / "custom.json", json.dumps(kept, indent=1) + "\n", 0o600)
                    self.table[mid] = entry
                ids = self.added()
                if mid not in ids and mid not in self.environment:
                    self._save([*ids, mid])
                self.downloads[mid] = {"state": "done"}
            files.say(f"{mid} was downloaded and checked; the engine restarts to offer it")
            self.changed()
        except (OSError, RuntimeError, ValueError) as exc:
            with self.lock:
                self.downloads[mid] = {**self.downloads.get(mid, {}), "state": "failed", "error": str(exc)[:500]}
            files.say(f"downloading {mid} failed: {exc}")

    def remove(self, mid: str) -> tuple[int, dict[str, Any]]:
        if self.fixed or mid in self.environment:
            return 409, {"error": f"{mid} is set by the configuration (INFERENCE_MODELS); change it there"}
        with self.lock:
            if any(d.get("state") == "downloading" for d in self.downloads.values()):
                return 409, {"error": "wait until the active model downloads finish"}
            ids = self.added()
            if mid not in ids:
                return 404, {"error": f"{mid} was not added here"}
            self._save([i for i in ids if i != mid])
            if mid in custom(self.paths):
                kept = {k: v for k, v in custom(self.paths).items() if k != mid}
                files.write(self.paths.etc / "custom.json", json.dumps(kept, indent=1) + "\n", 0o600)
            self.removed.update(f.sha256 for f in entry_files(self.table[mid]))
            self.downloads.pop(mid, None)
            if mid not in self.base:
                del self.table[mid]
        self.changed()
        return 200, {"id": mid, "offered": False}


    def remove_unused(self, running: Config) -> None:
        """Delete files only after the router has confirmed its replacement configuration."""
        with self.lock:
            if any(d.get("state") == "downloading" for d in self.downloads.values()):
                return
            wanted = {f.sha256 for model in running.models for f in model.files()}
            wanted.update(f.sha256 for mid in self.added() for f in entry_files(self.table[mid]))
            for checksum in self.removed - wanted:
                target = self.paths.model_file(checksum)
                for path in (target, target.with_name(target.name + ".verified")):
                    path.unlink(missing_ok=True)
            self.removed.intersection_update(wanted)


class Handler(BaseHTTPRequestHandler):
    server: ControlServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class's name
        pass

    body_read = False  # whether the request's body was taken off the connection

    def parse_request(self) -> bool:
        self.body_read = False  # a connection serves several requests
        return super().parse_request()

    def _body_left(self) -> bool:
        """Whether the request came with a body that is still on the connection. Such a
        connection is closed after the answer: what is left would otherwise be read as the
        next request."""
        if self.body_read:
            return False
        return "transfer-encoding" in self.headers or self.headers.get("content-length", "0").strip() not in ("", "0")

    def _send(self, status: int, body: Any) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        if self._body_left():
            self.send_header("connection", "close")  # also sets close_connection
        self.end_headers()
        self.wfile.write(data)

    def _allowed(self) -> bool:
        given = self.headers.get("authorization", "").removeprefix("Bearer ").encode()
        if hmac.compare_digest(given, self.server.key.encode()):
            return True
        if any([hmac.compare_digest(given, value.encode()) for value in self.server.more()]):  # noqa: C419 - all compared
            return True
        self._send(401, {"error": "a valid key is needed: Authorization: Bearer KEY, with the key of INFERENCE_API_KEY"})
        return False

    def do_GET(self) -> None:  # noqa: N802 - the base class's name
        if not self._allowed():
            return
        if self.path == "/control/v1/models":
            self._send(200, self.server.control.models())
        elif self.path == "/control/v1/templates":
            self._send(200, self.server.control.templates())
        elif self.path == "/control/v1/authority":
            self._send(*self.server.named_authority())
        else:
            self._send(404, {"error": "no such endpoint"})

    def do_POST(self) -> None:  # noqa: N802
        # The body is read first, so that a refusal reaches the client before the
        # connection closes; its size is bounded before anything is read.
        given_size = self.headers.get("content-length") or "0"
        if "transfer-encoding" in self.headers or not given_size.isdigit() or int(given_size) > BODY_MAX:
            self._send(413 if given_size.isdigit() and int(given_size) > BODY_MAX else 400,
                       {"error": f"content-length: the size of a JSON body of at most {BODY_MAX} bytes, not in chunks"})
            return
        size = int(given_size)
        raw = self.rfile.read(size) if size else b""
        self.body_read = True
        if not self._allowed():
            return
        try:
            given = json.loads(raw or b"{}")
        except ValueError:
            given = {}
        if not isinstance(given, dict):
            given = {}
        if self.path == "/control/v1/admission":
            self._send(*self.server.control.verify_discovered(given))
            return
        if self.path != "/control/v1/models":
            self._send(404, {"error": "no such endpoint"})
            return
        mid = str(given.get("id", ""))
        if isinstance(given, dict) and given.get("repository"):
            self._send(*self.server.control.add_from_hub(given))
            return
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

    def __init__(self, address: tuple[str, int], control: Control, key: str, cert: Path, key_file: Path,
                 more: Callable[[], list[str]] = list, authority: Path | None = None) -> None:  # fmt: skip
        super().__init__(address, Handler)
        self.control = control
        self.key = key
        self.more = more  # further keys that may manage models, read at each request
        self.authority = authority  # the certificate of the authority that signs `cert`, if there is one
        self.context = self._context(cert, key_file)

    @staticmethod
    def _context(cert: Path, key_file: Path) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(str(cert), str(key_file))
        return context

    def get_request(self) -> tuple[ssl.SSLSocket, Any]:
        """Each connection is wrapped with the context of the moment, so that a renewed
        certificate applies to new connections. The handshake runs in the connection's
        own thread, at its first read."""
        plain, address = self.socket.accept()
        try:
            return self.context.wrap_socket(plain, server_side=True, do_handshake_on_connect=False), address
        except OSError:
            plain.close()
            raise

    def named_authority(self) -> tuple[int, dict[str, str]]:
        """The authority's certificate, for a client that pinned the engine's certificate:
        it takes renewed ones that this authority signed."""
        try:
            ca_pem = self.authority.read_text() if self.authority else ""
        except OSError:
            ca_pem = ""
        if "-----BEGIN CERTIFICATE-----" not in ca_pem:
            return 404, {"error": "this engine's certificate has no authority of its own here"}
        return 200, {"ca_pem": ca_pem}

    def server_close(self) -> None:
        self.control.discovery.stop()
        super().server_close()

    def renew(self, cert: Path, key_file: Path) -> None:
        """Take a renewed certificate for new connections; those already open keep theirs.
        A pair that does not load raises before anything is replaced."""
        self.context = self._context(cert, key_file)


def start(server: ControlServer) -> threading.Thread:
    server.control.discovery.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="control")
    thread.start()
    files.say(f"control API on port {server.server_address[1]} (pid {os.getpid()})")
    return thread
