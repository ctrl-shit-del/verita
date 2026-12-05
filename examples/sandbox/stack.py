"""The whole channel stack wired together on mocks: WhatsApp, widget, OTP by SMS, Razorpay, helpdesk."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi.testclient import TestClient

from verita_agent import ModelProvider
from verita_agent.provider import FunctionProvider
from verita_channels import (
    ConversationService,
    MemoryOutbox,
    OtpService,
    RecordingSms,
    ServiceWindow,
    WhatsAppClient,
    WhatsAppOutbox,
    create_channel_app,
    issue_widget_token,
)
from verita_channels.whatsapp_mock import MockWhatsApp
from verita_channels.whatsapp_mock import build_app as build_wa
from verita_connectors.payments import RefundEvent, customer_message
from verita_connectors.payments.webhook_router import build_razorpay_router

from . import TENANT, World, build_world
from .simulated_model import SimulatedModel

WIDGET_SECRET = "widget-secret-for-dev-only"
VERIFY_TOKEN = "verify-me"


@dataclass
class Stack:
    world: World
    service: ConversationService
    app: Any
    client: TestClient
    whatsapp: MockWhatsApp
    sms: RecordingSms
    window: ServiceWindow
    otp: OtpService
    widget_outbox: MemoryOutbox


def build_stack(provider: ModelProvider | None = None) -> Stack:
    world = build_world(provider or FunctionProvider(SimulatedModel()), payments="razorpay")
    wa_state = MockWhatsApp()
    window = ServiceWindow()
    wa = WhatsAppClient("PNID", wa_state.token, base_url="http://testserver",
                        client=TestClient(build_wa(wa_state)), window=window)
    sms = RecordingSms()
    otp = OtpService(sms, brand="Acme Lending")
    widget_outbox = MemoryOutbox()
    service = ConversationService(
        tenant_id=TENANT, runtime=world.runtime, otp=otp, phone_of=world.directory.phone_of,
        outboxes={"whatsapp": WhatsAppOutbox(wa), "widget": widget_outbox},
        whatsapp_customer=world.directory.customer_by_phone,
    )

    def on_refund(ev: RefundEvent) -> None:
        service.on_reference_event(ev.refund_id, customer_message(ev), alert_team=ev.event == "refund.failed",
                                   alert_flags=["money_at_risk"],
                                   evidence={"provider": "razorpay", "event": ev.event, "refund_id": ev.refund_id,
                                             "status": ev.status, "speed_processed": ev.speed_processed})

    app = create_channel_app(
        service, widget_secret=WIDGET_SECRET, whatsapp_verify_token=VERIFY_TOKEN,
        whatsapp_app_secret=wa_state.app_secret, widget_outbox=widget_outbox, on_whatsapp_inbound=window.touch,
        extra_routers=[build_razorpay_router(world.razorpay.webhook_secret, on_refund)],
        demo_token=issue_widget_token(TENANT, "cust_asha", WIDGET_SECRET, ttl_seconds=8 * 3600),
    )
    return Stack(world, service, app, TestClient(app), wa_state, sms, window, otp, widget_outbox)
