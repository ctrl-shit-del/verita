"""Persistence for the channel layer: conversations, the webhook watch-list, one-time-code
challenges and the widget outbox. In-memory versions for development and tests; Postgres
versions (row-level security per tenant) for anything that must survive a restart or run on
more than one server.

Concurrency: `ConversationStore.lock` serialises work on one conversation. In Postgres it is
an advisory lock, so two servers never handle the same customer's messages at the same time.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol, TypeVar

from verita_agent import Session

from .mail import Thread

SCHEMA = Path(__file__).with_name("schema.sql")
T = TypeVar("T")


# ---- serialisation -------------------------------------------------------------------------
def session_to_dict(s: Session) -> dict[str, Any]:
    return {"tenant_id": s.tenant_id, "customer_id": s.customer_id, "channel": s.channel,
            "session_id": s.session_id, "messages": s.messages, "action_times": s.action_times,
            "tried": s.tried, "pending": s.pending, "ticket_id": s.ticket_id, "handed_off": s.handed_off}


def session_from_dict(d: dict[str, Any]) -> Session:
    return Session(tenant_id=d["tenant_id"], customer_id=d["customer_id"], channel=d["channel"],
                   session_id=d["session_id"], messages=list(d.get("messages", [])),
                   action_times=[float(x) for x in d.get("action_times", [])], tried=list(d.get("tried", [])),
                   pending=dict(d.get("pending", {})), ticket_id=d.get("ticket_id"),
                   handed_off=bool(d.get("handed_off", False)))


@dataclass
class Challenge:
    phone: str
    salt: str  # hex
    digest: str  # hex
    expires: float
    attempts: int = 0


# ---- protocols -----------------------------------------------------------------------------
class ConversationStore(Protocol):
    def lock(self, channel: str, user_key: str) -> Any: ...  # context manager

    def load(self, channel: str, user_key: str) -> tuple[Session, str | None] | None: ...

    def save(self, channel: str, user_key: str, session: Session, awaiting_code_for: str | None) -> None: ...

    def watch(self, reference: str, channel: str, user_key: str) -> None: ...

    def target(self, reference: str) -> tuple[str, str] | None: ...


class OtpStore(Protocol):
    def transact(self, request_id: str,
                 fn: Callable[[Challenge | None], tuple[Challenge | None, T]]) -> T:
        """Atomically read a challenge, let fn decide the new state (None deletes), return fn's result."""


class OutboxStore(Protocol):
    def push(self, user_key: str, message: dict[str, Any]) -> None: ...

    def drain(self, user_key: str) -> list[dict[str, Any]]: ...


# ---- in-memory -----------------------------------------------------------------------------
class InMemoryConversationStore:
    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], tuple[dict[str, Any], str | None]] = {}
        self._watch: dict[str, tuple[str, str]] = {}
        self._locks: dict[tuple[str, str], threading.RLock] = {}
        self._guard = threading.Lock()

    @contextmanager
    def lock(self, channel: str, user_key: str) -> Iterator[None]:
        with self._guard:
            lk = self._locks.setdefault((channel, user_key), threading.RLock())
        with lk:
            yield

    def load(self, channel: str, user_key: str) -> tuple[Session, str | None] | None:
        row = self._rows.get((channel, user_key))
        return None if row is None else (session_from_dict(row[0]), row[1])

    def save(self, channel: str, user_key: str, session: Session, awaiting_code_for: str | None) -> None:
        self._rows[(channel, user_key)] = (session_to_dict(session), awaiting_code_for)

    def watch(self, reference: str, channel: str, user_key: str) -> None:
        self._watch[reference] = (channel, user_key)

    def target(self, reference: str) -> tuple[str, str] | None:
        return self._watch.get(reference)


class InMemoryOtpStore:
    def __init__(self) -> None:
        self._rows: dict[str, Challenge] = {}
        self._lock = threading.Lock()

    def transact(self, request_id: str, fn: Callable[[Challenge | None], tuple[Challenge | None, T]]) -> T:
        with self._lock:
            current = self._rows.get(request_id)
            new, result = fn(Challenge(**asdict(current)) if current else None)
            if new is None:
                self._rows.pop(request_id, None)
            else:
                self._rows[request_id] = new
            return result


