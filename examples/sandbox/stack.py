"""The whole channel stack wired together on mocks: WhatsApp, widget, OTP by SMS, Razorpay, helpdesk."""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Any

from fastapi.testclient import TestClient

from verita_agent import Copilot, DirectorySource, KnowledgeSource, ModelProvider, RequestSource, TicketSource
from verita_agent.provider import FunctionProvider
from verita_api.app import ApiKey, hash_key
from verita_channels import (
    ConversationService,
    EmailOutbox,
    InMemoryThreadStore,
    MemoryOutbox,
    MockEmailSender,
    OtpService,
    RecordingSms,
    ServiceWindow,
    SmsOutbox,
    WhatsAppClient,
    WhatsAppOutbox,
    create_channel_app,
    issue_widget_token,
    sign_email,
)
from verita_channels.whatsapp_mock import MockWhatsApp
from verita_channels.whatsapp_mock import build_app as build_wa
from verita_connectors.payments import customer_message
from verita_connectors.payments.webhook_router import RazorpayEvent, RazorpayEvents, build_razorpay_router
from verita_disputes import Notices, NoticeTemplates
from verita_disputes.autonomy import Thresholds
from verita_workspace import WorkspaceSettings, create_workspace_app

from . import ROOT, TENANT, World, build_world
from .simulated_model import SimulatedModel

WIDGET_SECRET = "widget-secret-for-dev-only"
VERIFY_TOKEN = "verify-me"
EMAIL_SECRET = "email-inbound-secret-dev"
_MAIL_IDS = itertools.count(1)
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
    mail: Any = None  # MockEmailSender
    idp: Any = None  # MockIdp when built with sso=True

    def email(self, sender: str, text: str, *, subject: str = "Help", authenticated: bool = True,
              message_id: str | None = None, in_reply_to: str = "", timestamp: int | None = None,
              secret: str = "") -> Any:
        """Post a signed inbound email the way the mail provider would."""
        import json

        mid = message_id or f"<in-{next(_MAIL_IDS)}@{sender.rpartition('@')[2]}>"
        auth = {"dkim": "pass", "dkim_domain": sender.rpartition("@")[2], "spf": "pass", "dmarc": "pass"} \
            if authenticated else {"dkim": "fail", "spf": "softfail", "dmarc": "fail"}
        raw = json.dumps({"message_id": mid, "from": f"Customer <{sender}>", "to": "support@acme-lending.example",
                          "subject": subject, "text": text, "in_reply_to": in_reply_to, "auth": auth}).encode()
        ts, sig = sign_email(raw, secret or EMAIL_SECRET, timestamp)
        return self.client.post("/webhooks/email", content=raw,
                                headers={"X-Verita-Timestamp": ts, "X-Verita-Signature": sig})


def _doc_store(pg_dsn: str | None) -> Any:
    if not pg_dsn:
        return None
    from verita_ledger import PostgresDocStore

    return PostgresDocStore(pg_dsn)


