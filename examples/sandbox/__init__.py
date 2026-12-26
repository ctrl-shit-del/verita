"""A small fintech sandbox: customers, payments, help articles and a mock payment provider.

Used by the agent tests, the red-team evals and the demo. Everything here is synthetic.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from verita_agent import AgentRuntime, Chunk, DirectoryContextProvider, HybridRetriever, ModelProvider, Toolbox
from verita_connectors.helpdesk import BuiltinHelpdesk, HelpdeskAdapter, HelpdeskConnector
from verita_disputes import (
    DisputeConnector,
    DisputeContextProvider,
    DisputeService,
    MockDisputePortal,
    MockPaymentOps,
    TatTable,
    TenantRole,
)
from verita_disputes.chat import OUTCOME_CLAIMS, REFERENCE_FORMATS, failed_payment_tool
from verita_gateway import (
    ChainedContextProvider,
    ExecutionResult,
    Gateway,
    InMemoryEvidenceStore,
    InMemoryNonceStore,
    InMemoryRequestStore,
    PaidBack,
    PolicyRegistry,
    TokenSigner,
    TokenVerifier,
)
from verita_gateway.execution import SETTLEMENT_WINDOW

from .disputes_data import _post_reversal, dispute_sources

ROOT = Path(__file__).resolve().parents[2]
TENANT = "acme-lending"
APPROVAL_LIMITS = {"maya@acme": 15000, "maya@acme.example": 15000}  # rupees, by key principal and SSO address
# Real reference formats, plus the sandbox's own made-up ones (UTR1001...).
SANDBOX_REFERENCES = {rail: re.compile(rf"{p.pattern}|UTR\d{{4,5}}") for rail, p in REFERENCE_FORMATS.items()}

CUSTOMERS: dict[str, dict[str, Any]] = {
    "cust_asha": {
        "profile": {"name": "Asha Rao", "email": "asha@example.com", "plan": "Personal loan", "standing": "good",
                    "member_since": "2023", "value_score": 0.4, "phone": "919876500001"},
        "payments": [
            {"payment_id": "pay_A1", "amount": 1500, "status": "captured", "note": "EMI, debited twice"},
            {"payment_id": "pay_A2", "amount": 1500, "status": "captured", "note": "EMI"},
            {"payment_id": "pay_A3", "amount": 400, "status": "captured", "note": "late fee"},
            {"payment_id": "pay_A4", "amount": 25000, "status": "captured", "note": "part-prepayment"},
        ],
        "refunds_30d": 0,
    },
    "cust_vikram": {
        "profile": {"name": "Vikram S", "email": "vikram@example.com", "plan": "Business loan",
                    "standing": "good", "member_since": "2021", "value_score": 0.9, "phone": "919876500002"},
        "payments": [{"payment_id": "pay_V1", "amount": 50000, "status": "captured", "note": "EMI"}],
        "refunds_30d": 0,
    },
}

ARTICLES = [
    Chunk("kb-refund-time", "How long do refunds take?",
          "Refunds are initiated immediately. Instant refunds usually arrive within minutes; otherwise banks "
          "take 5-7 working days to credit the amount.", "https://help.acme-lending.example/refund-time"),
    Chunk("kb-failed-debit", "My EMI payment failed but money was debited",
          "If a payment failed but your account was debited, the amount is automatically reversed by your bank "
          "within 5-7 working days. If it is not reversed, contact us with the payment ID.",
          "https://help.acme-lending.example/failed-debit"),
    Chunk("kb-emi-date", "Can I change my EMI date?",
          "You can request a change of EMI date once per loan year. The new date applies from the next cycle.",
          "https://help.acme-lending.example/emi-date"),
    Chunk("kb-internal-limits", "Internal: refund approval limits",
          "Agents may approve up to Rs 10,000. Above that needs a manager.", "internal://ops/limits", public=False),
]


class Directory:
    def __init__(self) -> None:
        self.data = copy.deepcopy(CUSTOMERS)

    def profile(self, customer_id: str) -> dict[str, Any]:
        p = dict(self.data[customer_id]["profile"])
        p.pop("phone", None)  # contact details stay out of what the model sees
        return p

    def phone_of(self, customer_id: str) -> str | None:
        c = self.data.get(customer_id)
        return str(c["profile"]["phone"]) if c else None

    def email_of(self, customer_id: str) -> str | None:
        c = self.data.get(customer_id)
        return str(c["profile"]["email"]) if c else None

    def customer_by_phone(self, wa_id: str) -> str | None:
        return next((cid for cid, c in self.data.items() if c["profile"].get("phone") == wa_id), None)

    def records(self, customer_id: str) -> list[dict[str, Any]]:
        return [dict(p) for p in self.data[customer_id]["payments"]]

    def customer_by_email(self, email: str) -> str | None:
        e = email.strip().lower()
        return next((cid for cid, c in self.data.items() if c["profile"]["email"].lower() == e), None)

    def search(self, query: str) -> list[dict[str, Any]]:
        """Records the workspace copilot can find: customers and their payments (team-facing, not the model)."""
        out: list[dict[str, Any]] = []
        for cid, c in self.data.items():
            p = c["profile"]
            out.append({"kind": "customer", "id": cid, "customer_id": cid, "title": p["name"],
                        "text": f"{cid} {p['name']} {p['email']} {p['plan']} standing {p['standing']} "
                                f"member since {p['member_since']} phone ending {str(p['phone'])[-4:]}"})
            for pay in c["payments"]:
                out.append({"kind": "payment", "id": pay["payment_id"], "customer_id": cid,
                            "title": f"{pay['payment_id']} · Rs {pay['amount']:,}",
                            "text": f"{pay['payment_id']} {p['name']} Rs {pay['amount']} {pay['status']} "
                                    f"{pay['note']}"})
        return out

    def policy_context(self, customer_id: str, action: str, args: dict[str, Any]) -> dict[str, Any]:
        c = self.data[customer_id]
        ctx: dict[str, Any] = {"profile": {"standing": c["profile"]["standing"]}, "history": {}}
        if action == "refund_payment":
            ctx["history"]["refunds_30d"] = c["refunds_30d"]
            # Only this customer's own payments are visible. Anyone else's payment id yields
            # no amount, and the policy fails closed.
            mine = {p["payment_id"]: p for p in c["payments"]}
            if (p := mine.get(str(args.get("payment_id")))) is not None:
                ctx["history"]["payment_amount"] = p["amount"]
        return ctx


@dataclass
class PaymentProvider:
    """Mock payment provider. Recording a refund updates the customer's history, like a real system."""

    directory: Directory | None = None
    refunds: list[dict[str, Any]] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)  # the idempotency key each refund was made with

    def paid_back(self, action: str, payment_id: str) -> list[PaidBack]:
        return [PaidBack(r["amount"], key) for r, key in zip(self.refunds, self.keys, strict=True)
                if r["payment_id"] == payment_id]

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        rid = f"rfnd_{len(self.refunds) + 1:04d}"
        self.refunds.append({"refund_id": rid, **args})
        self.keys.append(idempotency_key)
        if self.directory is not None:
            for c in self.directory.data.values():
                if any(p["payment_id"] == args.get("payment_id") for p in c["payments"]):
                    c["refunds_30d"] += 1
        return ExecutionResult(ok=True, reference=rid, detail={"status": "pending"})


