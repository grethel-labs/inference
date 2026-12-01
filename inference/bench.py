"""Measure what matters to an agent that calls tools: how fast a prompt is read, how
fast an answer is written, whether a follow-up reuses what was read, and whether the
model calls a tool correctly.
"""

from __future__ import annotations

import json
import random
import re
import time
from typing import Any

from inference.api import Api

WORDS = "node cluster backup update host service network firewall volume key leader job".split()


def text(tokens: int, seed: int) -> str:
    """Unlikely to be cached already, and about `tokens` tokens long."""
    chosen = random.Random(seed)  # noqa: S311 - not for security
    return " ".join(f"{chosen.choice(WORDS)}-{chosen.randrange(10_000)}" for _ in range(tokens // 4))


TOOL = {
    "type": "function",
    "function": {
        "name": "get_system",
        "description": "One machine in detail.",
        "parameters": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "The machine's id."}},
            "required": ["id"],
        },
    },
}


def _timings(answer: dict[str, Any]) -> dict[str, float]:
    t = answer.get("timings") or {}
    return {
        "prompt_tokens": t.get("prompt_n", 0),
        "prompt_per_second": round(t.get("prompt_per_second", 0), 1),
        "cached_tokens": t.get("cache_n", 0),
        "output_tokens": t.get("predicted_n", 0),
        "output_per_second": round(t.get("predicted_per_second", 0), 1),
        "drafted": t.get("draft_n", 0),
        "drafted_accepted": t.get("draft_n_accepted", 0),
    }


def measure(api: Api, model: str, prompt_tokens: int = 6000, reply_tokens: int = 300) -> dict[str, Any]:
    settings = {"temperature": 0, "reasoning_effort": "none", "chat_template_kwargs": {"enable_thinking": False}}
    started = time.monotonic()
    api.chat(model, [{"role": "user", "content": "Say OK."}], max_tokens=4, **settings)
    result: dict[str, Any] = {"model": model, "load_and_first_seconds": round(time.monotonic() - started, 1)}

    system = {"role": "system", "content": "Facts:\n" + text(prompt_tokens, time.time_ns())}
    question = {"role": "user", "content": "Write a short plan to back up the services named in the facts."}
    started = time.monotonic()
    first = api.chat(model, [system, question], max_tokens=reply_tokens, **settings)
    result["long_prompt"] = {**_timings(first), "seconds": round(time.monotonic() - started, 2)}

    # The next turn of the same conversation: only the new part should be read again.
    follow = [system, question, first["choices"][0]["message"], {"role": "user", "content": "Shorter."}]
    started = time.monotonic()
    second = api.chat(model, follow, max_tokens=80, **settings)
    result["follow_up"] = {**_timings(second), "seconds": round(time.monotonic() - started, 2)}

    result["tools"] = tool_check(api, model, settings)
    return result


def tool_check(api: Api, model: str, settings: dict[str, Any]) -> dict[str, Any]:
    """Call a tool, take its result and answer from it."""
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "How much memory does the machine linux:alpha have? Use the tool."}
    ]
    started = time.monotonic()
    asked = api.chat(model, messages, tools=[TOOL], max_tokens=300, **settings)["choices"][0]["message"]
    calls = asked.get("tool_calls") or []
    try:
        arguments = json.loads(calls[0]["function"]["arguments"])
        called = calls[0]["function"]["name"] == "get_system" and arguments.get("id") == "linux:alpha"
    except (IndexError, KeyError, ValueError):
        called = False
    if not called:
        return {"works": False, "said": (asked.get("content") or "")[:200]}
    messages += [asked, {"role": "tool", "tool_call_id": calls[0]["id"], "content": '{"memory_mb":31744}'}]
    said = api.chat(model, messages, tools=[TOOL], max_tokens=200, **settings)["choices"][0]["message"]
    answer = said.get("content") or ""
    return {
        # 31744 MB, written out or as 31 GB.
        "works": bool(re.search(r"31[ .,]?744|\b31([.,]0+)?\s*Gi?B", answer)),
        "seconds": round(time.monotonic() - started, 2),
        "said": answer[:200],
    }
