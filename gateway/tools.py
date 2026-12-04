"""The official command-line tools the gateway runs, pinned in
`container/gateway-tools.json`: release, size and SHA-256 per architecture.

Codex, its bubblewrap and Ollama are put into the image when it is built. Google's
Antigravity CLI is not open source and is not part of the image: it is downloaded into
the tools volume when Google is signed in for the first time, with the same checks.
Every archive is unpacked into its own empty folder, and only the one named file is
taken from it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from inference.config import File
from inference.files import fetch, say

PINS = Path(__file__).resolve().parents[1] / "container" / "gateway-tools.json"
ARCHES = {"amd64": "amd64", "x86_64": "amd64", "x64": "amd64", "arm64": "arm64", "aarch64": "arm64"}


@dataclass(frozen=True)
class Pin:
    tool: str
    release: str
    arch: str
    url: str
    size: int
    sha256: str
    member: str


def arch(name: str) -> str:
    try:
        return ARCHES[name]
    except KeyError:
        raise ValueError(f"no tools for the architecture {name}") from None


def pins(path: Path = PINS) -> dict[str, Any]:
    found: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return found


def pin(tool: str, machine: str, path: Path = PINS) -> Pin:
    entry = pins(path)[tool]
    wanted = arch(machine)
    file = entry["files"][wanted]
    return Pin(tool, entry["release"], wanted, file["url"], int(file["size"]), file["sha256"], file["member"])


def _take(tar: tarfile.TarFile, member: str, target: Path) -> None:
    """The one regular file `member` of an archive read as a stream, written to `target`."""
    for entry in tar:
        if entry.name.lstrip("./") != member:
            continue
        if not entry.isreg():
            raise RuntimeError(f"{member} in the archive is not a regular file")
        source = tar.extractfile(entry)
        if source is None:
            raise RuntimeError(f"{member} cannot be read from the archive")
        part = target.with_name(f".{target.name}.part")
        with source, part.open("wb") as out:
            shutil.copyfileobj(source, out, 1024 * 1024)
        part.chmod(0o755)
        part.replace(target)
        return
    raise RuntimeError(f"the archive has no {member}")


def unpack(archive: Path, member: str, target: Path) -> None:
    """Take `member` from a .tar.gz or .tar.zst archive that was checked already."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if archive.name.endswith(".tar.zst"):
        # Python 3.13 reads no zstd; the zstd program unpacks into a pipe.
        with subprocess.Popen(["zstd", "-dcq", str(archive)], stdout=subprocess.PIPE) as zstd:  # noqa: S607
            stream: IO[bytes] | None = zstd.stdout
            if stream is None:
                raise RuntimeError("zstd did not start")
            with tarfile.open(fileobj=stream, mode="r|") as tar:
                _take(tar, member, target)
            zstd.kill()
    else:
        with tarfile.open(archive, mode="r:gz") as tar:
            _take(tar, member, target)


def install(found: Pin, target: Path, work: Path | None = None) -> bool:
    """Download, check and unpack one tool to `target`. Returns whether it was installed
    now (False: it was there already, from the same release).
    """
    stamp = target.with_name(f".{target.name}.release")
    if target.exists() and stamp.exists() and stamp.read_text().strip() == f"{found.release} {found.sha256}":
        return False
    base = work or target.parent
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base, prefix=".download-") as tmp:
        name = found.url.rsplit("/", 1)[1]
        archive = Path(tmp) / "archive" / name
        fetch(File(url=found.url, size=found.size, sha256=found.sha256), archive)
        unpacked = Path(tmp) / "unpacked"  # its own empty folder
        unpacked.mkdir()
        unpack(archive, found.member, unpacked / "file")
        archive.unlink()
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(unpacked / "file", target)
    stamp.write_text(f"{found.release} {found.sha256}\n")
    say(f"{found.tool} {found.release} ({found.arch}) installed, SHA-256 checked")
    return True


def build(machine: str, opt: Path) -> dict[str, Any]:
    """At image build: Codex with its bubblewrap next to it (where Codex looks for it),
    and Ollama. Records what was installed in `opt/tools.json`.
    """
    codex = pin("codex", machine)
    install(codex, opt / "codex")
    install(pin("bwrap", machine), opt / "codex-resources" / "bwrap")
    install(pin("ollama", machine), opt / "ollama", work=Path(tempfile.gettempdir()))
    shutil.copyfile(PINS, opt / "tools.json")
    return {"result": "installed", "arch": codex.arch, "tools": {k: v["release"] for k, v in pins().items()}}