class InMemoryOutboxStore:
    def __init__(self) -> None:
        self._q: dict[str, list[dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def push(self, user_key: str, message: dict[str, Any]) -> None:
        with self._lock:
            self._q.setdefault(user_key, []).append(message)

    def drain(self, user_key: str) -> list[dict[str, Any]]:
        with self._lock:
            return self._q.pop(user_key, [])


# ---- Postgres ------------------------------------------------------------------------------
def migrate(admin_dsn: str) -> None:
    import psycopg

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SCHEMA.read_text())


class _Pg:
    def __init__(self, dsn: str, tenant_id: str) -> None:
        self._dsn = dsn
        self.tenant_id = tenant_id

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        import psycopg

        with psycopg.connect(self._dsn) as conn, conn.transaction():
            conn.execute("SELECT set_config('verita.tenant_id', %s, true)", (self.tenant_id,))
            yield conn


def _lock_key(*parts: str) -> int:
    digest = hashlib.sha256("\x1f".join(parts).encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class PostgresConversationStore(_Pg):
    @contextmanager
    def lock(self, channel: str, user_key: str) -> Iterator[None]:
        import psycopg

        key = _lock_key(self.tenant_id, channel, user_key)
        with psycopg.connect(self._dsn, autocommit=True) as conn:
            conn.execute("SELECT pg_advisory_lock(%s)", (key,))
            try:
                yield
            finally:
                conn.execute("SELECT pg_advisory_unlock(%s)", (key,))

    def load(self, channel: str, user_key: str) -> tuple[Session, str | None] | None:
        with self._tx() as conn:
            row = conn.execute("SELECT session, awaiting_code_for FROM conversations "
                               "WHERE tenant_id = %s AND channel = %s AND user_key = %s",
                               (self.tenant_id, channel, user_key)).fetchone()
        return None if row is None else (session_from_dict(row[0]), row[1])

    def save(self, channel: str, user_key: str, session: Session, awaiting_code_for: str | None) -> None:
        from psycopg.types.json import Jsonb

        with self._tx() as conn:
            conn.execute(
                "INSERT INTO conversations (tenant_id, channel, user_key, customer_id, session, awaiting_code_for) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id, channel, user_key) DO UPDATE SET "
                "customer_id = EXCLUDED.customer_id, session = EXCLUDED.session, "
                "awaiting_code_for = EXCLUDED.awaiting_code_for, updated_at = now()",
                (self.tenant_id, channel, user_key, session.customer_id, Jsonb(session_to_dict(session)),
                 awaiting_code_for))

    def watch(self, reference: str, channel: str, user_key: str) -> None:
        with self._tx() as conn:
            conn.execute("INSERT INTO watch_refs (tenant_id, reference, channel, user_key) VALUES (%s, %s, %s, %s) "
                         "ON CONFLICT (tenant_id, reference) DO UPDATE SET channel = EXCLUDED.channel, "
                         "user_key = EXCLUDED.user_key", (self.tenant_id, reference, channel, user_key))

    def target(self, reference: str) -> tuple[str, str] | None:
        with self._tx() as conn:
            row = conn.execute("SELECT channel, user_key FROM watch_refs WHERE tenant_id = %s AND reference = %s",
                               (self.tenant_id, reference)).fetchone()
        return None if row is None else (str(row[0]), str(row[1]))


class PostgresOtpStore(_Pg):
    def transact(self, request_id: str, fn: Callable[[Challenge | None], tuple[Challenge | None, T]]) -> T:
        with self._tx() as conn:
            row = conn.execute("SELECT phone, salt, digest, expires, attempts FROM otp_challenges "
                               "WHERE tenant_id = %s AND request_id = %s FOR UPDATE",
                               (self.tenant_id, request_id)).fetchone()
            current = None if row is None else Challenge(str(row[0]), str(row[1]), str(row[2]), float(row[3]),
                                                         int(row[4]))
            new, result = fn(current)
            if new is None:
                conn.execute("DELETE FROM otp_challenges WHERE tenant_id = %s AND request_id = %s",
                             (self.tenant_id, request_id))
            else:
                conn.execute(
                    "INSERT INTO otp_challenges (tenant_id, request_id, phone, salt, digest, expires, attempts) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id, request_id) DO UPDATE SET "
                    "phone = EXCLUDED.phone, salt = EXCLUDED.salt, digest = EXCLUDED.digest, "
                    "expires = EXCLUDED.expires, attempts = EXCLUDED.attempts",
                    (self.tenant_id, request_id, new.phone, new.salt, new.digest, new.expires, new.attempts))
            return result


class PostgresOutboxStore(_Pg):
    def push(self, user_key: str, message: dict[str, Any]) -> None:
        from psycopg.types.json import Jsonb

        with self._tx() as conn:
            conn.execute("INSERT INTO widget_outbox (tenant_id, user_key, message) VALUES (%s, %s, %s)",
                         (self.tenant_id, user_key, Jsonb(message)))

    def drain(self, user_key: str) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute("DELETE FROM widget_outbox WHERE tenant_id = %s AND user_key = %s "
                                "RETURNING id, message", (self.tenant_id, user_key)).fetchall()
        return [m for _, m in sorted(rows, key=lambda r: r[0])]


class PostgresThreadStore(_Pg):
    """Email threads and the ids of inbound messages already handled (survives provider retries and restarts)."""

    def get(self, address: str) -> Thread:
        with self._tx() as conn:
            row = conn.execute("SELECT subject, last_message_id, refs FROM email_threads "
                               "WHERE tenant_id = %s AND address = %s", (self.tenant_id, address)).fetchone()
        return Thread(row[0], row[1], list(row[2])) if row else Thread()

    def put(self, address: str, thread: Thread) -> None:
        from psycopg.types.json import Jsonb

        with self._tx() as conn:
            conn.execute(
                "INSERT INTO email_threads (tenant_id, address, subject, last_message_id, refs) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (tenant_id, address) DO UPDATE SET "
                "subject = EXCLUDED.subject, last_message_id = EXCLUDED.last_message_id, refs = EXCLUDED.refs",
                (self.tenant_id, address, thread.subject, thread.last_message_id, Jsonb(thread.references[-20:])))

    def seen(self, message_id: str) -> bool:
        with self._tx() as conn:
            row = conn.execute("INSERT INTO email_seen (tenant_id, message_id) VALUES (%s, %s) "
                               "ON CONFLICT DO NOTHING RETURNING 1", (self.tenant_id, message_id)).fetchone()
        return row is None
