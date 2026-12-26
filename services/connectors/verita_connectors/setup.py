"""Connectors and webhook routes from environment variables, for the servers that are set up that way.

    RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET   run refunds and read their status. Only used when the server has one tenant:
                                           a connector is shared by all of them, and an account belongs to one
    RAZORPAY_WEBHOOK_SECRET                turns on POST /v1/webhooks/razorpay
    RAZORPAY_TENANT                        whose account it is; needed when the server has several tenants
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence

from fastapi import APIRouter

from verita_gateway import Connector, Gateway

from .payments.razorpay import RazorpayRefundConnector
from .payments.webhook_router import webhook_from_env
from .webhooks import WebhookEvents

log = logging.getLogger("verita")


def connectors_from_env(env: Mapping[str, str], tenants: Sequence[str]) -> dict[str, Connector]:
    key, secret = env.get("RAZORPAY_KEY_ID", "").strip(), env.get("RAZORPAY_KEY_SECRET", "").strip()
    if not key or not secret:
        return {}
    if len(tenants) != 1:
        log.warning("Razorpay keys ignored: this server has %d tenants, and one account can't serve them all",
                    len(tenants))
        return {}
    return {"refund_payment": RazorpayRefundConnector(key, secret)}


def webhooks_from_env(env: Mapping[str, str], gateway: Gateway, events: WebhookEvents) -> list[APIRouter]:
    route = webhook_from_env(env, gateway, events)
    return [route] if route else []
