"""Refresh and report remote model listings without losing the last good result."""

from __future__ import annotations

import threading
import time
from typing import Any

from gateway.common import ERRORS, GatewayError, Model, Source

RETRY_SECONDS = 60


class RemoteSource(Source):
    catalog_seconds = 600
    catalog_access = "account"

    def __init__(self) -> None:
        self._catalog_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._catalog_generation = 0
        self._next_refresh = 0.0
        self._catalog_models: list[Model] = []
        self._catalog_checked_at: str | None = None
        self._catalog_error = ""

    def invalidate_catalog(self) -> None:
        """Discard the snapshot when credentials or a sign-in may have changed."""
        with self._catalog_lock:
            self._catalog_generation += 1
            self._next_refresh = 0.0
            self._catalog_models = []
            self._catalog_checked_at = None
            self._catalog_error = ""

    def discover(self) -> list[Model]:
        raise NotImplementedError

    def configured_models(self) -> list[Model]:
        return []

    def _catalog_state(self) -> str:
        if self._catalog_checked_at is None:
            return "unavailable"
        return "stale" if self._catalog_error else "fresh"

    def describe_catalog(self) -> dict[str, Any]:
        with self._catalog_lock:
            found = {"state": self._catalog_state(), "access": self.catalog_access,
                     "checked_at": self._catalog_checked_at}  # fmt: skip
            if self._catalog_error:
                found["error"] = self._catalog_error
            return found

    def _refresh(self, force: bool) -> None:
        with self._refresh_lock:
            with self._catalog_lock:
                if not force and time.monotonic() < self._next_refresh:
                    return
                generation = self._catalog_generation
            try:
                listed = self.discover()
            except (GatewayError, OSError) as exc:
                error = exc.message if isinstance(exc, GatewayError) else "the model listing could not be read"
                with self._catalog_lock:
                    if generation == self._catalog_generation:
                        self._catalog_error = error
                        self._next_refresh = time.monotonic() + RETRY_SECONDS
                        ERRORS.add(self.name, error)
            else:
                with self._catalog_lock:
                    if generation == self._catalog_generation:
                        self._catalog_models = listed
                        self._catalog_error = ""
                        self._catalog_checked_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                        self._next_refresh = time.monotonic() + self.catalog_seconds

    def models(self, force: bool = False) -> list[Model]:
        self._refresh(force)
        with self._catalog_lock:
            state = self._catalog_state()
            listed = self._catalog_models if self._catalog_checked_at else self.configured_models()
            return [m.but(catalog_state=state, catalog_access=self.catalog_access if self._catalog_checked_at
                          else "unconfirmed", catalog_checked_at=self._catalog_checked_at) for m in listed]  # fmt: skip

    def offers(self, model_id: str) -> bool | None:
        self._refresh(False)
        with self._catalog_lock:
            if self._catalog_state() != "fresh":
                return None
            return any(m.id == model_id for m in self._catalog_models)
