from __future__ import annotations

import pytest

from verita_gateway import InMemoryNonceStore, Tier, TokenError, TokenSigner, TokenVerifier
from verita_gateway.tiers import combine

BIND = {"tenant_id": "t1", "request_id": "r1", "action": "a", "args_hash": "h"}


def _pair(ttl: int = 300) -> tuple[TokenSigner, TokenVerifier]:
    s = TokenSigner(ttl_seconds=ttl)
    return s, TokenVerifier(s.public_key, InMemoryNonceStore())


def _issue(s: TokenSigner, **kw: object) -> str:
    return s.issue(decision_id="d1", tier=0, **{**BIND, **kw})  # type: ignore[arg-type]


def test_combine_only_tightens() -> None:
    assert combine(Tier.AUTO, Tier.AUTO, Tier.AUTO) == Tier.AUTO
    assert combine(Tier.AUTO, Tier.AUTO, Tier.STEP_UP) == Tier.STEP_UP
    assert combine(Tier.APPROVAL, Tier.AUTO, Tier.AUTO) == Tier.APPROVAL
    assert combine(Tier.AUTO, Tier.ESCALATE, Tier.AUTO) == Tier.ESCALATE


def test_token_round_trip_then_single_use() -> None:
    s, v = _pair()
    t = _issue(s)
    assert v.verify_and_consume(t, **BIND).request_id == "r1"
    with pytest.raises(TokenError, match="already used"):
        v.verify_and_consume(t, **BIND)


def test_token_expiry() -> None:
    s, v = _pair(ttl=1)
    t = s.issue(decision_id="d1", tier=0, now=1000.0, **BIND)
    with pytest.raises(TokenError, match="expired"):
        v.verify_and_consume(t, now=2000.0, **BIND)


@pytest.mark.parametrize("field", ["tenant_id", "request_id", "action", "args_hash"])
def test_token_binding(field: str) -> None:
    s, v = _pair()
    t = _issue(s)
    with pytest.raises(TokenError, match="bound"):
        v.verify_and_consume(t, **{**BIND, field: "other"})


def test_token_from_another_signer_is_rejected() -> None:
    _, v = _pair()
    other, _ = _pair()
    with pytest.raises(TokenError, match="invalid"):
        v.verify_and_consume(_issue(other), **BIND)


def test_tampered_token_is_rejected() -> None:
    s, v = _pair()
    body, sig = _issue(s).split(".")
    with pytest.raises(TokenError, match="invalid"):
        v.verify_and_consume(body[:-2] + "AA." + sig, **BIND)
