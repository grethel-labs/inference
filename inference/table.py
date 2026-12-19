"""The model table: a short, fixed list of models an installer can offer without a
person writing URLs and checksums. Data in `models/table.json`; this module only reads
and checks it and turns entries into configuration.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from inference import profiles
from inference.config import MODEL_ID, Invalid, parse_model, repository_file

TABLE = Path(__file__).resolve().parents[1] / "models" / "table.json"
SOURCE = os.environ.get("INFERENCE_HUB", "https://huggingface.co").rstrip("/")  # another only in tests
REQUIRED = {
    "id", "name", "purpose", "repository", "revision", "file", "size", "sha256", "license",
    "context", "context_max", "needs", "tools", "checked", "template",
}  # fmt: skip
OPTIONAL = {"options", "draft", "note", "accept_template", "artifacts", "embedding_table", "tensor_placement",
            "quantization", "memory_profile", "profiles"}


def url(repository: str, revision: str, file: str) -> str:
    return f"{SOURCE}/{repository}/resolve/{revision}/{file}"


def check(raw: Any) -> dict[str, dict[str, Any]]:
    """The entries by id, or `Invalid`."""
    if not isinstance(raw, dict) or raw.get("schema") != 1 or not isinstance(raw.get("models"), list):
        raise Invalid("the model table must be {schema: 1, models: [...]}")
    found: dict[str, dict[str, Any]] = {}
    for entry in raw["models"]:
        if not isinstance(entry, dict):
            raise Invalid("a table entry must be an object")
        what = f"table entry {entry.get('id')!r}"
        if missing := REQUIRED - set(entry):
            raise Invalid(f"{what} lacks {sorted(missing)[0]!r}")
        if unknown := set(entry) - REQUIRED - OPTIONAL:
            raise Invalid(f"{what} has no {sorted(unknown)[0]!r}")
        if not MODEL_ID.fullmatch(str(entry["id"])) or entry["id"] in found:
            raise Invalid(f"{what}: ids are short, lowercase and different")
        repository_file(entry, what, SOURCE)
        if (type(entry["context"]) is not int or type(entry["context_max"]) is not int
                or not 1024 <= entry["context"] <= entry["context_max"] <= 4_194_304):
            raise Invalid(f"{what}: context must be between 1024 and context_max")
        needs = entry["needs"]
        if not isinstance(needs, dict) or set(needs) != {"memory_mb", "gpu"}:
            raise Invalid(f"{what}: needs must be {{memory_mb, gpu}}")
        if "memory_profile" in entry and entry["memory_profile"] != "qwen4-35b-a3b":
            raise Invalid(f"{what}: unknown memory profile")
        if entry["purpose"] not in ("chat", "test") or not isinstance(entry["tools"], bool):
            raise Invalid(f"{what}: purpose is chat or test, tools true or false")
        profiles.check(entry, what)
        parse_model(model(entry), SOURCE)
        found[entry["id"]] = entry
    return found


def load(path: Path = TABLE) -> dict[str, dict[str, Any]]:
    return check(json.loads(path.read_text(encoding="utf-8")))


def model(entry: dict[str, Any], default: bool = False, context: int | None = None) -> dict[str, Any]:
    """The entry as a model of the configuration."""
    if context is not None and not 1024 <= context <= entry["context_max"]:
        raise Invalid(f"{entry['id']}: a context of {context} is outside 1024 to {entry['context_max']}")
    found: dict[str, Any] = {
        "id": entry["id"],
        "license": entry["license"],
        "tools": entry["tools"],
        "template": entry["template"],
        **({"accept_template": entry["accept_template"]} if entry.get("accept_template") else {}),
        "model": {
            "url": url(entry["repository"], entry["revision"], entry["file"]),
            "sha256": entry["sha256"],
            "size": entry["size"],
        },
        "options": {**entry.get("options", {}), "ctx-size": context or entry["context"]},
    }
    for key in ("artifacts", "embedding_table", "tensor_placement", "quantization"):
        if key in entry:
            found[key] = entry[key]
    if default:
        found["default"] = True
    if "draft" in entry:
        draft = entry["draft"]
        found["draft"] = {
            "url": url(entry["repository"], entry["revision"], draft["file"]),
            "sha256": draft["sha256"],
            "size": draft["size"],
        }
    return found
