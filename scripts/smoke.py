#!/usr/bin/env python3
"""Try a running service from outside, as a client would: with its address, the
authority it trusts and a key. Used by CI against the built image and against a host
installation; it needs only Python.

    scripts/smoke.py --url https://192.0.2.10:9444 --ca ca.pem --key KEY --model ID

Exit code 0 only if every check passed. What it proves and what it does not:
a completion and a tool call come back through TLS and a key, and a wrong key is
refused. The tool call is asked for by the request (`tool_choice: required`, and a
system message that says to use the tool) and tried up to three times, so it says the
path works, not that the model decides well.
"""

from __future__ import annotations

import argparse
import json
import ssl
import sys
import time
import urllib.error
import urllib.request
from typing import Any

TOOL = {
    "type": "function",
    "function": {
        "name": "get_system",
        "description": "Look up one machine: its memory, processors and disks.",
        "parameters": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "The machine's id."}},
            "required": ["id"],
        },
    },
}


class Client:
    def __init__(self, url: str, ca: str, key: str) -> None:
        self.url = url.rstrip("/").removesuffix("/v1")
        context = ssl.create_default_context(cafile=ca)
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
        )
        self.key = key

    def call(self, path: str, body: Any = None, key: str | None = "", method: str | None = None) -> tuple[int, bytes]:
        headers = {"content-type": "application/json"}
        used = self.key if key == "" else key
        if used is not None:
            headers["authorization"] = f"Bearer {used}"
        request = urllib.request.Request(  # noqa: S310
            self.url + path, data=json.dumps(body).encode() if body is not None else None, headers=headers, method=method
        )
        try:
            with self.opener.open(request, timeout=600) as answer:
                return answer.status, answer.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", required=True)
    parser.add_argument("--ca", required=True, help="the authority's certificate (ca_pem of connect), as a file")
    parser.add_argument("--key", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--wait", type=int, default=0, help="seconds to wait for the API to answer")
    parser.add_argument("--no-tool-call", action="store_true", help="for a model whose chat template knows no tools")
    parser.add_argument("--gateway", action="store_true", help="the gateway in front of the engine: it has no metrics")
    args = parser.parse_args()
    client = Client(args.url, args.ca, args.key)
    failed: list[str] = []

    def check(name: str, ok: bool, detail: Any = "") -> None:
        print(f"{'ok  ' if ok else 'FAIL'} {name}" + (f": {str(detail)[:300]}" if detail != "" and not ok else ""), flush=True)
        if not ok:
            failed.append(name)

    end = time.monotonic() + args.wait
    while True:
        try:
            status, body = client.call("/health", key=None)
            if status == 200:
                break
        except OSError as exc:
            status, body = 0, str(exc).encode()
        if time.monotonic() > end:
            break
        time.sleep(2)
    check("the API answers over TLS with the given authority", status == 200, body)
    if failed:
        return 1

    status, body = client.call("/v1/models")
    listed = [m["id"] for m in json.loads(body).get("data", [])] if status == 200 else []
    check("the key lists the models", args.model in listed, body)
    for name, key in (("a wrong key", "wrong-" + "0" * 40), ("no key", None)):
        status, body = client.call("/v1/models", key=key)
        check(f"{name} cannot list models", status == 401, (status, body))
        status, body = client.call(
            "/v1/chat/completions", {"model": args.model, "messages": [{"role": "user", "content": "Hi"}]}, key=key
        )
        check(f"{name} gets no completion", status == 401, (status, body))

    status, body = client.call(
        "/v1/chat/completions",
        {"model": args.model, "messages": [{"role": "user", "content": "Say hello in one short sentence."}],
         "max_tokens": 40, "temperature": 0},
    )  # fmt: skip
    answer = json.loads(body) if status == 200 else {}
    message = (answer.get("choices") or [{}])[0].get("message", {})
    check("a chat completion comes back", status == 200 and bool((message.get("content") or "").strip()), body)
    check("it counts tokens", (answer.get("usage") or {}).get("completion_tokens", 0) > 0, answer.get("usage"))

    if not args.no_tool_call:
        # The request allows text before the call, and a very small model sometimes only
        # writes text. Up to three tries; the first without chance, the others with.
        called, tries = False, 0
        while not called and tries < 3:
            status, body = client.call(
                "/v1/chat/completions",
                {"model": args.model, "messages": [
                    {"role": "system", "content": "You know nothing about the machines. Call get_system to look one up."},
                    {"role": "user", "content": "How much memory does the machine linux:alpha have?"}],
                 "tools": [TOOL], "tool_choice": "required", "max_tokens": 200,
                 "temperature": 0.7 if tries else 0, "seed": tries},
            )  # fmt: skip
            tries += 1
            try:
                calls = json.loads(body)["choices"][0]["message"]["tool_calls"]
                arguments = json.loads(calls[0]["function"]["arguments"])
                called = status == 200 and calls[0]["function"]["name"] == "get_system" and isinstance(arguments.get("id"), str)
            except (IndexError, KeyError, ValueError, TypeError, AttributeError):
                called = False
        check(f"a tool call comes back with the tool's name and valid arguments (try {tries})", called, body)

    status, body = client.call(
        "/v1/chat/completions",
        {"model": args.model, "messages": [{"role": "user", "content": "Count to three."}], "max_tokens": 20, "stream": True},
    )
    events = [line for line in body.decode(errors="replace").splitlines() if line.startswith("data: ")]
    check("streaming sends events and ends", status == 200 and len(events) > 1 and events[-1] == "data: [DONE]", body[-300:])

    # llama.cpp's own metrics, behind the key. `autoload=false`: asking must not load a model.
    if args.gateway:
        status, body = client.call(f"/metrics?model={args.model}&autoload=false", key=None)
        check("the gateway shows no metrics", status != 200, status)
    else:
        status, body = client.call(f"/metrics?model={args.model}&autoload=false")
        check("metrics with the key", status == 200 and b"llamacpp:" in body, (status, body[:200]))
        status, body = client.call(f"/metrics?model={args.model}&autoload=false", key=None)
        check("no metrics without a key", status == 401, status)

    # What stays shut: other people's prompts, changing the server, the web UI.
    status, _ = client.call(f"/slots?model={args.model}")
    check("slots are not shown", status != 200, status)
    status, _ = client.call(f"/props?model={args.model}", {"chat_template": "x"})
    check("properties cannot be changed", status != 200, status)
    if args.gateway:  # its management page is meant to be there, behind the admin password
        status, _ = client.call("/admin/v1/status", key=None)
        check("the management API needs the admin password, not nothing", status == 401, status)
        status, _ = client.call("/admin/v1/status")
        check("the management API needs the admin password, not the client's key", status == 401, status)
    else:
        status, body = client.call("/", key=None)
        check("there is no web UI", status != 200 or b"<html" not in body.lower(), status)

    # A key holder asks the server to download a model: it must not get one.
    before = sorted(listed)
    status, body = client.call("/models", {"model": "ggml-org/models:tinyllamas/stories260K.gguf"})
    print(f"     asking the server to download a model answered {status}: {body[:160]!r}", flush=True)
    time.sleep(8)
    status, body = client.call("/v1/models")
    after = sorted(m["id"] for m in json.loads(body).get("data", [])) if status == 200 else []
    check("the server downloads nothing on request", after == before, after)

    print(f"{'FAILED: ' + ', '.join(failed) if failed else 'all checks passed'}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
