"""Remembering which signed events were already handled. Shared by every provider's webhook."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Protocol


class WebhookEvents(Protocol):
    """An event counts as seen if either its body or its id was seen: the signature covers only the body, so an old
    body sent with a new id is still old. `verita_ledger.PostgresWebhookEvents` survives restarts."""

    def claim(self, tenant_id: str, provider: str, event_id: str, body_sha256: str) -> str:
        """"new": handle it now. "done": it was handled. "busy": someone else is handling it."""

    def finish(self, tenant_id: str, provider: str, body_sha256: str) -> None: ...

    def release(self, tenant_id: str, provider: str, body_sha256: str) -> None:
        """Handling failed, so the next delivery may try again."""


class InMemoryWebhookEvents:
    def __init__(self, *, busy_seconds: float = 300, clock: Callable[[], float] = time.monotonic) -> None:
        self._seen: dict[tuple[str, str, str], tuple[str, bool, float]] = {}  # -> (event id, done, claimed at)
        self._busy, self._clock, self._lock = busy_seconds, clock, threading.Lock()

    def claim(self, tenant_id: str, provider: str, event_id: str, body_sha256: str) -> str:
        with self._lock:
            now = self._clock()
            same = {k: v for k, v in self._seen.items() if k[:2] == (tenant_id, provider)
                    and (k[2] == body_sha256 or (event_id and v[0] == event_id))}
            if any(done for _, done, _ in same.values()):
                return "done"
            mine = same.get((tenant_id, provider, body_sha256))
            if same and (mine is None or now - mine[2] < self._busy):
                return "busy"
            self._seen[(tenant_id, provider, body_sha256)] = (event_id, False, now)
            return "new"

    def finish(self, tenant_id: str, provider: str, body_sha256: str) -> None:
        with self._lock:
            event_id, _, at = self._seen[(tenant_id, provider, body_sha256)]
            self._seen[(tenant_id, provider, body_sha256)] = (event_id, True, at)

    def release(self, tenant_id: str, provider: str, body_sha256: str) -> None:
        with self._lock:
            self._seen.pop((tenant_id, provider, body_sha256), None)
