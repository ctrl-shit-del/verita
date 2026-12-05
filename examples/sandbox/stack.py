"""The whole channel stack wired together on mocks: WhatsApp, widget, OTP by SMS, Razorpay, helpdesk."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi.testclient import TestClient

from verita_agent import ModelProvider
from verita_agent.provider import FunctionProvider
from verita_api.app import ApiKey, hash_key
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
from verita_workspace import WorkspaceSettings, create_workspace_app

from . import TENANT, World, build_world
from .simulated_model import SimulatedModel

WIDGET_SECRET = "widget-secret-for-dev-only"
VERIFY_TOKEN = "verify-me"
# Dev-only workspace keys: one reviewer with an approval limit, two admins (so two-person publish can be shown).
WORKSPACE_KEYS = {"rev-maya-dev": ("maya@acme", {"reviewer"}), "adm-ravi-dev": ("ravi@acme", {"reviewer", "admin"}),
                  "adm-neha-dev": ("neha@acme", {"reviewer", "admin"}), "agent-dev": ("support-bot", {"agent"})}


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
    workspace: Any = None


def build_stack(provider: ModelProvider | None = None, *, tenant: str = TENANT, pg_dsn: str | None = None,
                reuse: Stack | None = None) -> Stack:
    """The full channel stack. With `pg_dsn`, all state lives in Postgres; `reuse` keeps the previous stack's
    mock providers (WhatsApp, SMS, Razorpay, directory, helpdesk) to simulate restarting the servers."""
    world = build_world(provider or FunctionProvider(SimulatedModel()), payments="razorpay", tenant=tenant,
                        pg_dsn=pg_dsn, reuse=reuse.world if reuse else None)
    wa_state = reuse.whatsapp if reuse else MockWhatsApp()
    window = reuse.window if reuse else ServiceWindow()
    wa = WhatsAppClient("PNID", wa_state.token, base_url="http://testserver",
                        client=TestClient(build_wa(wa_state)), window=window)
    sms = reuse.sms if reuse else RecordingSms()
    conv_store: Any = None
    otp_store: Any = None
    outbox_store: Any = None
    if pg_dsn:
        from verita_channels.stores import PostgresConversationStore, PostgresOtpStore, PostgresOutboxStore

        conv_store = PostgresConversationStore(pg_dsn, tenant)
        otp_store = PostgresOtpStore(pg_dsn, tenant)
        outbox_store = PostgresOutboxStore(pg_dsn, tenant)
    otp = OtpService(sms, brand="Acme Lending", store=otp_store)
    widget_outbox = MemoryOutbox(outbox_store)
    service = ConversationService(
        tenant_id=tenant, runtime=world.runtime, otp=otp, phone_of=world.directory.phone_of,
        outboxes={"whatsapp": WhatsAppOutbox(wa), "widget": widget_outbox},
        whatsapp_customer=world.directory.customer_by_phone, store=conv_store,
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
        demo_token=issue_widget_token(tenant, "cust_asha", WIDGET_SECRET, ttl_seconds=8 * 3600),
    )
    def on_review(tenant_id: str, request_id: str, approved: bool, token: str | None) -> bool:
        return service.on_review(request_id, approved=approved, token=token)

    workspace = create_workspace_app(WorkspaceSettings(
        gateway=world.gateway, evidence=world.evidence, secret_key="workspace-secret-dev-only",
        api_keys={hash_key(k): ApiKey(tenant, who, frozenset(scopes)) for k, (who, scopes) in WORKSPACE_KEYS.items()},
        on_review=on_review, approval_limits={"maya@acme": 15000}, segment_by={"refund_payment": ["profile.standing"]},
        secure_cookies=False,
    ))
    app.mount("/workspace", workspace)
    return Stack(world, service, app, TestClient(app), wa_state, sms, window, otp, widget_outbox, workspace)
