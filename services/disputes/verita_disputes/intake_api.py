"""POST /v1/cases: the chat assistant's way to report a failed payment over HTTP (install with the `api` extra).

Mount it with `Settings(routers=[build_cases_router(...)])`. Only a key with the `intake` scope can use it, and it does
what the assistant's own tool does: open or join a case for a payment in that customer's ledger, nothing else. The key's
holder says which customer is asking, so keep the key on your server.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from verita_agent import HostTool, Session, ToolError
from verita_api.app import ApiKey, authenticate


class CaseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: str = Field(min_length=1, max_length=200)
    conversation_id: str = Field(min_length=1, max_length=200)
    channel: str = Field(default="api", min_length=1, max_length=40)
    utr: str = Field(default="", max_length=64)
    rail: str = Field(default="", max_length=20)


def build_cases_router(api_keys: dict[str, ApiKey], tools: dict[str, HostTool]) -> APIRouter:
    """`tools`: per tenant, `failed_payment_tool(service)`."""
    router = APIRouter()

    @router.post("/v1/cases")
    def open_or_join(body: CaseIn, authorization: Annotated[str | None, Header()] = None) -> dict[str, Any]:
        key = authenticate(api_keys, authorization, "intake")
        tool = tools.get(key.tenant_id)
        if tool is None:
            raise HTTPException(404, "cases aren't set up for this company")
        session = Session(tenant_id=key.tenant_id, customer_id=body.customer_id, channel=body.channel,
                          session_id=body.conversation_id)
        try:
            reply = tool.handler(session, utr=body.utr, rail=body.rail)
        except ToolError as exc:
            raise HTTPException(400, str(exc)) from None
        return {**reply.data, "customer_message": reply.customer_message}

    return router
