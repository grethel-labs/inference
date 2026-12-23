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
                                     "template"[, "id", "accept_template"]}, pinned first;
                                     or a full table entry {"entry": {…}}: every pin compared
                                     with the Hub, downloaded and checked, kept, not offered
                                     and nothing restarted (`state/held.json`)
    POST   /control/v1/active        {"id", "profile"}: llama-server restarts with only that
                                     model and profile (fast, long); the old model is unloaded
                                     first; kept in `state/active.json`
    DELETE /control/v1/models/{id}   offer it no longer and delete its files (not the active one)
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

import hashlib
import hmac
import json
import os
import re
import shutil
import ssl
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from inference import admission, artifacts, discovery, files, gguf, malware, memory, profiles, screen, table, templates
from inference.config import PICKLE, Config, File, Invalid, Model, parse_model, validate_model_settings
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


def _read_list(path: Path) -> list[str]:
    try:
        found = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    return [i for i in found if isinstance(i, str)] if isinstance(found, list) else []


def read_added(paths: ContainerPaths) -> list[str]:
    """Models added here with `{"id": …}` or from Hugging Face, offered beside the first."""
    return _read_list(paths.etc / "added.json")


def read_active(paths: ContainerPaths) -> dict[str, str] | None:
    """The model and profile chosen through `POST /control/v1/active`, if any."""
    try:
        found = json.loads((paths.etc / "active.json").read_text())
    except (OSError, ValueError):
        return None
    if isinstance(found, dict) and isinstance(found.get("id"), str) and found.get("profile") in profiles.NAMES:
        return {"id": found["id"], "profile": found["profile"]}
    return None


def write_active(paths: ContainerPaths, chosen: dict[str, str] | None) -> None:
    if chosen is None:
        (paths.etc / "active.json").unlink(missing_ok=True)
    else:
        files.write(paths.etc / "active.json", json.dumps(chosen) + "\n", 0o600)


UNSIGNED = ("checked", "needs", "note")  # what the engine fills in itself: not in the digest