def build_stack(provider: ModelProvider | None = None, *, tenant: str = TENANT, pg_dsn: str | None = None,
                reuse: Stack | None = None, copilot_provider: ModelProvider | None = None,
                sso: bool = False, key_login: bool = True, dispute_clock: Any = None,
                autonomy_samples: int = 200, embedder: Any = None, audit: Any = None,
                portal: Any = None, assistant_money: bool = False,
                dispute_role: str = "originator_bank") -> Stack:
    """The full channel stack. With `pg_dsn`, all state lives in Postgres; `reuse` keeps the previous stack's
    mock providers (WhatsApp, SMS, Razorpay, directory, helpdesk) to simulate restarting the servers."""
    world = build_world(provider or FunctionProvider(SimulatedModel()), payments="razorpay", tenant=tenant,
                        pg_dsn=pg_dsn, reuse=reuse.world if reuse else None, dispute_clock=dispute_clock,
                        embedder=embedder, audit=audit, portal=portal, assistant_money=assistant_money,
                        dispute_role=dispute_role)
    wa_state = reuse.whatsapp if reuse else MockWhatsApp()
    window = reuse.window if reuse else ServiceWindow()
    wa = WhatsAppClient("PNID", wa_state.token, base_url="http://testserver",
                        client=TestClient(build_wa(wa_state)), window=window)
    sms = reuse.sms if reuse else RecordingSms()
    conv_store: Any = None
    otp_store: Any = None
    outbox_store: Any = None
    threads: Any = InMemoryThreadStore()
    if pg_dsn:
        from verita_channels.stores import (
            PostgresConversationStore,
            PostgresOtpStore,
            PostgresOutboxStore,
            PostgresThreadStore,
        )

        conv_store = PostgresConversationStore(pg_dsn, tenant)
        otp_store = PostgresOtpStore(pg_dsn, tenant)
        outbox_store = PostgresOutboxStore(pg_dsn, tenant)
        threads = PostgresThreadStore(pg_dsn, tenant)
    mail = reuse.mail if reuse else MockEmailSender()
    otp = OtpService(sms, brand="Acme Lending", store=otp_store)
    widget_outbox = MemoryOutbox(outbox_store)
    service = ConversationService(
        tenant_id=tenant, runtime=world.runtime, otp=otp, phone_of=world.directory.phone_of,
        outboxes={"whatsapp": WhatsAppOutbox(wa), "widget": widget_outbox,
                  "email": EmailOutbox(mail, threads, brand="Acme Lending"), "sms": SmsOutbox(sms)},
        whatsapp_customer=world.directory.customer_by_phone, email_customer=world.directory.customer_by_email,
        email_of=world.directory.email_of,
        store=conv_store,
    )

    disputes = world.disputes
    notices = disputes.notices = Notices(
        tenant_id=tenant, gateway=world.gateway, store=disputes.store, messenger=service,
        templates=NoticeTemplates.load(ROOT / "policies" / "notices" / "dispute-outcomes.yaml", disputes.tat,
                                       grievance_contact="grievance@acme-lending.example"))

    def update_case(ev: RazorpayEvent, request: Any) -> None:
        if (snap := ev.snapshot) is not None:
            world.disputes.provider_event(snap.name, snap.data,
                                          refund_failed=ev.refund_id if ev.refund_failed else None,
                                          request_id=request.request.request_id if request else None)

    def tell_customer(ev: RazorpayEvent, request: Any) -> None:
        if ev.refund is None:
            return
        known = world.disputes.sources.records
        if ev.event != "refund.failed" and any(r.status == "refund_failed" and r.raw.get("refund_id") == ev.refund_id
                                               for r in known):
            return  # an older event that came late; the customer already heard that it failed
        text = customer_message(ev.event, ev.amount)
        target = service.store.target(ev.refund_id)
        if request is not None and target is not None and any(
                notices.will_tell(c, request.request.request_id, *target)
                for c in disputes.store.cases(tenant) if any(h["event"] == "reopened" for h in c.history)):
            text = None  # the message about their case says it
        service.on_reference_event(ev.refund_id, text,
                                   alert_team=ev.event == "refund.failed", alert_flags=["money_at_risk"],
                                   evidence={"provider": "razorpay", "event": ev.event, "refund_id": ev.refund_id,
                                             "status": ev.refund.get("status"),
                                             "speed_processed": ev.refund.get("speed_processed")})

    webhook_events: Any = None
    if pg_dsn:
        from verita_ledger import PostgresWebhookEvents

        webhook_events = PostgresWebhookEvents(pg_dsn)
    razorpay_route = build_razorpay_router(
        world.razorpay.webhook_secret, RazorpayEvents(world.gateway, tenant, [update_case, tell_customer]),
        webhook_events)

    app = create_channel_app(
        service, widget_secret=WIDGET_SECRET, whatsapp_verify_token=VERIFY_TOKEN,
        whatsapp_app_secret=wa_state.app_secret, widget_outbox=widget_outbox, on_whatsapp_inbound=window.touch,
        extra_routers=[razorpay_route],
        demo_token=issue_widget_token(tenant, "cust_asha", WIDGET_SECRET, ttl_seconds=8 * 3600),
        email_secret=EMAIL_SECRET, email_threads=threads,
    )
    def on_review(tenant_id: str, request_id: str, approved: bool, token: str | None) -> bool:
        return service.on_review(request_id, approved=approved, token=token)

    def on_reconciled(tenant_id: str, request_id: str, happened: bool) -> bool:
        rec = world.gateway.get(tenant_id, request_id)
        if happened and rec.request.action == "refund_payment" and hasattr(world.toolbox.connectors["refund_payment"],
                                                                           "happened"):
            world.toolbox.connectors["refund_payment"].happened(rec.request.args)
        return service.on_reconciled(request_id, happened=happened)

    w = world
    copilot = Copilot(
        tenant_id=tenant, directory=w.directory, helpdesk=w.helpdesk, retriever=w.toolbox.knowledge, gateway=w.gateway,
        company="Acme Lending", provider=copilot_provider, commitments=("refund", "prepay"),
        sources=[DirectorySource(w.directory), TicketSource(w.helpdesk, w.directory.customer_by_email),
                 RequestSource(w.gateway, tenant), KnowledgeSource(w.toolbox.knowledge)])
    idp, oidc = None, None
    if sso:
        from verita_workspace.oidc import OidcClient, OidcConfig
        from verita_workspace.oidc_mock import MockIdp
        from verita_workspace.oidc_mock import build_app as build_idp

        idp = MockIdp()
        oidc = OidcClient(OidcConfig(
            issuer=idp.issuer, client_id=idp.client_id, client_secret=idp.client_secret,
            redirect_uri="http://testserver/workspace/sso/callback", tenant_id=tenant,
            role_map={"verita-reviewers": {"reviewer"}, "verita-admins": {"reviewer", "admin"}}),
            http=TestClient(build_idp(idp)))
    workspace = create_workspace_app(WorkspaceSettings(
        copilot=copilot, oidc=oidc, allow_key_login=key_login, disputes=world.disputes,
        autonomy_thresholds=Thresholds(min_samples=autonomy_samples),
        gateway=world.gateway, evidence=world.evidence, secret_key="workspace-secret-dev-only",
        api_keys={hash_key(k): ApiKey(tenant, who, frozenset(scopes)) for k, (who, scopes) in WORKSPACE_KEYS.items()},
        proposal_store=_doc_store(pg_dsn), on_review=on_review, on_reconciled=on_reconciled,
        segment_by={"refund_payment": ["profile.standing"]},
        secure_cookies=False,
    ))
    app.mount("/workspace", workspace)
    return Stack(world, service, app, TestClient(app), wa_state, sms, window, otp, widget_outbox, workspace, mail, idp)
