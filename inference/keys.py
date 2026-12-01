"""One API key per client, so that one can be revoked without the others.

`api-keys` holds `name key` per line and is what this service manages; llama.cpp gets
`api-keys.plain`, the keys alone, as a systemd credential. All keys have the same
rights: llama.cpp has no roles, so give a key only to clients that may use the models.
"""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path

NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")


def read(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    return dict(line.split(" ", 1) for line in lines if line.strip())


def _write(path: Path, text: str) -> None:
    part = path.with_name(f".{path.name}.part")
    part.unlink(missing_ok=True)
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    part.replace(path)


def save(path: Path, keys: dict[str, str]) -> None:
    _write(path, "".join(f"{name} {key}\n" for name, key in sorted(keys.items())))
    _write(path.with_name(path.name + ".plain"), "".join(f"{keys[n]}\n" for n in sorted(keys)))


def add(path: Path, name: str) -> str:
    if not NAME.fullmatch(name):
        raise ValueError("a client name has small letters, digits, '.', '_' or '-'")
    keys = read(path)
    if name in keys:
        raise ValueError(f"there is already a key for {name}")
    keys[name] = secrets.token_hex(32)
    save(path, keys)
    return keys[name]


def revoke(path: Path, name: str) -> None:
    keys = read(path)
    if keys.pop(name, None) is None:
        raise ValueError(f"there is no key for {name}")
    if not keys:
        raise ValueError("the last key stays: a server without keys would be open to anyone")
    save(path, keys)
