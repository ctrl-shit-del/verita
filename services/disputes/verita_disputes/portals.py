"""Dispute portals: the network's or a partner bank's own system for complaints about payments.

Verita raises, follows and answers complaints there through `DisputePortal`. `UdirPortal` (udir.py) is one
implementation and `MockDisputePortal` another. What a portal says is shown on the case and can only make its deadline
stricter. It never decides what happened to the money: that takes the source files.
"""

from __future__ import annotations

import itertools
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel


class PortalStatus(StrEnum):
    OPEN = "open"
    PENDING = "pending"  # answered, not settled
    CLOSED = "closed"
    FAILED = "failed"  # the portal did not accept it
    UNKNOWN = "unknown"  # it used a word this adapter doesn't know


class PortalCase(BaseModel):
    """One complaint as the portal shows it."""

    portal: str
    reference: str  # the portal's own number for it
    utr: str
    rrn: str = ""
    rail: str = ""
    amount_paise: int | None = None
    status: PortalStatus = PortalStatus.OPEN
    due: datetime | None = None  # when the portal wants an answer by
    ours: bool = True  # False: someone else raised it against us
    reason: str = ""
    resolution: str = ""  # what the portal says it was closed with
    updated_at: datetime | None = None

    @property
    def is_open(self) -> bool:
        return self.status in {PortalStatus.OPEN, PortalStatus.PENDING, PortalStatus.UNKNOWN}


class DisputePortal(Protocol):
    """Raise `verita_gateway.NotSent` when nothing reached the portal, or when it refused. Any other error from a write
    counts as "it may have been accepted": the request then waits for a person and isn't sent again.

    Every write carries an idempotency key, and the same key returns the same complaint. Raising a complaint about a
    payment that already has an open one returns the open one.

    Optional: `find(idempotency_key, utr) -> PortalCase | None`, the complaint an earlier attempt made. It must raise
    when it can't tell. With it, an unclear attempt can be checked."""

    name: str

    def raise_complaint(self, *, utr: str, rail: str, amount_paise: int | None, reason: str,
                        idempotency_key: str) -> PortalCase: ...

    def get_status(self, reference: str) -> PortalCase: ...

    def respond(self, reference: str, *, text: str, idempotency_key: str) -> PortalCase: ...

    def close(self, reference: str, *, reason: str, idempotency_key: str) -> PortalCase: ...

    def list_updates(self, cursor: str = "") -> tuple[list[PortalCase], str]:
        """Complaints that are new or changed since the cursor, ours and others', and the next cursor."""


@dataclass
class MockDisputePortal:
    """In memory, for the sandbox and tests: a partner bank's dispute desk."""

    name: str = "udir"
    answer_within: timedelta | None = None
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    raised: dict[str, PortalCase] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)  # idempotency key -> reference
    said: list[tuple[str, str]] = field(default_factory=list)  # (reference, text) of every answer
    _log: list[str] = field(default_factory=list)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def raise_complaint(self, *, utr: str, rail: str, amount_paise: int | None, reason: str,
                        idempotency_key: str) -> PortalCase:
        with self._lock:
            ref = self.keys.get(idempotency_key) or next(
                (r for r, c in self.raised.items() if c.utr == utr and c.ours and c.is_open), None)
            if ref is None:
                ref = f"UDIR-{next(self._ids):06d}"
                now = self.clock()
                self._put(PortalCase(portal=self.name, reference=ref, utr=utr, rail=rail, amount_paise=amount_paise,
                                     reason=reason, updated_at=now,
                                     due=now + self.answer_within if self.answer_within else None))
            self.keys[idempotency_key] = ref
            return self.raised[ref]

    def _put(self, case: PortalCase) -> PortalCase:
        self.raised[case.reference] = case
        self._log.append(case.reference)
        return case

    def _change(self, reference: str, **changes: Any) -> PortalCase:
        return self._put(self.raised[reference].model_copy(update={**changes, "updated_at": self.clock()}))

    def get_status(self, reference: str) -> PortalCase:
        return self.raised[reference]

    def respond(self, reference: str, *, text: str, idempotency_key: str) -> PortalCase:
        with self._lock:
            if idempotency_key not in self.keys:
                self.keys[idempotency_key] = reference
                self.said.append((reference, text))
                self._change(reference, status=PortalStatus.PENDING)
            return self.raised[reference]

    def close(self, reference: str, *, reason: str, idempotency_key: str) -> PortalCase:
        with self._lock:
            if idempotency_key not in self.keys:
                self.keys[idempotency_key] = reference
                self._change(reference, status=PortalStatus.CLOSED, resolution=reason)
            return self.raised[reference]

    def list_updates(self, cursor: str = "") -> tuple[list[PortalCase], str]:
        with self._lock:
            return [self.raised[r] for r in dict.fromkeys(self._log[int(cursor or 0):])], str(len(self._log))

    def find(self, idempotency_key: str, utr: str) -> PortalCase | None:
        ref = self.keys.get(idempotency_key)
        return self.raised[ref] if ref else None

    def receive(self, case: PortalCase) -> None:
        """Someone else raises a complaint against us."""
        with self._lock:
            self._put(case.model_copy(update={"ours": False, "portal": self.name}))
