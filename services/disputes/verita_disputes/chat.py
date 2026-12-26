"""Report a failed payment from a conversation (install with the `chat` extra).

The tool opens or joins a dispute case; it never starts a refund. A person or an earned-autonomy policy
does that later, through the gateway.

- The payment must be a debit in this customer's own ledger. Someone else's reference gets the same answer
  as one that doesn't exist, so the tool can't be used to look up other people's payments.
- The payment type comes from the ledger when it's there, because it sets the regulatory deadline.
- Every reply is a template. "Returned to your account" needs an executed reversal or a ledger reversal line.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from verita_agent import DEFAULT_OUTCOME_CLAIMS, HostTool, Session, ToolError, ToolReply, ToolSpec
from verita_gateway import GatewayError, RequestState

from .models import Action, Case, CaseStatus, Complaint, Outcome, Payee, Rail, SourceRecord
from .service import DisputeService

_RRN = re.compile(r"[0-9]{12}")
REFERENCE_FORMATS: dict[Rail, re.Pattern[str]] = {
    Rail.UPI_P2P: _RRN, Rail.UPI_P2M: _RRN, Rail.IMPS: _RRN, Rail.ATM: _RRN,
    **dict.fromkeys((Rail.CARD_POS, Rail.CARD_NOT_PRESENT, Rail.CARD_TO_CARD),
                    re.compile(r"[0-9]{12}|[0-9]{23}")),  # RRN, or the card network's 23-digit ARN
    Rail.AEPS: _RRN,
}
# The usual outcome words plus the ways of saying "you have your money back".
OUTCOME_CLAIMS = re.compile(
    DEFAULT_OUTCOME_CLAIMS.pattern + r"|\b(refunded|reimbursed|repaid|settled|resolved)\b"
    r"|\b(money|amount|funds)\b[^.!?]{0,40}\bback\b|\bback in your (bank )?account\b", re.IGNORECASE)

_UPI = ("In your UPI app, open the payment from your history: it's the 12-digit number called \"UTR\", "
        "\"UPI Ref No.\" or \"Bank reference\", for example 412345678901.")
_WHERE = {
    Rail.UPI_P2P: _UPI, Rail.UPI_P2M: _UPI,
    Rail.IMPS: "It's the 12-digit IMPS reference in your bank's message or statement, for example 412345678901.",
    Rail.ATM: "It's the 12-digit RRN on the ATM slip or in your bank statement, for example 412345678901.",
    Rail.CARD_POS: "It's the 12-digit RRN on the card slip, or the 23-digit ARN from the merchant.",
    Rail.CARD_NOT_PRESENT: "It's the 12-digit RRN in your bank statement, or the 23-digit ARN from the merchant.",
    Rail.CARD_TO_CARD: "It's the 12-digit RRN in your bank's message or statement, for example 412345678901.",
    Rail.AEPS: "It's the 12-digit RRN on the slip from the banking agent or shop, for example 412345678901.",
}
ASK = "To look into this I need the payment's reference number. {where}"
BAD_FORMAT = "That doesn't look like a payment reference number. {where}"
NOT_FOUND = ("I couldn't find a payment with reference {utr} taken from your account. Please check the number and "
             "send it again. If it's right, tell me and I'll pass this to our team.")
ASK_RAIL = "Was payment {utr} made by UPI, IMPS or card, or was it an ATM withdrawal?"

SPEC = ToolSpec(
    "report_failed_payment",
    "Report a payment, transfer or ATM withdrawal where the customer's money left but didn't arrive, or check one "
    "they reported before. Call it even if they haven't given a reference number: it tells them where to find it. "
    "The system writes the reply; never say yourself that money was or will be returned.",
    {"utr": {"type": "string", "description": "The reference number exactly as the customer gave it (UTR or RRN)."},
     "rail": {"type": "string", "enum": [r.value for r in REFERENCE_FORMATS],
              "description": "How they paid, only if they said so."}})


def _rupees(paise: int | None) -> str:
    amount = (paise or 0) / 100
    return f"Rs {amount:,.0f}" if amount == int(amount) else f"Rs {amount:,.2f}"


def reversal_executed(service: DisputeService, case: Case) -> bool:
    """True only when this case is resolved by a reversal to the customer's account that the gateway executed."""
    return case.reversal_reaches_customer and _reversal_ran(service, case)


def _reversal_ran(service: DisputeService, case: Case) -> bool:
    if case.status is not CaseStatus.RESOLVED or case.request_id is None:
        return False
    try:
        rec = service.gateway.get(service.tenant_id, case.request_id)
    except GatewayError:
        return False
    return rec.state is RequestState.EXECUTED and rec.request.action == Action.REVERSE.value


