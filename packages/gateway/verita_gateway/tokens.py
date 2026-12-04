"""Single-use, short-lived, signed decision tokens (Ed25519).

A token authorises exactly one execution of one action, with one set of arguments, for
one request in one tenant. Executors verify the signature, the binding and the expiry,
then consume the token id so it can never be used again.
"""

from __future__ import annotations

import base64
import json
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

DEFAULT_TTL_SECONDS = 300


class TokenError(Exception):
    """The token is invalid, expired, reused, or bound to something else."""


@dataclass(frozen=True)
class TokenClaims:
    jti: str
    tenant_id: str
    request_id: str
    decision_id: str
    action: str
    args_hash: str
    tier: int
    exp: int


class NonceStore(Protocol):
    def consume(self, jti: str, exp: int) -> bool:
        """Atomically mark a token id as used. Return False if it was already used."""


class InMemoryNonceStore:
    def __init__(self) -> None:
        self._used: dict[str, int] = {}
        self._lock = threading.Lock()

    def consume(self, jti: str, exp: int) -> bool:
        with self._lock:
            now = int(time.time())
            for k in [k for k, v in self._used.items() if v < now]:
                del self._used[k]
            if jti in self._used:
                return False
            self._used[jti] = exp
            return True


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class TokenSigner:
    def __init__(self, private_key: Ed25519PrivateKey | None = None, ttl_seconds: int = DEFAULT_TTL_SECONDS):
        self._key = private_key or Ed25519PrivateKey.generate()
        self.ttl_seconds = ttl_seconds

    @property
    def public_key(self) -> Ed25519PublicKey:
        return self._key.public_key()

    def issue(
        self,
        *,
        tenant_id: str,
        request_id: str,
        decision_id: str,
        action: str,
        args_hash: str,
        tier: int,
        now: float | None = None,
    ) -> str:
        claims = {
            "jti": uuid.uuid4().hex,
            "tenant_id": tenant_id,
            "request_id": request_id,
            "decision_id": decision_id,
            "action": action,
            "args_hash": args_hash,
            "tier": tier,
            "exp": int((now or time.time()) + self.ttl_seconds),
        }
        body = _b64e(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode())
        sig = _b64e(self._key.sign(body.encode("ascii")))
        return f"{body}.{sig}"


class TokenVerifier:
    def __init__(self, public_key: Ed25519PublicKey, nonces: NonceStore):
        self._pub = public_key
        self._nonces = nonces

    def verify_and_consume(
        self,
        token: str,
        *,
        tenant_id: str,
        request_id: str,
        action: str,
        args_hash: str,
        now: float | None = None,
    ) -> TokenClaims:
        try:
            body, sig = token.split(".", 1)
            self._pub.verify(_b64d(sig), body.encode("ascii"))
            raw = json.loads(_b64d(body))
            claims = TokenClaims(**raw)
        except (ValueError, InvalidSignature, TypeError) as exc:
            raise TokenError("invalid token") from exc
        if claims.exp < int(now or time.time()):
            raise TokenError("token expired")
        expected = (tenant_id, request_id, action, args_hash)
        actual = (claims.tenant_id, claims.request_id, claims.action, claims.args_hash)
        if expected != actual:
            raise TokenError("token is bound to a different tenant, request, action or arguments")
        if not self._nonces.consume(claims.jti, claims.exp):
            raise TokenError("token already used")
        return claims
