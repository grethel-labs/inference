"""Talking to the running server, over TLS with its own certificate."""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


class Api:
    def __init__(self, port: int, trust: Path, key: str, host: str = "127.0.0.1", pinned: bool = False) -> None:
        """`trust` is the authority (or the one certificate) the server must show.
        `pinned`: a certificate somebody else provided need not name this address; then
        exactly that certificate is accepted and nothing else.
        """
        shown = f"[{host}]" if ":" in host else host
        self.base = f"https://{shown}:{port}"
        self.context = ssl.create_default_context(cafile=str(trust))
        self.context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        if pinned:
            self.context.check_hostname = False
        self.key = key
        # Never through a proxy: this is the machine's own server.
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=self.context)
        )

    def raw(self, path: str, body: Any = None, timeout: float = 600, key: str | None = None) -> bytes:
        request = urllib.request.Request(  # noqa: S310 - always https, see base
            self.base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "authorization": f"Bearer {self.key if key is None else key}",
                "content-type": "application/json",
            },
        )
        try:
            with self.opener.open(request, timeout=timeout) as answer:
                return bytes(answer.read())
        except urllib.error.HTTPError as exc:
            try:
                reason = json.loads(exc.read()).get("error", {}).get("message", "")
            except (ValueError, AttributeError):
                reason = ""
            raise RuntimeError(f"the API answered {exc.code} to {path}: {reason or exc.reason}") from exc

    def request(self, path: str, body: Any = None, timeout: float = 600) -> Any:
        return json.loads(self.raw(path, body, timeout))

    def healthy(self) -> bool:
        try:
            return bool(self.request("/health", timeout=5).get("status") == "ok")
        except (OSError, ValueError, RuntimeError, urllib.error.URLError):
            return False

    def models(self) -> list[dict[str, Any]]:
        return list(self.request("/models", timeout=30).get("data", []))

    def chat(self, model: str, messages: list[dict[str, Any]], **more: Any) -> dict[str, Any]:
        # Half an hour: a long prompt on a CPU takes minutes before the answer starts.
        found: dict[str, Any] = self.request(
            "/v1/chat/completions", {"model": model, "messages": messages, **more}, timeout=1800
        )
        return found