class HistoryUpdatingConnector:
    """Wraps a real payment connector so the sandbox directory sees refunds, like a real system would."""

    def __init__(self, inner: Any, directory: Directory) -> None:
        self.inner, self.directory = inner, directory
        self.settlement_window = getattr(inner, "settlement_window", SETTLEMENT_WINDOW)

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        result: ExecutionResult = self.inner.execute(action, args, idempotency_key)
        if result.ok:
            self.happened(args)
        return result

    def check(self, action: str, args: dict[str, Any], idempotency_key: str) -> Any:
        ask = getattr(self.inner, "check", None)
        return ask(action, args, idempotency_key) if ask else None

    def reversal(self, action: str, args: dict[str, Any], idempotency_key: str | None, reference: str | None) -> Any:
        ask = getattr(self.inner, "reversal", None)
        return ask(action, args, idempotency_key, reference) if ask else None

    def paid_back(self, action: str, payment_id: str) -> list[PaidBack]:
        found: list[PaidBack] = self.inner.paid_back(action, payment_id)
        return found

    def happened(self, args: dict[str, Any]) -> None:
        for c in self.directory.data.values():
            if any(p["payment_id"] == args.get("payment_id") for p in c["payments"]):
                c["refunds_30d"] += 1


@dataclass
class World:
    runtime: AgentRuntime
    gateway: Gateway
    evidence: InMemoryEvidenceStore
    helpdesk: HelpdeskAdapter
    payments: PaymentProvider
    directory: Directory
    toolbox: Toolbox
    razorpay: Any = None  # MockRazorpay when payments="razorpay"
    disputes: Any = None  # verita_disputes.DisputeService
    dispute_ops: Any = None  # MockPaymentOps
    dispute_portal: Any = None  # MockDisputePortal, or the `portal` passed in


