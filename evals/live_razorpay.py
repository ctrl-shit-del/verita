"""Live check against Razorpay test mode: refund a test payment through the gateway, read it back, reconcile a case.

Needs RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET, and refuses anything but test keys. A payment can't be made by API alone
(Razorpay turns that on per account), so it uses a captured test payment if there is one. Otherwise it creates a test
payment link for you to pay, and the next run uses that payment.

Test mode doesn't always give a payment an RRN. The case is then opened under the payment id, and the output says so.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from verita_connectors.payments import RazorpayError, RazorpayReader, RazorpayRefundConnector
from verita_disputes import Complaint, DisputeService, Rail, Sources, TatTable, TenantRole
from verita_gateway import (
    DecisionRequest,
    Gateway,
    InMemoryEvidenceStore,
    InMemoryNonceStore,
    InMemoryRequestStore,
    PolicyRegistry,
    RequestState,
    TokenSigner,
    TokenVerifier,
)

ROOT = Path(__file__).resolve().parents[1]
IST = ZoneInfo("Asia/Kolkata")
TENANT = "live-check"
RUPEES = 1  # what is refunded each run
LOOK_BACK = 90 * 86400


class _Facts:
    """The payment itself, read from Razorpay; the customer is made up."""

    def __init__(self, reader: RazorpayReader) -> None:
        self.reader = reader

    def fresh_context(self, request: DecisionRequest) -> dict[str, Any]:
        paid = self.reader.payment(str(request.args["payment_id"]))
        return {"profile": {"standing": "good"},
                "history": {"refunds_30d": 0, "payment_amount": int(paid["amount"]) / 100}}


def _payable(reader: RazorpayReader, now: int) -> dict[str, Any] | None:
    pull = reader.start(now - LOOK_BACK, now)
    left = [p for p in reader.read(pull.payments) if p["status"] == "captured"
            and int(p["amount"]) - int(p.get("amount_refunded") or 0) >= RUPEES * 100]
    return next((p for p in left if _rrn(p)), left[0] if left else None)


def _rrn(payment: dict[str, Any]) -> str:
    return str((payment.get("acquirer_data") or {}).get("rrn") or "")


def razorpay(env: Mapping[str, str], client: httpx.Client | None = None, base_url: str | None = None) -> bool:
    key, secret = env.get("RAZORPAY_KEY_ID", "").strip(), env.get("RAZORPAY_KEY_SECRET", "").strip()
    if not key or not secret:
        print("  skipped: RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET are not set")
        return True
    if not key.startswith("rzp_test_"):
        print("  FAILED: this is not a test key (rzp_test_...). Nothing was sent.")
        return False
    where = {"base_url": base_url} if base_url else {}
    http = client or httpx.Client(timeout=20)
    conn = RazorpayRefundConnector(key, secret, client=http, speed="normal", **where)  # type: ignore[arg-type]
    reader, now = conn.reader, int(time.time())
    payment = _payable(reader, now)
    if payment is None:
        link = http.post(f"{base_url or 'https://api.razorpay.com'}/v1/payment_links/", auth=(key, secret), json={
            "amount": 10000, "currency": "INR", "description": "Verita live check"})
        if link.status_code != 200:
            print(f"  FAILED: no refundable test payment, and no payment link either (http {link.status_code})")
            return False
        print("  skipped: no captured test payment. Pay this test link with any test method, then run again: "
              f" {link.json()['short_url']}")
        return True

    signer = TokenSigner()
    evidence = InMemoryEvidenceStore()
    gw = Gateway(registries={TENANT: PolicyRegistry.from_directory(ROOT / "policies" / "fintech")},
                 store=InMemoryRequestStore(), evidence=evidence, signer=signer,
                 verifier=TokenVerifier(signer.public_key, InMemoryNonceStore()), connectors={"refund_payment": conn},
                 context_provider=_Facts(reader))
    out = gw.decide(DecisionRequest(tenant_id=TENANT, action="refund_payment", requested_by="live-check",
                                    args={"payment_id": payment["id"], "amount": RUPEES}))
    rid, token = out.decision.request_id, out.token
    if out.state is RequestState.AWAITING_APPROVAL:  # refunded before, by an earlier run
        token = gw.approve(TENANT, rid, approver="live-check-approver", reason="live check")
    if token is None:
        print(f"  FAILED: the policy said tier {int(out.decision.tier)}: {out.decision.rationale}")
        return False
    result = gw.execute(TENANT, rid, token=token, idempotency_key=rid)
    if not result.ok:
        print(f"  FAILED: {result.error}")
        return False
    back = reader.refunds_of(payment["id"])
    if result.reference not in {r["id"] for r in back}:
        print("  FAILED: the refund isn't in Razorpay's list")
        return False
    print(f"  refund of Rs {RUPEES} on {payment['id']}: {result.reference} ({result.detail['status']}), read back")

    rrn = _rrn(payment)
    if not rrn:  # only test keys get this far
        print("  test mode: no RRN, matched on payment id")
        reader = RazorpayReader(key, secret, client=http, match_on_payment_id=True, **where)  # type: ignore[arg-type]
    ref = rrn or str(payment["id"])
    sources = Sources()
    start = int(payment["created_at"])
    snap = reader.run(reader.start(start, max(int(time.time()), start)))
    report = sources.load(snap.name, snap.data)
    day = datetime.fromtimestamp(start, IST)
    sources.load("ledger.csv", ("txn_id,utr,customer_id,amount,status,posted_at,rail\n"
                                f"L1,{ref},cust_live,{int(payment['amount']) / 100:.2f},DEBIT,{day.isoformat()},upi_p2m"
                                ).encode())
    svc = DisputeService(tenant_id=TENANT, gateway=gw, sources=sources, role=TenantRole.PSP,
                         tat=TatTable.load(ROOT / "policies" / "regulatory" / "rbi-dpcp-2026.yaml"))
    case = svc.intake(Complaint(channel="app", reference="live", customer_id="cust_live"), utr=ref, rail=Rail.UPI_P2M)
    assert case.reconciliation is not None and case.recommendation is not None
    print(f"  {report.loaded} lines loaded, {len(report.quarantined)} quarantined; case {case.case_id}: "
          f"{case.reconciliation.outcome.value} ({case.reconciliation.rule}), {case.recommendation.action.value}")
    ok = case.reconciliation.rule in {"RC-11", "RC-12", "RC-13"}  # any of them: it has seen the refund
    if not ok:
        print("  FAILED: the case doesn't show the refund")
    try:
        today = datetime.now(IST).date().isoformat()
        lines = reader.run_settlement(reader.start_settlement(today))
        print(f"  settlement report for {today}: {len(lines.data.splitlines()) - 1} lines")
    except RazorpayError as exc:
        print(f"  settlement report: not available with these keys ({exc})")
    return ok
