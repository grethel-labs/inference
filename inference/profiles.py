"""Speed profiles of a model of the table and whether it fits before anything is unloaded.

fast: the model's MTP draft head (`spec-type = draft-mtp`, the entry's `spec-draft-n-max`)
      with a context of 262,144 tokens (or less, when the model has less);
long: no draft head, the context up to the model's maximum.

An entry may name its own profiles (`profiles`); otherwise they follow from the entry.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from inference.config import Invalid

NAMES = ("fast", "long")
FAST_CONTEXT = 262_144
RESERVE = 12 * 2**30  # left to the host when GPU allocations share its memory
MIB = 2**20


def check(entry: dict[str, Any], what: str) -> None:
    """The entry's own `profiles`, if any; raises `Invalid`."""
    given = entry.get("profiles")
    if given is None:
        return
    if not isinstance(given, dict) or not given or not set(given) <= set(NAMES):
        raise Invalid(f"{what}: profiles are some of {', '.join(NAMES)}")
    for name, profile in given.items():
        if not isinstance(profile, dict) or set(profile) != {"context", "draft"}:
            raise Invalid(f"{what}: profile {name} is {{context, draft}}")
        context = profile["context"]
        if type(context) is not int or not 1024 <= context <= entry["context_max"]:
            raise Invalid(f"{what}: profile {name}: context between 1024 and context_max")
        if not isinstance(profile["draft"], bool) or (profile["draft"] and "draft" not in entry):
            raise Invalid(f"{what}: profile {name}: draft is true only with a draft head")


def resolve(entry: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The profiles a model can run with, by name."""
    if entry.get("profiles"):
        return {name: dict(profile) for name, profile in entry["profiles"].items()}
    found: dict[str, dict[str, Any]] = {}
    if "draft" in entry:
        found["fast"] = {"context": min(FAST_CONTEXT, entry["context_max"]), "draft": True}
    found["long"] = {"context": entry["context_max"], "draft": False}
    return found


def apply(model: dict[str, Any], entry: dict[str, Any], name: str) -> dict[str, Any]:
    """A model of the configuration (`table.model`) with the profile's context and draft."""
    known = resolve(entry)
    if name not in known:
        raise Invalid(f"{entry['id']}: no profile {name!r}; it has {', '.join(known)}")
    profile = known[name]
    found = {**model, "options": dict(model.get("options", {}))}
    found["options"]["ctx-size"] = profile["context"]
    if profile["draft"]:
        found["options"].setdefault("spec-type", "draft-mtp")
    else:
        found.pop("draft", None)
        for key in [k for k in found["options"] if k.startswith("spec-")]:
            del found["options"][key]
    return found


def fit(need: int, budget_mib: int | None, unified: bool, available: int | None, freed: int) -> str | None:
    """Why `need` bytes do not fit, or None. `freed`: what unloading the active model gives back."""
    if budget_mib is not None and need > budget_mib * MIB:
        return f"needs about {-(-need // MIB)} MiB, over the {budget_mib} MiB memory budget"
    if unified and available is not None and need > available + freed - RESERVE:
        room = max(0, available + freed - RESERVE)
        return (f"needs about {-(-need // MIB)} MiB; the host has {room // MIB} MiB once the active model is "
                "unloaded and 12 GiB are left to it")  # fmt: skip
    return None


def mem_available(meminfo: Path = Path("/proc/meminfo")) -> int | None:
    """The host's available memory in bytes (MemAvailable)."""
    try:
        found = re.search(r"^MemAvailable:\s+(\d+) kB", meminfo.read_text(), re.M)
    except OSError:
        return None
    return int(found.group(1)) * 1024 if found else None
