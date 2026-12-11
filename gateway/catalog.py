"""Scores, the administrator's choices per model, and the aliases resolved with them.

Model ids are `SOURCE:MODEL`: `local:qwen3.5-4b`, `codex:gpt-6.2-sol`, `codex:default`
(the plan's default), `gemini:…`, `ollama:gpt-oss:120b`, `anthropic:claude-…` (a cloud
connection's id, then the provider's own id, which may hold `:` and `/`). The source is
everything before the first `:`.

Aliases are `SCOPE:TIER` and `SOURCE:TIER`, with TIER one of high, medium, low:

- `high`: the best performance score;
- `medium`: the best price-performance score;
- `low`: the best price score among models with a performance of at least the floor
  (30); if none reaches it, the best price score.

Ties go to the better performance, then to the id in alphabetical order. A `local`
alias takes only models the engine has loaded now: it never makes the engine load one.
`SCOPE` is local, subscription or cloud and takes the models of that class only.

Per model the administrator may set: `performance` and `price` (overriding the table
and the heuristic), `in_aliases` (false: never chosen for an alias; still listed and
callable) and `visible` (false: not listed, not chosen, and refused by id).
"""

from __future__ import annotations

import json
import math
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gateway.common import CLASSES, GatewayError, Model
from inference.files import write

TABLE = Path(__file__).resolve().parent / "scores.json"
TIERS = ("high", "medium", "low")
UP = ("ultra", "opus", "max", "pro", "frontier", "argon", "large", "high")
DOWN = ("flash", "mini", "haiku", "lite", "nano", "small", "fast", "tiny", "low")


def clamp(value: float) -> int:
    return max(0, min(100, round(value)))


def value_of(performance: int, price: int) -> int:
    """Price-performance: the geometric mean, so neither alone makes a model good value."""
    return clamp(math.sqrt(performance * price))


@dataclass(frozen=True)
class Score:
    performance: int
    price: int
    by: str  # "table: …", "heuristic", "admin"

    @property
    def value(self) -> int:
        return value_of(self.performance, self.price)


def heuristic(source_class: str, name: str) -> tuple[int, int]:
    """From the name alone: a parameter count (`120b`), or words that providers use for
    larger or smaller models. A local model costs no money, so its price starts high.
    """
    lowered = name.lower()
    size = re.search(r"(\d+(?:\.\d+)?)b\b", lowered)
    if size:
        performance = clamp(25 * math.log10(max(float(size.group(1)), 0.1)) + 35)
    else:
        performance = 60 + 10 * sum(w in lowered for w in UP) - 12 * sum(w in lowered for w in DOWN)
    price = clamp(115 - performance) if source_class != "local" else clamp(130 - performance)
    return clamp(performance), price


