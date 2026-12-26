"""Which HTTP failures mean nothing was sent, and which leave the outcome unknown."""

from __future__ import annotations

import httpx

_LIBS = [httpx]
try:  # Starlette's TestClient is built on httpx2; production uses httpx.
    import httpx2

    _LIBS.append(httpx2)
except ImportError:  # pragma: no cover
    pass

TRANSPORT_ERRORS: tuple[type[Exception], ...] = tuple(lib.TransportError for lib in _LIBS)
# No connection was made, so the other side never saw the request. Every other transport error can follow a request
# that arrived: a read timeout, a reset, a broken write.
NOT_SENT_ERRORS: tuple[type[Exception], ...] = tuple(
    e for lib in _LIBS for e in (lib.ConnectError, lib.ConnectTimeout, lib.PoolTimeout, lib.UnsupportedProtocol))


def refused(status: int) -> bool:
    """A 4xx that means nothing was done. Not 408 (gave up waiting) or 409 (perhaps an earlier attempt is running)."""
    return 400 <= status < 500 and status not in {408, 409}
