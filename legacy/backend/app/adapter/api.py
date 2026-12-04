from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.adapter.core import MockCoreBankingAdapter

router = APIRouter(prefix="/core", tags=["mock-core"])
adapter = MockCoreBankingAdapter()


class Params(BaseModel):
    params: dict = {}


@router.get("/accounts/{account_id}")
def get_account_profile(account_id: str):
    try:
        return adapter.get_account_profile(account_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/accounts/{account_id}/reverse-fee")
def reverse_fee(account_id: str, body: Params):
    return adapter.reverse_fee(account_id, body.params)


@router.post("/accounts/{account_id}/adjust-credit-limit")
def adjust_credit_limit(account_id: str, body: Params):
    return adapter.adjust_credit_limit(account_id, body.params)


@router.post("/accounts/{account_id}/replacement-card")
def issue_replacement_card(account_id: str, body: Params):
    return adapter.issue_replacement_card(account_id, body.params)