CLOSED = {CaseStatus.RESOLVED, CaseStatus.REJECTED}


def describe(service: DisputeService, case: Case) -> tuple[str, str]:
    """(what happened, what happens next) in plain words, from the case and never from a model."""
    what, then = _describe(service, case)
    if any(h["event"] == "compensation" and h["ok"] and h.get("payee") != Payee.BENEFICIARY for h in case.history):
        then = f"We also paid you compensation for the delay. {then}"
    elif any(h["event"] == "reopened" for h in case.history) and case.status not in CLOSED:
        what = f"Money we sent back for this payment didn't reach you, so your report is open again. {what}"
    return what, then


def _describe(service: DisputeService, case: Case) -> tuple[str, str]:
    outcome = case.reconciliation.outcome if case.reconciliation else None
    due = f"{case.deadline.due:%d %b %Y}" if case.deadline else ""
    if reversal_executed(service, case):
        return "The money has been returned to your account.", "You don't need to do anything else."
    if _reversal_ran(service, case):
        return ("The money has been sent back to your bank.",
                "Your bank has to credit your account the day it receives it. Please ask them if you can't see it.")
    if outcome is Outcome.ALREADY_REVERSED:
        return ("Our records show the money was already returned to your account.",
                "Please check your statement, and tell me if you can't see it.")
    if case.status is CaseStatus.REJECTED:
        return ("We checked and the money reached the receiver, so we closed this report.",
                "If the receiver still can't see it, tell me and I'll ask our team to share the proof.")
    if case.status is CaseStatus.RESOLVED:
        return "Our team has closed this report.", "If something still looks wrong, tell me and I'll ask them."
    if outcome is Outcome.NOT_CREDITED:
        what = "The money left your account but didn't reach the receiver."
        if case.deadline and case.deadline.breached:
            return what, f"It was due back by {due}, so it's late. Our team is reviewing it."
        return what, "Our team is reviewing it" + (f". The rules say it's due back by {due}." if due else ".")
    if outcome is Outcome.CREDITED:
        return ("Our records show the money reached the receiver.",
                "Our team will confirm this before closing your report.")
    if outcome is Outcome.PENDING:
        return ("The banks haven't confirmed yet whether the money reached the receiver.",
                "We're waiting for their settlement report" + (f"; the deadline is {due}." if due else "."))
    return "The bank records for this payment don't agree with each other.", "Someone on our team is checking it."


def failed_payment_tool(service: DisputeService,
                        formats: Mapping[Rail, re.Pattern[str]] = REFERENCE_FORMATS) -> HostTool:
    def debit_of(utr: str, customer_id: str) -> SourceRecord | None:
        debits = [r for r in service.sources.for_reference(utr) if r.source == "ledger" and r.status == "debited"]
        if not customer_id or any(r.raw.get("customer_id") != customer_id for r in debits):
            return None
        return debits[0] if debits else None

    def report(session: Session, utr: str = "", rail: str = "") -> ToolReply:
        if session.tenant_id != service.tenant_id:
            raise ToolError("not available for this company")
        try:
            said = Rail(rail) if rail else None
        except ValueError:
            raise ToolError("unknown rail") from None
        if said and said not in formats:
            raise ToolError("unknown rail")
        where = _WHERE[said or Rail.UPI_P2P]
        reference = re.sub(r"[\s-]", "", utr).upper()
        if not reference:
            return ToolReply({"status": "reference_needed"}, ASK.format(where=where))
        allowed = [formats[said]] if said else list(formats.values())
        if not any(p.fullmatch(reference) for p in allowed):
            return ToolReply({"status": "reference_invalid"}, BAD_FORMAT.format(where=where))
        debit = debit_of(reference, session.customer_id)
        if debit is None:
            return ToolReply({"status": "not_found"}, NOT_FOUND.format(utr=reference))
        try:
            actual = Rail(debit.raw.get("rail", ""))
        except ValueError:
            if said is None:
                return ToolReply({"status": "rail_needed"}, ASK_RAIL.format(utr=reference))
            actual = said
        case = service.intake(Complaint(channel=session.channel, reference=session.session_id,
                                        customer_id=session.customer_id), utr=reference, rail=actual)
        what, then = describe(service, case)
        data: dict[str, Any] = {
            "case_id": case.case_id, "status": case.status.value, "outcome": what, "next_step": then,
            "due": case.deadline.due.isoformat() if case.deadline else None,
            "money_returned": reversal_executed(service, case)}
        return ToolReply(data, f"Your report about payment {reference} ({_rupees(case.amount_paise)}) is case "
                               f"{case.case_id}. {what} {then}")

    return HostTool(SPEC, report)
