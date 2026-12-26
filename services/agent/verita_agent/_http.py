"""One HTTP call to a model API: retries, backoff and a hard time limit shared by every provider.

The limit is the smaller of the provider's own timeout and whatever the runtime has left for this
customer message (`time_limit`), and it covers all attempts and waits together. Errors carry status
and error codes only, never prompts, model output or response bodies.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx

from .provider import ProviderError, ProviderTimeout, time_left

RETRY_STATUS = frozenset({408, 409, 429})
MAX_BACKOFF_SECONDS = 20.0


def _retryable(status: int) -> bool:
    return status in RETRY_STATUS or status >= 500


def _error_code(body: Any) -> str:
    err = body.get("error") if isinstance(body, dict) else None
    code = err.get("code") or err.get("status") or err.get("type") if isinstance(err, dict) else None
    return str(code)[:60] if code is not None else ""


class ModelHttp:
    def __init__(self, client: httpx.Client | None = None, *, timeout: float = 30.0, max_attempts: int = 3,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> None:
        self._client = client or httpx.Client(timeout=timeout)
        self._timeout, self._max_attempts, self._sleep, self._clock = timeout, max_attempts, sleep, clock

    def post(self, url: str, *, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
        left = time_left()
        deadline = self._clock() + (self._timeout if left is None else min(self._timeout, left))
        failure = ProviderError("no time left for a model call")
        for attempt in range(1, self._max_attempts + 1):
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            wait = min(0.5 * 2 ** (attempt - 1), MAX_BACKOFF_SECONDS)
            try:
                resp = self._client.post(url, json=body, headers=headers, timeout=remaining)
            except httpx.TransportError as exc:  # includes timeouts
                kind = ProviderTimeout if isinstance(exc, httpx.TimeoutException) else ProviderError
                failure = kind(f"model API unreachable: {type(exc).__name__}")
            else:
                parsed = self._json(resp)
                status, code = resp.status_code, _error_code(parsed)
                if status == 200 and isinstance(parsed, dict) and not parsed.get("error"):
                    return parsed
                if status == 200:  # some gateways report upstream failures inside a 200
                    status = int(code) if code.isdigit() else 502
                failure = ProviderError(f"model API returned {status}" + (f" ({code})" if code else ""),
                                        status=status, code=code)
                if not _retryable(status):
                    raise failure
                wait = self._retry_after(resp) or wait
            if attempt == self._max_attempts or self._clock() + wait >= deadline:
                break  # waiting would use up the customer's time budget
            self._sleep(wait)
        raise failure

    @staticmethod
    def _json(resp: httpx.Response) -> Any:
        try:
            return resp.json()
        except ValueError:
            return None

    @staticmethod
    def _retry_after(resp: httpx.Response) -> float | None:
        try:
            return max(0.0, float(resp.headers["retry-after"]))
        except (KeyError, ValueError):
            return None
