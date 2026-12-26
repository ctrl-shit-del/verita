"""Settles requests nobody will finish and looks into unclear ones, on a timer, so neither waits for a page view."""

from __future__ import annotations

import logging
import random
import threading

from .execution import Gateway

log = logging.getLogger("verita.sweeper")


class Sweeper:
    """Runs `Gateway.recover_stalled` and `suggest_outcomes` for every tenant. Safe on several servers at once. It may
    ask a provider what happened, but never makes it do anything and never closes an unclear request."""

    def __init__(self, gateway: Gateway, interval: float = 60.0) -> None:
        self._gateway, self._interval = gateway, interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> int:
        settled = 0
        for tenant_id in self._gateway.tenants():
            try:
                settled += len(self._gateway.recover_stalled(tenant_id))
            except Exception as exc:  # one tenant's trouble must not stop the others, or the next round
                log.warning("sweep failed: %s", type(exc).__name__)
            try:
                self._gateway.suggest_outcomes(tenant_id)
            except Exception as exc:
                log.warning("asking providers failed: %s", type(exc).__name__)
        return settled

    def start(self) -> Sweeper:
        if self._thread is None and self._interval > 0:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="verita-sweeper", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.wait(self._interval * random.uniform(0.8, 1.2)):  # noqa: S311 (spreads servers out)
            self.run_once()