class Catalog:
    def __init__(self, state: Path, table: Path = TABLE) -> None:
        found = json.loads(table.read_text(encoding="utf-8"))
        self.floor = int(found.get("floor", 30))
        self.rules = [{**r, "pattern": re.compile(r["match"])} for r in found["rules"]]
        self.path = state / "models.json"
        self.lock = threading.Lock()
        self.choices: dict[str, dict[str, Any]] = json.loads(self.path.read_text()) if self.path.exists() else {}

    # -- scores ---------------------------------------------------------------------------

    def score(self, model: Model) -> Score:
        source, _, name = model.id.partition(":")
        kind = "cloud" if model.cls == "cloud" else source
        base: Score | None = None
        for rule in self.rules:
            if rule["source"] == kind and rule["pattern"].search(name):
                performance = int(rule["performance"])
                version = re.match(r"gpt-(\d+(?:\.\d+)?)", name) if source == "codex" else None
                if version:  # a newer generation of the same family does a little better
                    performance = clamp(performance + max(-10, min(10, round((float(version.group(1)) - 6) * 10))))
                base = Score(performance, int(rule["price"]), f"table: {rule['why']}")
                break
        if base is None:
            base = Score(*heuristic(model.cls, name), "heuristic")
        chosen = self.choices.get(model.id, {})
        if "performance" in chosen or "price" in chosen:
            base = Score(int(chosen.get("performance", base.performance)), int(chosen.get("price", base.price)), "admin")
        return base

    def flags(self, model: Model) -> tuple[bool, bool]:
        """(in_aliases, visible). A plan's default model is no candidate for an alias: it
        is not known which model it is.
        """
        chosen = self.choices.get(model.id, {})
        default_in = not model.id.endswith(":default")
        return bool(chosen.get("in_aliases", default_in)), bool(chosen.get("visible", True))

    def dress(self, model: Model) -> Model:
        score = self.score(model)
        in_aliases, visible = self.flags(model)
        return model.but(performance=score.performance, price=score.price, value=score.value, scored_by=score.by,
                         in_aliases=in_aliases, visible=visible)  # fmt: skip

    def choose(self, model_id: str, given: dict[str, Any]) -> dict[str, Any]:
        """The administrator's choices for one model; null resets a value."""
        unknown = set(given) - {"performance", "price", "in_aliases", "visible"}
        if unknown:
            raise GatewayError(400, f"unknown fields: {', '.join(sorted(unknown))}; a model has performance, price, "
                                    "in_aliases and visible", "invalid_settings")  # fmt: skip
        if not 0 < len(model_id) <= 300:
            raise GatewayError(400, "the model id is empty or longer than 300 characters", "invalid_model")
        with self.lock:
            chosen = dict(self.choices.get(model_id, {}))
            for key, value in given.items():
                if value is None:
                    chosen.pop(key, None)
                elif key in ("performance", "price"):
                    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 100:
                        raise GatewayError(400, f"{key}: a whole number from 0 to 100", "invalid_settings")
                    chosen[key] = value
                else:
                    if not isinstance(value, bool):
                        raise GatewayError(400, f"{key}: true or false", "invalid_settings")
                    chosen[key] = value
            if chosen:
                self.choices[model_id] = chosen
            else:
                self.choices.pop(model_id, None)
            write(self.path, json.dumps(self.choices, indent=1, sort_keys=True), 0o600)
        return {"id": model_id, **chosen}

    # -- aliases --------------------------------------------------------------------------

    def pick(self, candidates: list[Model], tier: str) -> Model | None:
        usable = [m for m in candidates if m.in_aliases and m.visible and m.available and m.catalog_state != "stale"]
        if not usable:
            return None

        def best(key: Any, among: list[Model]) -> Model:
            return sorted(among, key=lambda m: (-key(m), -(m.performance or 0), m.id))[0]

        if tier == "high":
            return best(lambda m: m.performance or 0, usable)
        if tier == "medium":
            return best(lambda m: m.value or 0, usable)
        able = [m for m in usable if (m.performance or 0) >= self.floor]
        return best(lambda m: m.price or 0, able or usable)

    def aliases(self, models: list[Model], scope: str, sources: list[tuple[str, str]]) -> list[Model]:
        """The aliases visible in `scope`, each with the model it resolves to now.
        `sources`: (name, class) of every source in scope, in order.
        """
        found: list[Model] = []
        groups: list[tuple[str, str, list[Model]]] = []
        for cls in CLASSES[: CLASSES.index(scope) + 1]:
            groups.append((cls, cls, [m for m in models if m.cls == cls and (cls != "local" or m.loaded)]))
        for name, cls in sources:
            if name in CLASSES:
                continue
            groups.append((name, cls, [m for m in models if m.id.partition(":")[0] == name]))
        for prefix, cls, candidates in groups:
            for tier in TIERS:
                target = self.pick(candidates, tier)
                if target is not None:
                    found.append(target.but(id=f"{prefix}:{tier}", alias=True, resolves_to=target.id, default=False,
                                             loaded=None))  # fmt: skip
        return found