def entry_digest(entry: dict[str, Any]) -> str:
    """SHA-256 of an entry without checked, needs and note: JSON with sorted keys, the
    separators "," and ":", UTF-8 (not escaped). OpsTend computes it over the entry it would
    post and compares it with `active.entry_sha256`.
    """
    kept = {k: v for k, v in entry.items() if k not in UNSIGNED}
    return hashlib.sha256(json.dumps(kept, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def read_running(paths: ContainerPaths) -> dict[str, str]:
    """The digest of the entry each running model was started with (in memory: llama-server
    starts again with the container).
    """
    try:
        found = json.loads((paths.run / "running.json").read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in found.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(found, dict) else {}


def write_running(paths: ContainerPaths, digests: dict[str, str]) -> None:
    paths.run.mkdir(parents=True, exist_ok=True)
    files.write(paths.run / "running.json", json.dumps(digests, sort_keys=True) + "\n", 0o644)


def read_held(paths: ContainerPaths) -> list[str]:
    """Models whose files stay although they are not offered: downloaded for a switch, or
    the one before the active model, until they are deleted.
    """
    return _read_list(paths.etc / "held.json")


def write_held(paths: ContainerPaths, ids: list[str]) -> None:
    files.write(paths.etc / "held.json", json.dumps(sorted(set(ids))) + "\n", 0o600)


def pinned_files(entry: dict[str, Any]) -> list[tuple[str, str, str, str, int]]:
    """(repository, revision, path, sha256, size) of every file an entry names."""
    found = [(entry["repository"], entry["revision"], entry["file"], entry["sha256"], entry["size"])]
    if "draft" in entry:
        draft = entry["draft"]
        found.append((entry["repository"], entry["revision"], draft["file"], draft["sha256"], draft["size"]))
    for part in entry.get("artifacts", []):
        found.append((part.get("repository", entry["repository"]), part.get("revision", entry["revision"]),
                      part["file"], part["sha256"], part["size"]))  # fmt: skip
    return found


class Control:
    def __init__(self, paths: ContainerPaths, models: dict[str, dict[str, Any]], environment: list[str], gpu: bool,
                 fixed: bool, changed: Callable[[], None], scanner: malware.Scanner | None = None,
                 hub_catalog: tuple[discovery.Source, ...] = (), hub_ruleset: Path | None = None, *,
                 backend: str = "cpu", configuration: Callable[[dict[str, Any]], dict[str, Any]] = table.model,
                 budget: int | None = None, unified: bool = False,
                 profiled: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
                 switch: Callable[[str, str], tuple[int, dict[str, Any]]] | None = None,
                 trial: bool = False) -> None:  # fmt: skip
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
        # The model of a profile, as the configuration takes it; the switch is done by process 1.
        self.profiled = profiled or (lambda entry, name: profiles.apply(table.model(entry), entry, name))
        self.switch = switch
        self.switching = False
        self.trial = trial  # INFERENCE_TRIAL: reads only; no downloads, no changes
        self.headers: dict[str, gguf.Header] = {}  # by SHA-256: read once, locally or by ranges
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

    def header(self, file: File, remote: bool = False) -> gguf.Header | None:
        """A model file's GGUF header: from the disk, or (`remote`) by range requests."""
        if file.sha256 in self.headers:
            return self.headers[file.sha256]
        found = None
        try:
            path = self.paths.model_file(file.sha256)
            if path.exists():
                with path.open("rb") as fh:
                    found = gguf.parse(gguf.file_prefix(fh))
            elif remote:
                found = gguf.parse(screen.remote_prefix(file.url, file.size)[0])
        except (OSError, RuntimeError, ValueError, gguf.Incomplete):
            return None
        if found is not None:
            self.headers[file.sha256] = found
        return found

    def need(self, entry: dict[str, Any], profile: str | None = None, remote: bool = False) -> tuple[int, int]:
        """Bytes the model needs loaded, in all and without what stays mapped and is read
        lazily (page cache the host can take back): the engine's estimate, else its files
        and a fifth more.
        """
        selected = parse_model(self.profiled(entry, profile) if profile else self.configuration(entry), table.SOURCE)
        validate_model_settings(selected, self.backend, {}, self.budget)
        primary = [selected.model, *(a.file for a in selected.active("shard"))]
        headers = {f: h for f in primary if (h := self.header(f, remote)) is not None}
        estimate = memory.estimate(selected, self.backend, self.unified, {}, headers if len(headers) == len(primary) else None,
                                   profile=entry.get("memory_profile"))  # fmt: skip
        found = estimate["estimated_total_bytes"] or sum(f.size for f in selected.files()) * 6 // 5 + 512 * memory.MIB
        found = max(found, entry["needs"]["memory_mb"] * memory.MIB)
        return found, found - estimate["lazy_embedding_bytes"]

    def freed(self) -> int:
        """What unloading the active model gives back (an estimate)."""
        chosen = read_active(self.paths)
        mid = chosen["id"] if chosen else (self.environment[0] if self.environment else None)
        if mid is None or mid not in self.table:
            return 0
        try:
            return self.need(self.table[mid], chosen["profile"] if chosen else None)[1]
        except ValueError:
            return 0

    def active(self, entries: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        """The chosen model and profile, the digest of the entry it runs with and whether the
        stored entry differs from that (new options take effect at the next /active).
        """
        chosen = read_active(self.paths)
        if chosen is None:
            return None
        running = read_running(self.paths).get(chosen["id"])
        stored = entries.get(chosen["id"])
        changed = running is None or stored is None or entry_digest(stored) != running
        return {**chosen, "entry_sha256": running, "entry_changed": changed}

    def checked(self, entry: dict[str, Any], offered: bool) -> Model:
        """The model as it would run. An offered one takes the engine's settings
        (INFERENCE_CONTEXT); one that is only held runs in a profile once it is made
        active, so the first profile that the engine takes decides.
        """
        if offered:
            model = parse_model(self.configuration(entry), table.SOURCE)
            validate_model_settings(model, self.backend, {}, self.budget)
            return model
        problems = []
        for name in profiles.resolve(entry):
            try:
                model = parse_model(self.profiled(entry, name), table.SOURCE)
                validate_model_settings(model, self.backend, {}, self.budget)
                return model
            except ValueError as exc:
                problems.append(f"{name}: {exc}")
        raise Invalid("; ".join(problems) or f"{entry['id']}: no profile")

    def profile_fits(self, entry: dict[str, Any], freed: int | None = None,
                     remote: bool = False) -> dict[str, dict[str, Any]]:  # fmt: skip
        """Per profile: its context, whether it drafts, the memory it needs and whether that fits."""
        freed = self.freed() if freed is None else freed
        available = profiles.mem_available()
        found = {}
        for name, profile in profiles.resolve(entry).items():
            try:
                need, resident = self.need(entry, name, remote)
                problem = profiles.fit(need, self.budget, False, None, 0) or profiles.fit(
                    resident, None, self.unified, available, freed)
            except ValueError as exc:
                need, problem = 0, str(exc)
            if problem is None and entry["needs"]["gpu"] and not self.gpu:
                problem = "needs a GPU"
            found[name] = {**profile, "memory_mb": -(-need // memory.MIB), "fits": problem is None,
                           **({"problem": problem} if problem else {})}  # fmt: skip
        return found

    def models(self) -> dict[str, Any]:
        limit = memory_mb()
        if self.budget is not None:
            limit = min(limit, self.budget) if limit is not None else self.budget
        with self.lock:
            offered = set(self.environment) | set(self.added())
            entries = dict(self.table)
            downloads = dict(self.downloads)
        checked = self.screen.results()
        freed = self.freed()
        listed = []
        for mid, entry in entries.items():
            needed = entry_files(entry)
            size = sum(f.size for f in needed)
            downloaded = all(self.paths.model_file(f.sha256).exists() and self._have(f) == f.size for f in needed)
            need = entry["needs"]
            try:
                selected = self.checked(entry, mid in offered)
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
                "custom": mid not in self.base, "profiles": self.profile_fits(entry, freed),
                "entry_sha256": entry_digest(entry),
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
                "active": self.active(entries), "trial": self.trial,
                "observed_memory": memory.observed(), "malware_scan": scan, "discovery": self.discovery.listed(self.verification),
                "discovery_verification": self.verification}  # fmt: skip

    def refresh_discovery(self) -> tuple[int, dict[str, Any]]:
        """Read the approved registries now (each at most every 30 seconds), in the background."""
        if not self.discovery.approved:
            return 409, {"error": "no repository is approved: set INFERENCE_HUB_CATALOG"}
        threading.Thread(target=self.discovery.refresh, kwargs={"force": True}, daemon=True).start()
        return 202, {"state": "refreshing", "sources": len(self.discovery.approved)}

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

    def add_entry(self, given: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """A full table entry (OpsTend's live table): every pin compared with the Hub's
        API, room on disk and in memory checked, then downloaded and checked like any
        model. Kept, not offered; nothing restarts.
        """
        if self.fixed:
            return 409, {"error": "a mounted configuration names the models; change it there"}
        entry = given.get("entry")
        if not isinstance(entry, dict):
            return 400, {"error": "entry: a model table entry"}
        entry = {**entry}
        entry.setdefault("checked", {"download": time.strftime("%Y-%m-%d", time.gmtime()),
                                     "note": "added through the control API"})  # fmt: skip
        entry.setdefault("needs", {"memory_mb": 0, "gpu": False})
        try:
            table.check({"schema": 1, "models": [entry]})
        except ValueError as exc:
            return 400, {"error": str(exc)}
        mid = entry["id"]
        pins = pinned_files(entry)
        if any(not re.fullmatch(r"[0-9a-f]{40}", revision) for _, revision, *_ in pins):
            return 400, {"error": "revision: the full commit of every file (40 hexadecimal digits), not a branch or tag"}
        with self.lock:
            known = self.table.get(mid)
            if known is not None and pinned_files(known) != pins:
                return 409, {"error": f"the id {mid!r} names other files here"}
            if self.downloads.get(mid, {}).get("state") == "downloading":
                return 202, {"id": mid, "state": "downloading", **self.downloads[mid]}
            update = known is not None and entry_digest(known) != entry_digest(entry)
        if update and known is not None and all(self.paths.model_file(f.sha256).exists() and self._have(f) == f.size
                          for f in entry_files(known)):  # fmt: skip
            return self.update_entry(mid, entry)
        scans = {}
        for repository, revision, path, sha, size in pins:
            try:
                if screen.hub_commit(repository, revision) != revision:
                    return 409, {"error": f"{repository}@{revision} is not that commit on the Hub"}
                found = screen.hub_file(repository, revision, path)
            except RuntimeError as exc:
                return 404, {"error": str(exc)}
            lfs = found.get("lfs") or {}
            if lfs.get("oid") != sha or lfs.get("size") != size:
                return 409, {"error": f"{path}: the Hub has size {lfs.get('size')} and SHA-256 {lfs.get('oid')} at "
                                      f"{revision}, the entry {size} and {sha}"}  # fmt: skip
            scans[path] = screen.hub_scan(found)
        try:
            needed = entry_files(entry)
        except ValueError as exc:
            return 400, {"error": str(exc)}
        missing = sum(f.size - min(self._have(f), f.size) for f in needed if not self.paths.model_file(f.sha256).exists())
        self.paths.models.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(self.paths.models).free
        if missing * 105 // 100 > free:
            return 507, {"error": f"the models volume has {free // memory.MIB} MiB free; the new files need "
                                  f"{-(-missing // memory.MIB)} MiB and 5 % more"}  # fmt: skip
        fits = self.profile_fits(entry, remote=True)
        if not any(p["fits"] for p in fits.values()):
            reasons = "; ".join(f"{name}: {p.get('problem')}" for name, p in fits.items())
            return 422, {"error": f"{mid} fits the memory in no profile ({reasons})", "profiles": fits}
        if entry["needs"]["memory_mb"] == 0:
            entry["needs"]["memory_mb"] = min(p["memory_mb"] for p in fits.values() if p["fits"])
        pinned = {"revision": entry["revision"], "sha256": entry["sha256"], "size": entry["size"]}
        with self.lock:
            if self.downloads.get(mid, {}).get("state") == "downloading":
                return 202, {"id": mid, "state": "downloading", "pinned": pinned}
            self.downloads[mid] = {"state": "downloading", "pinned": pinned, "hugging_face_scan": scans}
        threading.Thread(target=self._download, args=(mid, entry), kwargs={"offer": False}, daemon=True).start()
        return 202, {"id": mid, "state": "downloading", "pinned": pinned}

    def update_entry(self, mid: str, entry: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Other options, profiles or template for files that are here: the entry is
        replaced and nothing is downloaded or restarted; the next /active loads it.
        """
        try:
            for name in profiles.resolve(entry):
                validate_model_settings(parse_model(self.profiled(entry, name), table.SOURCE), self.backend, {}, self.budget)
        except ValueError as exc:
            return 400, {"error": str(exc)}
        fits = self.profile_fits(entry)
        if not any(p["fits"] for p in fits.values()):
            reasons = "; ".join(f"{name}: {p.get('problem')}" for name, p in fits.items())
            return 422, {"error": f"{mid} fits the memory in no profile ({reasons})", "profiles": fits}
        if entry["needs"]["memory_mb"] == 0:
            entry["needs"]["memory_mb"] = min(p["memory_mb"] for p in fits.values() if p["fits"])
        with self.lock:
            kept = custom(self.paths)
            kept[mid] = entry
            files.write(self.paths.etc / "custom.json", json.dumps(kept, indent=1) + "\n", 0o600)
            self.table[mid] = entry
        files.say(f"{mid}: its entry was replaced; it takes effect when the model is made active again")
        return 200, {"id": mid, "state": "updated", "entry_sha256": entry_digest(entry)}

    def activate(self, given: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Checks that need nothing unloaded, then the switch by process 1."""
        mid, name = given.get("id"), given.get("profile")
        if self.fixed or self.switch is None:
            return 409, {"error": "a mounted configuration names the models; change it there"}
        if not isinstance(mid, str) or not ID.fullmatch(mid) or not isinstance(name, str):
            return 400, {"error": "name a model and a profile: {\"id\": …, \"profile\": \"fast\" or \"long\"}"}
        with self.lock:
            entry = self.table.get(mid)
            downloading = self.downloads.get(mid, {}).get("state") == "downloading"
        if entry is None:
            return 404, {"error": f"no model {mid!r} here; add its entry first"}
        known = profiles.resolve(entry)
        if name not in known:
            return 400, {"error": f"{mid} has no profile {name!r}; it has {', '.join(known)}"}
        fit = self.profile_fits(entry)[name]
        if not fit["fits"]:
            return 422, {"error": f"{mid} ({name}): {fit.get('problem')}", "stage": "fit"}
        needed = entry_files(entry)
        if downloading or not all(self.paths.model_file(f.sha256).exists() and self._have(f) == f.size for f in needed):
            return 409, {"error": f"{mid} is not downloaded and checked yet"}
        with self.lock:
            if self.switching:
                return 409, {"error": "a switch is running"}
            self.switching = True
        try:
            return self.switch(mid, name)
        finally:
            with self.lock:
                self.switching = False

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

    def _download(self, mid: str, entry: dict[str, Any], offer: bool = True) -> None:
        try:
            model = self.checked(entry, offer)
            estimate = memory.estimate(model, self.backend, self.unified, {}, profile=entry.get("memory_profile"))
            if self.budget is not None and (estimate["estimated_total_bytes"] or sum(f.size for f in model.files())) > self.budget * memory.MIB:
                raise RuntimeError(f"{mid} exceeds the {self.budget} MiB memory budget")
            artifacts.admit(model, self.paths, self.screen)
            with self.lock:
                if mid not in self.table:  # from Hugging Face or OpsTend: kept with its pins
                    kept = {k: v for k, v in custom(self.paths).items()}
                    kept[mid] = entry
                    files.write(self.paths.etc / "custom.json", json.dumps(kept, indent=1) + "\n", 0o600)
                    self.table[mid] = entry
                self.downloads[mid] = {"state": "done"}
                if not offer:
                    chosen = read_active(self.paths)
                    if chosen is not None and chosen["id"] == mid:  # a missing file of the active model
                        files.say(f"{mid}: its files are complete again; the running model was not touched")
                        return
                    write_held(self.paths, [*read_held(self.paths), mid])
                    files.say(f"{mid} was downloaded and checked; it is offered once it is made active")
                    return
                ids = self.added()
                if mid not in ids and mid not in self.environment:
                    self._save([*ids, mid])
            files.say(f"{mid} was downloaded and checked; the engine restarts to offer it")
            self.changed()
        except (OSError, RuntimeError, ValueError) as exc:
            with self.lock:
                self.downloads[mid] = {**self.downloads.get(mid, {}), "state": "failed", "error": str(exc)[:500]}
            files.say(f"downloading {mid} failed: {exc}")

    def remove(self, mid: str) -> tuple[int, dict[str, Any]]:
        chosen = read_active(self.paths)
        if chosen is not None and chosen["id"] == mid:
            return 409, {"error": f"{mid} is the active model; make another one active first"}
        if self.fixed or (mid in self.environment and chosen is None):
            return 409, {"error": f"{mid} is set by the configuration (INFERENCE_MODELS); change it there"}
        with self.lock:
            if any(d.get("state") == "downloading" for d in self.downloads.values()):
                return 409, {"error": "wait until the active model downloads finish"}
            ids, held = self.added(), read_held(self.paths)
            if mid not in ids and mid not in held:
                return 404, {"error": f"{mid} was not added here"}
            offered = mid in ids
            self._save([i for i in ids if i != mid])
            write_held(self.paths, [i for i in held if i != mid])
            if mid in custom(self.paths):
                kept = {k: v for k, v in custom(self.paths).items() if k != mid}
                files.write(self.paths.etc / "custom.json", json.dumps(kept, indent=1) + "\n", 0o600)
            self.removed.update(f.sha256 for f in entry_files(self.table[mid]))
            self.downloads.pop(mid, None)
            if mid not in self.base:
                del self.table[mid]
        if offered:
            self.changed()
        return 200, {"id": mid, "offered": False}


    def remove_unused(self, running: Config) -> None:
        """Delete files only after the router has confirmed its replacement configuration."""
        with self.lock:
            if any(d.get("state") == "downloading" for d in self.downloads.values()):
                return
            wanted = {f.sha256 for model in running.models for f in model.files()}
            wanted.update(f.sha256 for mid in self.added() for f in entry_files(self.table[mid]))
            wanted.update(f.sha256 for mid in read_held(self.paths) if mid in self.table
                          for f in entry_files(self.table[mid]))  # fmt: skip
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

    def _trial(self) -> bool:
        """In a trial nothing changes: every writing route answers 409."""
        if self.server.control.trial:
            self._send(409, {"error": "trial: this is a copy that checks itself (INFERENCE_TRIAL=1); it changes nothing"})
            return True
        return False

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
        if not self._allowed() or self._trial():
            return
        try:
            given = json.loads(raw or b"{}")
        except ValueError:
            given = {}
        if not isinstance(given, dict):
            given = {}
        if self.path == "/control/v1/discovery/refresh":
            self._send(*self.server.control.refresh_discovery())
            return
        if self.path == "/control/v1/admission":
            self._send(*self.server.control.verify_discovered(given))
            return
        if self.path == "/control/v1/active":
            self._send(*self.server.control.activate(given))
            return
        if self.path != "/control/v1/models":
            self._send(404, {"error": "no such endpoint"})
            return
        mid = str(given.get("id", ""))
        if "entry" in given:
            self._send(*self.server.control.add_entry(given))
            return
        if isinstance(given, dict) and given.get("repository"):
            self._send(*self.server.control.add_from_hub(given))
            return
        if not ID.fullmatch(mid):
            self._send(400, {"error": "name a model of the table: {\"id\": …}"})
            return
        self._send(*self.server.control.add(mid))

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._allowed() or self._trial():
            return
        found = re.fullmatch(r"/control/v1/models/([a-z0-9][a-z0-9._-]{0,63})", self.path)
        if found is None:
            self._send(404, {"error": "no such endpoint"})
            return
        self._send(*self.server.control.remove(found.group(1)))


class ControlServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], control: Control, key: str, cert: Path, key_file: Path,
                 more: Callable[[], list[str]] = list, authority: Path | None = None) -> None:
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
    if not server.control.trial:  # a trial reads no registries
        server.control.discovery.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="control")
    thread.start()
    files.say(f"control API on port {server.server_address[1]} (pid {os.getpid()})")
    return thread