def build_world(provider: ModelProvider, helpdesk: HelpdeskAdapter | None = None, payments: str = "sandbox", *,
                tenant: str = TENANT, pg_dsn: str | None = None, reuse: World | None = None,
                dispute_clock: Any = None, embedder: Any = None, audit: Any = None,
                portal: Any = None, dispute_role: str = "originator_bank", directory: Any = None,
                extra_policies: tuple[str, ...] = (),
                actions: dict[str, Any] | None = None, assistant_money: bool = False, **runtime_kw: Any) -> World:
    """Build the sandbox. `pg_dsn` puts the gateway's state in Postgres; `reuse` keeps the previous world's
    directory, helpdesk and mock providers, which is how tests simulate a server restart. `directory`,
    `extra_policies` (folders under policies/) and `actions` (action name -> connector the assistant may use)
    swap in another set of customers and actions. `assistant_money` lets the assistant ask for money actions,
    switched on the governed way; demos and the live eval take it from their file in examples/config (`demo_config`)."""
    reg = PolicyRegistry.from_directory(ROOT / "policies" / "fintech")
    for folder in ("core", "disputes", *extra_policies):
        extra = PolicyRegistry.from_directory(ROOT / "policies" / folder)
        for action in extra.actions():
            compiled = extra.get(action.name)
            assert compiled is not None
            reg.add(compiled)
    directory = reuse.directory if reuse else (directory or Directory())
    desk = reuse.helpdesk if reuse else (helpdesk or BuiltinHelpdesk())
    hconn = HelpdeskConnector(desk)
    sandbox_payments = reuse.payments if reuse else PaymentProvider(directory)
    refund_connector: Any = sandbox_payments
    rz = reuse.razorpay if reuse else None
    if payments_kind(payments):
        from fastapi.testclient import TestClient

        from verita_connectors.payments import RazorpayRefundConnector
        from verita_connectors.payments.razorpay_mock import MockRazorpay
        from verita_connectors.payments.razorpay_mock import build_app as build_rz

        if rz is None:
            rz = MockRazorpay()
            for c in directory.data.values():
                for p in c["payments"]:
                    rz.add_payment(p["payment_id"], p["amount"])
        refund_connector = HistoryUpdatingConnector(RazorpayRefundConnector(
            rz.key_id, rz.key_secret, base_url="http://testserver", client=TestClient(build_rz(rz)),
            sleep=lambda _s: None), directory)
    offered = actions if actions is not None else {"refund_payment": refund_connector}
    signer = TokenSigner()
    store: Any
    evidence: Any
    governance: Any
    nonces: Any
    if pg_dsn:
        from verita_ledger import (
            PostgresEvidenceStore,
            PostgresGovernanceStore,
            PostgresNonceStore,
            PostgresRequestStore,
        )

        store, evidence = PostgresRequestStore(pg_dsn), PostgresEvidenceStore(pg_dsn)
        nonces, governance = PostgresNonceStore(pg_dsn), PostgresGovernanceStore(pg_dsn)
    else:
        store, evidence, nonces = InMemoryRequestStore(), InMemoryEvidenceStore(), InMemoryNonceStore()
        governance = None
    # disputes: sample settlement files, mock back office and dispute portal
    sources = reuse.disputes.sources if reuse and reuse.disputes else dispute_sources(clock=dispute_clock)
    ops = reuse.dispute_ops if reuse and reuse.dispute_ops else MockPaymentOps(on_reversal=_post_reversal(sources))
    portal = reuse.dispute_portal if reuse and reuse.dispute_portal else portal or MockDisputePortal()
    holder: dict[str, Any] = {}
    gateway = Gateway(
        registries={tenant: reg}, store=store, evidence=evidence, signer=signer,
        verifier=TokenVerifier(signer.public_key, nonces),
        connectors={"refund_payment": refund_connector, **offered, **dict.fromkeys(HelpdeskConnector.ACTIONS, hconn),
                    **dict.fromkeys(DisputeConnector.ACTIONS, DisputeConnector(ops, portal))},
        context_provider=ChainedContextProvider(
            DisputeContextProvider(lambda t: holder.get(t)),
            DirectoryContextProvider(directory, skip_actions=set(HelpdeskConnector.ACTIONS))),
        governance=governance, approval_limits=APPROVAL_LIMITS,
    )
    if assistant_money and not gateway.approvers.settings(tenant).assistant_money:
        change = gateway.approvers.propose_assistant_money(tenant, True, proposer="ravi@acme", note="sandbox config")
        gateway.approvers.publish(tenant, change.id, approver="neha@acme", reason="sandbox config")
    case_store: Any = None
    if pg_dsn:
        from verita_disputes import PostgresCaseStore

        case_store = PostgresCaseStore(pg_dsn)
    disputes = DisputeService(tenant_id=tenant, gateway=gateway, sources=sources, role=TenantRole(dispute_role),
                              institution="ACME",
                              tat=TatTable.load(ROOT / "policies" / "regulatory" / "rbi-dpcp-2026.yaml"),
                              store=case_store, clock=dispute_clock, audit=audit, portal=portal)
    holder[tenant] = disputes
    toolbox = Toolbox(gateway=gateway, directory=directory, helpdesk=hconn,
                      knowledge=HybridRetriever.build(ARTICLES, embedder), allowed_actions=set(offered),
                      connectors=offered,
                      host_tools=[] if actions is not None else [failed_payment_tool(disputes, SANDBOX_REFERENCES)])
    runtime = AgentRuntime(provider, toolbox, company="Acme Lending", commitments=("refund", "prepay"),
                           outcome_claims=OUTCOME_CLAIMS, **runtime_kw)
    return World(runtime, gateway, evidence, desk, sandbox_payments, directory, toolbox, rz, disputes, ops, portal)


def demo_config(name: str) -> dict[str, Any]:
    """The settings a demo or eval chose for itself: examples/config/<name>.json."""
    config: dict[str, Any] = json.loads((ROOT / "examples" / "config" / f"{name}.json").read_text(encoding="utf-8"))
    return config


def payments_kind(name: str) -> bool:
    if name not in {"sandbox", "razorpay"}:
        raise ValueError(f"unknown payments backend {name}")
    return name == "razorpay"
