"""Files from elsewhere and files we write: checked downloads, the engine archive,
atomic writes. Used by the host installer and by the container alike.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from inference.config import File

BLOCK = 8 * 1024 * 1024
ATTEMPTS = 5


def say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(BLOCK):
            digest.update(block)
    return digest.hexdigest()


class TooLong(RuntimeError):
    """A download longer than its pinned size."""


class _SameScheme(urllib.request.HTTPRedirectHandler):
    """A download that began over https never continues over http."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if req.full_url.startswith("https://") and not newurl.startswith("https://"):
            raise urllib.error.HTTPError(newurl, code, "redirect away from https refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, have: int = 0) -> Any:
    """Proxies come from the environment (HTTPS_PROXY), as a sealed network needs."""
    request = urllib.request.Request(url, headers={"user-agent": "inference-service"})  # noqa: S310
    if have:
        request.add_header("range", f"bytes={have}-")
    return urllib.request.build_opener(_SameScheme).open(request, timeout=60)


def _copy(source: Any, out: Any, name: str, have: int, size: int) -> None:
    """Copy until the end, but never more than the pinned size: a server that sends more
    is refused before the disk fills up.
    """
    told = time.monotonic()
    while block := source.read(min(BLOCK, size - have + 1)):
        if have + len(block) > size:
            raise TooLong(f"{name}: the server sends more than the pinned {size} bytes")
        out.write(block)
        have += len(block)
        if time.monotonic() - told > 30:
            told = time.monotonic()
            say(f"  {name}: {have / 1e9:.1f} of {size / 1e9:.1f} GB")


def fetch(file: File, target: Path) -> bool:
    """Download to `target`, resuming a partial one, and keep it only if its checksum
    matches. A file already there is checked once (then remembered by name and size).
    Returns whether anything was downloaded.
    """
    marker = target.with_name(target.name + ".verified")
    if target.exists() and target.stat().st_size == file.size:
        if marker.exists() or sha256(target) == file.sha256:
            marker.touch()
            return False
        say(f"{target.name} does not match its checksum; downloading again")
        target.unlink()
    marker.unlink(missing_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    failure: Exception | None = None
    for attempt in range(ATTEMPTS):
        have = part.stat().st_size if part.exists() else 0
        if have > file.size:
            part.unlink()
            have = 0
        if have == file.size:
            break
        say(f"downloading {file.url} ({(file.size - have) / 1e9:.1f} GB)")
        try:
            with _open(file.url, have) as source:
                resumed = bool(have) and source.status == 206
                with part.open("ab" if resumed else "wb") as out:
                    _copy(source, out, target.name, have if resumed else 0, file.size)
        except TooLong as exc:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"{file.url} does not match the configured size and checksum: {exc}") from None
        except urllib.error.HTTPError as exc:
            if exc.code != 416:  # 416: the part is already as long as the file, or longer
                raise RuntimeError(f"{file.url} answered {exc.code}") from exc
            part.unlink(missing_ok=True)
        except (OSError, EOFError) as exc:  # the connection broke: go on from the part
            failure = exc
            if attempt + 1 < ATTEMPTS:
                say(f"  interrupted ({exc}); going on from what is there")
                time.sleep(min(30, 2**attempt))
    if not part.exists() or part.stat().st_size != file.size:
        if failure is not None:
            raise RuntimeError(f"{file.url} could not be downloaded: {failure}") from failure
        part.unlink(missing_ok=True)
        raise RuntimeError(f"{file.url} does not match the configured size and checksum")
    if sha256(part) != file.sha256:
        part.unlink()
        raise RuntimeError(f"{file.url} does not match the configured size and checksum")
    part.replace(target)
    marker.touch()
    return True


def install_engine(url: str, checksum: str, folder: Path) -> Path:
    """Unpack the engine release into `folder`, only if the archive has its checksum."""
    if (folder / "llama-server").exists():
        return folder
    folder.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        archive = Path(tmp) / "engine.tar.gz"
        say(f"downloading {url}")
        with _open(url) as source, archive.open("wb") as out:
            shutil.copyfileobj(source, out, 1024 * 1024)
        if sha256(archive) != checksum:
            raise RuntimeError("the engine does not match its configured checksum")
        unpacked = Path(tmp) / "unpacked"
        with tarfile.open(archive) as tar:
            tar.extractall(unpacked, filter="data")  # refuses links and paths leading out
        found = next(unpacked.rglob("llama-server"), None)
        if found is None:
            raise RuntimeError("the engine archive has no llama-server")
        os.rename(found.parent, folder)
    folder.chmod(0o755)
    return folder


def link(target: Path, name: Path) -> bool:
    if name.is_symlink() and os.readlink(name) == str(target):
        return False
    part = name.with_name(f".{name.name}.new")
    part.unlink(missing_ok=True)
    part.symlink_to(target)
    os.replace(part, name)
    return True


def write(path: Path, text: str, mode: int = 0o644) -> bool:
    """Write if different; returns whether it changed. Never readable more widely than
    `mode`, not even for a moment.
    """
    if path.exists() and path.read_text(encoding="utf-8") == text:
        path.chmod(mode)
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f".{path.name}.part")
    part.unlink(missing_ok=True)
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    part.chmod(mode)
    part.replace(path)
    return True


def run(*argv: str, check: bool = True, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, check=check, capture_output=True, text=True, input=stdin)
