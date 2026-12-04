"""Reviewed chat templates (templates/ in this repository). The engine gets one of these
for every model and never the template inside a model file; templates/index.json names
each with its SHA-256, and a file that does not match it is not used.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

FOLDER = Path(__file__).resolve().parents[1] / "templates"


def index(folder: Path = FOLDER) -> dict[str, dict[str, Any]]:
    found = json.loads((folder / "index.json").read_text(encoding="utf-8"))["templates"]
    return {str(k): dict(v) for k, v in found.items()}


def install(names: set[str], target: Path, mode: int = 0o644) -> bool:
    """Copy the reviewed templates named into `target`; whether anything changed."""
    from inference import files

    changed = False
    target.mkdir(parents=True, exist_ok=True)
    for name in sorted(names):
        text = path(name).read_text(encoding="utf-8")
        found = target / f"{name}.jinja"
        if not found.exists() or found.read_text(encoding="utf-8") != text:
            files.write(found, text, mode)
            changed = True
    return changed


def path(name: str, folder: Path = FOLDER) -> Path:
    """The template's file, after checking it is the reviewed one."""
    entry = index(folder).get(name)
    if entry is None:
        raise ValueError(f"no reviewed chat template {name!r}; there are: {', '.join(sorted(index(folder)))}")
    found = folder / f"{name}.jinja"
    if hashlib.sha256(found.read_bytes()).hexdigest() != entry["sha256"]:
        raise ValueError(f"the chat template {name} is not the reviewed one (its SHA-256 differs)")
    return found
