from __future__ import annotations

from pathlib import Path
from typing import Any

from verita_gateway import (
    DecisionRequest,
    ExecutionResult,
    Gateway,
    InMemoryEvidenceStore,
    InMemoryNonceStore,
    InMemoryRequestStore,
    PolicyRegistry,
    TokenSigner,
    TokenVerifier,
)

ROOT = Path(__file__).resolve().parents[3]
POLICIES = ROOT / "policies"

GOOD = {"profile": {"standing": "good", "tenure_years": 4.2, "credit_limit": 5000},
        "history": {"fee_reversals_90d": 0, "refunds_30d": 0, "payment_amount": 2000,
                    "refunded_so_far": 0, "refundable_remaining": 100000,
                    "reversed_so_far": 0, "reversible_remaining": 100000}}


class FakeConnector:
    def __init__(self, fail: bool = False, raise_exc: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.fail = fail
        self.raise_exc = raise_exc

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        self.calls.append((action, args, idempotency_key))
        if self.raise_exc:
            raise RuntimeError("upstream timeout")
        if self.fail:
            return ExecutionResult(ok=False, error="declined")
        return ExecutionResult(ok=True, reference=f"ref_{len(self.calls)}")


class FakeContext:
    """Facts that change after the decision: unknown while deciding, `context` on every later read."""

    def __init__(self, context: dict[str, Any]) -> None:
        self.context = context
        self._decided: set[str] = set()

    def fresh_context(self, request: DecisionRequest) -> dict[str, Any] | None:
        if request.request_id not in self._decided:
            self._decided.add(request.request_id)
            return None
        return self.context


def registry() -> PolicyRegistry:
    reg = PolicyRegistry.from_directory(POLICIES / "cards")
    fintech = PolicyRegistry.from_directory(POLICIES / "fintech")
    for action in fintech.actions():
        compiled = fintech.get(action.name)
        assert compiled is not None
        reg.add(compiled)
    return reg


def make_gateway(connector: FakeConnector | None = None, context: FakeContext | None = None,
                 ttl: int = 300, limits: dict[str, float] | None = None) -> tuple[Gateway, InMemoryEvidenceStore, FakeConnector]:
    signer = TokenSigner(ttl_seconds=ttl)
    evidence = InMemoryEvidenceStore()
    conn = connector or FakeConnector()
    reg = registry()
    gw = Gateway(
        registries={"t1": reg, "t2": reg},
        store=InMemoryRequestStore(),
        evidence=evidence,
        signer=signer,
        verifier=TokenVerifier(signer.public_key, InMemoryNonceStore()),
        connectors={a.name: conn for a in reg.actions()},
        context_provider=context,
        approval_limits=limits,
    )
    return gw, evidence, conn
