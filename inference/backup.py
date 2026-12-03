"""Backup and restore of what cannot be downloaded again: the API keys, the
certificate authority and the server certificate. Models are not part of it; they come
back from their checked sources.

The archive holds secrets. It is written readable for its owner only; keep it so.
"""

from __future__ import annotations

import io
import json
import os
import tarfile
import time
from pathlib import Path
from typing import BinaryIO

from inference import __version__, keys

FILES = ("api-keys", "ca.crt", "ca.key", "tls.crt", "tls.key", "tls.names")
PRIVATE = ("api-keys", "api-keys.plain", "ca.key", "tls.key")
LIMIT = 1024 * 1024  # no file in a backup is anywhere near this


def save(folder: Path, out: BinaryIO) -> list[str]:
    """Write the archive to `out`; returns the names it holds."""
    held = [name for name in FILES if (folder / name).is_file()]
    if "api-keys" not in held:
        raise RuntimeError("there is nothing to back up: no keys in " + str(folder))
    note = json.dumps({"service": "inference", "version": __version__, "created": int(time.time())})
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, content in [("backup.json", note.encode()), *((n, (folder / n).read_bytes()) for n in held)]:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o600
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(content))
    return held


def save_to(folder: Path, target: Path) -> list[str]:
    part = target.with_name(f".{target.name}.part")
    part.unlink(missing_ok=True)
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        held = save(folder, out)
    part.replace(target)
    return held


def restore(source: BinaryIO, folder: Path) -> list[str]:
    """Replace the keys and certificates in `folder` with those of the archive. Nothing
    is written unless the whole archive is what `save` makes.
    """
    found: dict[str, bytes] = {}
    with tarfile.open(fileobj=source, mode="r:gz") as tar:
        for member in tar:
            if member.name == "backup.json" and member.isfile():
                continue
            if member.name not in FILES or not member.isfile() or member.size > LIMIT:
                raise ValueError(f"this is not a backup of this service: {member.name!r}")
            handle = tar.extractfile(member)
            found[member.name] = handle.read() if handle else b""
    if "api-keys" not in found:
        raise ValueError("this is not a backup of this service: no keys")
    if ("tls.crt" in found) != ("tls.key" in found) or ("ca.crt" in found) != ("ca.key" in found):
        raise ValueError("the backup has a certificate without its key")
    folder.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        if name not in found:
            (folder / name).unlink(missing_ok=True)
    for name, content in found.items():
        if name == "api-keys":
            continue
        part = folder / f".{name}.part"
        part.unlink(missing_ok=True)
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if name in PRIVATE else 0o644)
        with os.fdopen(fd, "wb") as out:
            out.write(content)
        part.replace(folder / name)
    known = dict(line.split(" ", 1) for line in found["api-keys"].decode().splitlines() if line.strip())
    keys.save(folder / "api-keys", known)  # writes the plain list for llama.cpp as well
    return sorted(found)
