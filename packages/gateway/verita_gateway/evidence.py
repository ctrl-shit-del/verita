"""Tamper-evident evidence: a per-tenant hash chain plus signed checkpoints.

Each record hashes the previous record's hash, its own metadata and the SHA-256 of its
payload. Payloads live beside the chain, so personal data can be erased (crypto-shredding
style) while the chain still verifies; an erased payload is reported, not treated as
tampering.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import BaseModel

from .models import EvidenceRecord, canonical_json, sha256_hex, utcnow

GENESIS_HASH = "0" * 64


def record_hash(
    *, tenant_id: str, seq: int, kind: str, request_id: str, payload_hash: str, prev_hash: str, ts: str
) -> str:
    return sha256_hex(
        canonical_json(
            {
                "tenant_id": tenant_id,
                "seq": seq,
                "kind": kind,
                "request_id": request_id,
                "payload_hash": payload_hash,
                "prev_hash": prev_hash,
                "ts": ts,
            }
        )
    )


def build_record(tenant_id: str, seq: int, kind: str, request_id: str, payload: dict[str, Any],
                 prev_hash: str, ts: str | None = None) -> EvidenceRecord:
    ts = ts or utcnow().isoformat()
    payload_hash = sha256_hex(canonical_json(payload))
    h = record_hash(tenant_id=tenant_id, seq=seq, kind=kind, request_id=request_id,
                    payload_hash=payload_hash, prev_hash=prev_hash, ts=ts)
    return EvidenceRecord(tenant_id=tenant_id, seq=seq, kind=kind, request_id=request_id,
                          payload_hash=payload_hash, prev_hash=prev_hash, hash=h, ts=ts)


class EvidenceStore(Protocol):
    def append(self, tenant_id: str, kind: str, request_id: str, payload: dict[str, Any]) -> EvidenceRecord: ...

    def records(self, tenant_id: str) -> list[EvidenceRecord]: ...

    def payloads(self, tenant_id: str) -> dict[int, dict[str, Any]]: ...


class InMemoryEvidenceStore:
    def __init__(self) -> None:
        self._records: dict[str, list[EvidenceRecord]] = {}
        self._payloads: dict[str, dict[int, dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def append(self, tenant_id: str, kind: str, request_id: str, payload: dict[str, Any]) -> EvidenceRecord:
        with self._lock:  # serialises appends per store, so the chain cannot fork
            chain = self._records.setdefault(tenant_id, [])
            prev = chain[-1].hash if chain else GENESIS_HASH
            rec = build_record(tenant_id, len(chain) + 1, kind, request_id, payload, prev)
            chain.append(rec)
            self._payloads.setdefault(tenant_id, {})[rec.seq] = payload
            return rec

    def records(self, tenant_id: str) -> list[EvidenceRecord]:
        return list(self._records.get(tenant_id, []))

    def payloads(self, tenant_id: str) -> dict[int, dict[str, Any]]:
        return dict(self._payloads.get(tenant_id, {}))

    def erase_payload(self, tenant_id: str, seq: int) -> None:
        self._payloads.get(tenant_id, {}).pop(seq, None)


@dataclass
class VerifyReport:
    ok: bool
    checked: int
    first_bad_seq: int | None = None
    reason: str | None = None
    erased_payloads: int = 0


def verify_chain(records: list[EvidenceRecord], payloads: dict[int, dict[str, Any]] | None = None) -> VerifyReport:
    prev = GENESIS_HASH
    erased = 0
    for i, rec in enumerate(sorted(records, key=lambda r: r.seq), start=1):
        if rec.seq != i:
            return VerifyReport(False, i - 1, rec.seq, f"sequence gap: expected {i}, found {rec.seq}")
        if rec.prev_hash != prev:
            return VerifyReport(False, i - 1, rec.seq, "link broken: prev_hash does not match previous record")
        expected = record_hash(tenant_id=rec.tenant_id, seq=rec.seq, kind=rec.kind, request_id=rec.request_id,
                               payload_hash=rec.payload_hash, prev_hash=rec.prev_hash, ts=rec.ts)
        if rec.hash != expected:
            return VerifyReport(False, i - 1, rec.seq, "record hash does not match its contents")
        if payloads is not None:
            body = payloads.get(rec.seq)
            if body is None:
                erased += 1
            elif sha256_hex(canonical_json(body)) != rec.payload_hash:
                return VerifyReport(False, i - 1, rec.seq, "payload was modified after it was recorded")
        prev = rec.hash
    return VerifyReport(True, len(records), erased_payloads=erased)


class Checkpoint(BaseModel):
    tenant_id: str
    seq: int
    head_hash: str
    ts: str
    signature: str = ""

    def signing_bytes(self) -> bytes:
        return canonical_json({"tenant_id": self.tenant_id, "seq": self.seq,
                               "head_hash": self.head_hash, "ts": self.ts}).encode()


def sign_checkpoint(records: list[EvidenceRecord], tenant_id: str, key: Ed25519PrivateKey) -> Checkpoint:
    head = max(records, key=lambda r: r.seq) if records else None
    cp = Checkpoint(tenant_id=tenant_id, seq=head.seq if head else 0,
                    head_hash=head.hash if head else GENESIS_HASH, ts=utcnow().isoformat())
    cp.signature = key.sign(cp.signing_bytes()).hex()
    return cp


def verify_checkpoint(cp: Checkpoint, records: list[EvidenceRecord], pub: Ed25519PublicKey) -> bool:
    """True if the checkpoint is authentic and the chain still contains its head unchanged."""
    try:
        pub.verify(bytes.fromhex(cp.signature), cp.signing_bytes())
    except (InvalidSignature, ValueError):
        return False
    if cp.seq == 0:
        return cp.head_hash == GENESIS_HASH
    match = [r for r in records if r.seq == cp.seq]
    return bool(match) and match[0].hash == cp.head_hash
