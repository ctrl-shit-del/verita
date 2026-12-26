"""Dispute operations: intake -> reconcile -> clock -> recommend -> governed action -> proof.

Money decisions are deterministic: reconciliation rules (RC-x) establish what happened, recommendation
rules (RA-x) map that to an action, and the policy gateway decides who must confirm it. A language
model may help read complaints or write to customers, but never decides whether money moves.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

from verita_gateway import DecisionRequest, Gateway, GatewayError, RequestRecord, RequestState

from .audit import AuditConfig, AutonomyAudit
from .deadlines import TatTable
from .models import (
    DEFAULT_SCENARIO,
    Action,
    Case,
    CaseStatus,
    Complaint,
    Deadline,
    Funds,
    Outcome,
    Party,
    PassThrough,
    Rail,
    Recommendation,
    Reconciliation,
    Scenario,
    TenantRole,
)
from .notices import Notices
from .portals import DisputePortal, PortalCase
from .recon import Sources, return_lines
from .store import CaseStore, InMemoryCaseStore, ShadowRecord

log = logging.getLogger("verita.disputes")

ENGINE = "dispute-engine"
GOVERNED = {Action.REVERSE, Action.REJECT, Action.RAISE_PARTNER}
SIDE_ACTIONS = {"pay_compensation", "respond_partner_dispute", "close_partner_dispute"}


class DisputeError(Exception):
    pass


def recommend(case: Case) -> Recommendation:
    rec, dl = case.reconciliation, case.deadline
    assert rec is not None
    evidence = [e for f in rec.findings for e in f.evidence]
    reg = [dl.rule_id] if dl else []
    if case.international:
        return Recommendation(action=Action.ESCALATE, rule="RA-12", cites=["para 4.3", rec.rule, *evidence],
                              because="International payment: the RBI Directions cover only payments with both ends in "
                                      "India (para 4.3), so their deadlines and compensation don't apply. A person "
                                      "must handle it under the card network's or partner's own rules.")
    against = dl.obligated_party if dl and dl.regulated and not dl.ours else ""
    if case.scenario is Scenario.DEBIT_AFTER_REVOCATION and rec.outcome in {
            Outcome.NOT_CREDITED, Outcome.CREDITED, Outcome.PENDING}:
        # The files show where the money went, not whether the mandate had been revoked.
        if against:
            return Recommendation(action=Action.RAISE_PARTNER, rule="RA-8", cites=[*reg, rec.rule, *evidence],
                                  against=against, because=_owed_by_them(dl, "The customer reports a debit under a "
                                                                             "mandate they had revoked."))
        return Recommendation(action=Action.ESCALATE, rule="RA-10", cites=[*reg, rec.rule, *evidence],
                              because="Someone must check that the customer had revoked the mandate; no file shows it. "
                                      "If so, their bank is responsible for the debit"
                                      + (f" and has to settle it by {dl.due:%d %b}." if dl else "."))
    if rec.outcome is Outcome.NOT_CREDITED:
        if dl is None or not dl.regulated:
            return Recommendation(action=Action.ESCALATE, rule="RA-11", cites=[rec.rule, *evidence],
                                  because="The customer was debited and the beneficiary never credited, but no row of "
                                          "the turnaround table fits, so nobody knows who has to return the money."
                                          + (" Find out which system carried the wallet payment."
                                             if case.rail is Rail.PPI_OFF_US else ""))
        if case.funds is Funds.WITH_US:
            return Recommendation(action=Action.REVERSE, rule="RA-7", cites=[*reg, "para 4.6", rec.rule, *evidence],
                                  because="The beneficiary was never credited and the money is back with us"
                                          + (f" since {case.returned_on:%d %b}" if case.returned_on else "")
                                          + "; the customer must be credited the same day.")
        if case.funds is Funds.SENT_BACK and dl.ours:
            return Recommendation(action=Action.CLOSE, rule="RA-9", cites=[*reg, rec.rule, *evidence],
                                  because="The money has already gone back to the payer's bank, which has to credit "
                                          "the customer.")
        if case.funds is Funds.SENT_BACK:
            return Recommendation(action=Action.RAISE_PARTNER, rule="RA-8", against=Party.ORIGINATOR_BANK.value,
                                  cites=[*reg, "para 4.6", rec.rule, *evidence],
                                  because="The money went back to the payer's bank"
                                          + (f" on {case.returned_on:%d %b}" if case.returned_on else "")
                                          + ", which has to credit the customer the same day.")
        if not dl.ours:
            return Recommendation(action=Action.RAISE_PARTNER, rule="RA-8", cites=[*reg, rec.rule, *evidence],
                                  against=against, because=_owed_by_them(dl, "The customer was debited and the "
                                                                             "beneficiary never credited."))
        return Recommendation(action=Action.REVERSE, rule="RA-1", cites=[*reg, rec.rule, *evidence],
                              because="The customer was debited and the beneficiary never credited; the regulation "
                                      "requires the money back" + (f" by {dl.due:%d %b}." if dl else "."))
    if rec.outcome is Outcome.CREDITED:
        return Recommendation(action=Action.REJECT, rule="RA-2", cites=[rec.rule, *evidence],
                              because="Settlement shows the beneficiary received the money; close with the proof.")
    if rec.outcome is Outcome.ALREADY_REVERSED:
        return Recommendation(action=Action.CLOSE, rule="RA-3", cites=[rec.rule, *evidence],
                              because="The money is already back with the customer; tell them when it was posted.")
    if rec.outcome is Outcome.PENDING:
        if dl is not None and dl.days_left <= 0:
            return Recommendation(action=Action.RAISE_PARTNER, rule="RA-4b", cites=[*reg, rec.rule, *evidence],
                                  against=against,
                                  because="The outcome isn't final and the deadline is today or past; chase the "
                                          "partner through the dispute portal now.")
        return Recommendation(action=Action.WAIT, rule="RA-4a", cites=[*reg, rec.rule],
                              because="Waiting for the settlement file; the deadline isn't close yet.")
    if rec.outcome is Outcome.CONFLICT:
        return Recommendation(action=Action.ESCALATE, rule="RA-5", cites=[rec.rule, *evidence],
                              because="Sources disagree; a person must decide which one is right.")
    return Recommendation(action=Action.ESCALATE, rule="RA-6", cites=[rec.rule],
                          because="No debit found for this reference; ask the customer to check the UTR.")


def _owed_by_them(dl: Deadline | None, what: str) -> str:
    assert dl is not None
    who = dl.obligated_party.replace("_", " ")
    text = f"{what} The {who} has to settle it by {dl.due:%d %b} ({dl.reference})."
    if dl.days_late > 0:
        text += (f" It is {dl.days_late} day(s) late, and the {who} owes the "
                 f"{dl.compensation_payee.replace('_', ' ')} Rs {dl.compensation_due}.")
    return text


class DisputeService:
    def __init__(self, *, tenant_id: str, gateway: Gateway, sources: Sources, tat: TatTable, role: TenantRole,
                 store: CaseStore | None = None, clock: Callable[[], datetime] | None = None,
                 audit: AuditConfig | None = None, portal: DisputePortal | None = None,
                 institution: str = "") -> None:
        """`role` is the part this company has in the payments it handles. It has no default: the wrong one would pay
        what another bank owes, or leave unpaid what we owe.
        `institution` is our own code as the source files write it (columns originator_bank and beneficiary_bank). A
        payment with that code at both ends is on-us; without it no payment is."""
        self.institution = _code(institution)
        self.role = TenantRole(role)
        self.portal = portal  # only read from here; writes go through the gateway
        self._portal_cursor = ""
        self.tenant_id, self.gateway, self.sources, self.tat = tenant_id, gateway, sources, tat
        self.store = store or InMemoryCaseStore()
        self.clock = clock or (lambda: datetime.now(UTC))
        self.notices: Notices | None = None  # tells the customer; needs the channel layer, so it is set afterwards
        self.audit = AutonomyAudit(self, audit)
        self._lock = threading.Lock()

    # ---- intake -----------------------------------------------------------------------
    def intake(self, complaint: Complaint, *, utr: str, rail: Rail, scenario: Scenario | None = None,
               txn_date: date | None = None, rrn: str = "", rode_on: Rail | None = None,
               international: bool = False) -> Case:
        """Open a case, or join the one there is for the same payment, whichever of its references that was opened
        with. `rode_on` says which system carried an off-us wallet payment, unless the ledger does (column rode_on).
        `international`: one end is outside India. A source file can say so too (column international)."""
        utr, rrn = utr.strip().upper(), rrn.strip().upper()
        utr = utr or rrn
        if not utr:
            raise DisputeError("a payment reference (UTR or RRN) is needed")
        with self._lock:
            case = self.case_for(utr, rrn, *self.sources.aliases(utr))
            if case is None:
                case_id = "DSP-" + hashlib.sha256(f"{self.tenant_id}:{utr}".encode()).hexdigest()[:10].upper()
                case = Case(case_id=case_id, tenant_id=self.tenant_id, utr=utr, rrn=rrn, rail=rail,
                            rode_on=rode_on, scenario=scenario or DEFAULT_SCENARIO[rode_on or rail], txn_date=txn_date,
                            customer_id=complaint.customer_id)
                case.log("opened", channel=complaint.channel, reference=complaint.reference)
            elif any(c.channel == complaint.channel and c.reference == complaint.reference for c in case.complaints):
                return case  # same complaint delivered twice
            else:
                case.log("complaint_joined", channel=complaint.channel, reference=complaint.reference)
            case.complaints.append(complaint)
            case.customer_id = case.customer_id or complaint.customer_id
            case.rode_on = case.rode_on or rode_on
            case.international = case.international or international
            self.store.save(case)
        return self.refresh(case.case_id)

    def intake_portal_feed(self, data: bytes, *, channel: str = "udir") -> list[Case]:
        """Complaints exported from a network or bank dispute portal (CSV: complaint_ref, utr, rail, raised_at,
        remarks, and optionally originator_bank and beneficiary_bank). They join the same cases as complaints from the
        app, WhatsApp or email."""
        import csv
        import io

        out = []
        for row in csv.DictReader(io.StringIO(data.decode("utf-8-sig"))):
            r = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
            raised = datetime.fromisoformat(r["raised_at"]) if r.get("raised_at") else self.clock()
            out.append(self.intake(Complaint(channel=channel, reference=r["complaint_ref"], text=r.get("remarks", ""),
                                             received_at=raised, originator_bank=r.get("originator_bank", ""),
                                             beneficiary_bank=r.get("beneficiary_bank", "")),
                                   utr=r["utr"], rail=Rail(r["rail"])))
        return out

    # ---- reconcile, clock, recommend -------------------------------------------------------
    def get(self, case_id: str) -> Case:
        case = self.store.get(self.tenant_id, case_id)
        if case is None:
            raise DisputeError("no such case")
        return case

    def refresh(self, case_id: str) -> Case:
        case = self.get(case_id)
        if case.status in {CaseStatus.RESOLVED, CaseStatus.REJECTED}:
            return case
        case.rrn = case.rrn or next((a for a in self.sources.aliases(case.utr)), "")
        recon = self.sources.reconcile(case.utr, case.rrn)
        debit = next((r for r in recon.records if r.source == "ledger" and r.status == "debited"), None)
        if debit is not None:
            case.amount_paise = debit.amount_paise
            case.txn_date = case.txn_date or self.tat.day_of(debit.at)
            case.rode_on = case.rode_on or _rail(debit.raw.get("rode_on"))
        self._take(case, recon)
        case.deadline = self._clock_for(case, self._reversed_on(case))
        self._pass_through(case, self._reversed_on(case))
        previous = case.recommendation.action if case.recommendation else None
        case.recommendation = recommend(case)
        if case.recommendation.action is not previous:
            case.log("recommended", action=case.recommendation.action.value, rule=case.recommendation.rule,
                     outcome=recon.outcome.value)
        if case.status is CaseStatus.OPEN or (case.status is CaseStatus.RECOMMENDED and previous is not None):
            case.status = CaseStatus.RECOMMENDED
        elif case.status is CaseStatus.WAITING_ON_PARTNER and case.recommendation.action is not previous \
                and case.recommendation.action in {Action.REVERSE, Action.REJECT, Action.CLOSE}:
            case.status = CaseStatus.RECOMMENDED  # what we waited for is in the files: it's our turn again
        self.store.save(case)
        return case

    def _take(self, case: Case, recon: Reconciliation) -> None:
        """What the files say, and where that leaves us."""
        case.reconciliation, case.our_role = recon, self.role.value
        case.international = case.international or any(
            str(r.raw.get("international", "")).strip().lower() in {"true", "yes", "y", "1"} for r in recon.records)
        case.on_us = self._is_on_us(case)
        payer = self._payers_bank(case)
        back = return_lines(recon.records, payers_bank=payer) if recon.outcome is not Outcome.CREDITED else []
        case.funds = Funds.NOT_BACK if not back else Funds.WITH_US if payer else Funds.SENT_BACK
        days = [d for r in back if (d := self.tat.day_of(r.at)) and (case.txn_date is None or d >= case.txn_date)]
        case.returned_on = min(days, default=None)

    def _is_on_us(self, case: Case) -> bool:
        """Both ends are with us, by every source file and complaint that names a bank. One that says otherwise is
        enough to say no: we would be paying what another bank owes."""
        lines = [r.raw for r in case.reconciliation.records] if case.reconciliation else []
        ends = [{_code(x) for x in (*(raw.get(end) for raw in lines), *(getattr(c, end) for c in case.complaints))}
                - {""} for end in ("originator_bank", "beneficiary_bank")]
        return bool(self.institution) and all(end == {self.institution} for end in ends)

    def _payers_bank(self, case: Case) -> bool:
        return case.on_us or self.role is TenantRole.ORIGINATOR_BANK

    def _answers_for(self, case: Case, party: str) -> bool:
        """Whether we are that party for this payment. On-us, we are both banks."""
        return self.role.answers_for(party) or (case.on_us and (
            TenantRole.ORIGINATOR_BANK.answers_for(party) or TenantRole.BENEFICIARY_BANK.answers_for(party)))

    def _pass_through(self, case: Case, credited_on: date | None) -> None:
        """Para 4.6: the day the money came back is also the day we have to credit the customer. The Directions set no
        amount for missing it, so a breach is flagged for a person and nothing is paid for it."""
        if case.funds is not Funds.WITH_US or case.returned_on is None or case.international:
            case.pass_through = None
            return
        today = self.tat.today(self.clock())
        late = max(0, ((credited_on or today) - case.returned_on).days)
        case.pass_through = PassThrough(received_on=case.returned_on, credited_on=credited_on, days_late=late)
        if credited_on is None and case.deadline is not None:
            case.deadline.days_left = min(case.deadline.days_left, (case.returned_on - today).days)
        if late and not any(h["event"] == "pass_through_breached" and h["received_on"] == str(case.returned_on)
                            for h in case.history):
            case.log("pass_through_breached", received_on=str(case.returned_on), rule="para 4.6",
                     credited_on=str(credited_on) if credited_on else None)

    def _reversed_on(self, case: Case) -> date | None:
        """When our own ledger shows the customer getting the money back."""
        records = case.reconciliation.records if case.reconciliation else []
        line = next((r for r in records if r.source == "ledger" and r.status == "reversed"), None)
        return self.tat.day_of(line.at) if line else None

    def _clock_for(self, case: Case, resolved_on: date | None = None) -> Deadline | None:
        """The regulation's clock. A portal's own deadline can make it stricter, never looser, and never changes
        whether compensation is owed or how much."""
        now = self.clock()
        rule = self.tat.rule(case.rail, case.scenario, case.rode_on)
        ours = rule is not None and self._answers_for(case, rule.obligated_party or "")
        if case.returned_on and not (ours and self._payers_bank(case)):
            resolved_on = case.returned_on  # their part ends when the money is back at the payer's bank (R, para 4.6)
        dl = self.tat.deadline(case.rail, case.scenario, case.txn_date, now=now, resolved_on=resolved_on,
                               rode_on=case.rode_on) \
            if case.txn_date and not case.international else None
        if dl is not None:
            dl.ours = ours
        waiting = [(p.due, p) for p in case.portal_cases if p.is_open and p.due]
        if not waiting:
            return dl
        due, first = min(waiting, key=lambda x: x[0])
        day = self.tat.today(due)
        left = (day - self.tat.today(now)).days
        if dl is None:  # no rule for this kind of payment, so only the portal's
            return Deadline(rule_id="PORTAL", citation=f"{first.portal} complaint {first.reference}",
                            reference=first.reference, due=day, days_left=left, days_late=0, compensation_per_day=0,
                            compensation_due=0, obligated_party="whoever the portal is waiting for", portal_due=day)
        return dl.model_copy(update={"portal_due": day, "days_left": min(dl.days_left, left)})

    def refresh_all(self) -> list[Case]:
        return [self.refresh(c.case_id) for c in self.store.cases(self.tenant_id)
                if c.status not in {CaseStatus.RESOLVED, CaseStatus.REJECTED}]

    # ---- news from a payment provider -----------------------------------------------------
    def case_for(self, *references: str) -> Case | None:
        """The case for a payment, whichever of its references the case was opened with."""
        for ref in references:
            if ref.strip() and (case := self.store.by_utr(self.tenant_id, ref.strip().upper())):
                return case
        return None

    def provider_event(self, name: str, data: bytes, *, refund_failed: str | None = None,
                       request_id: str | None = None) -> Case | None:
        """An authentic event from a payment provider, as a source file: load it and look at its case again. If it says
        a refund failed (`refund_failed` is that refund's id, `request_id` the gateway request it ran for, if any), a
        closed case opens again. Safe to repeat."""
        report = self.sources.load(name, data)
        lines = [r for r in self.sources.records if r.file_sha256 == report.sha256]
        case = self.case_for(*[ref for r in lines for ref in (r.utr, r.rrn)])
        if case is None:
            return None
        if case.status not in {CaseStatus.RESOLVED, CaseStatus.REJECTED}:
            return self.refresh(case.case_id)
        return self.reopen(case.case_id, refund_failed, request_id) if refund_failed else case

    def reopen(self, case_id: str, failed_reference: str, request_id: str | None = None) -> Case:
        """The money that closed this case never arrived. The clock runs on from the original payment."""
        case = self.get(case_id)
        if case.status not in {CaseStatus.RESOLVED, CaseStatus.REJECTED}:
            return case
        if any(h["event"] == "refund_failed" and h["reference"] == failed_reference for h in case.history):
            return case  # it was closed again since, on something else
        case.log("refund_failed", reference=failed_reference)
        if self.sources.reconcile(case.utr, case.rrn).outcome is Outcome.ALREADY_REVERSED:
            self.store.save(case)  # the money came back another way
            return case
        case.log("reopened", because="refund_failed", reference=failed_reference, was=case.status.value,
                 resolution=case.resolution, request_id=request_id)
        case.status, case.resolution, case.resolved_on, case.request_id = CaseStatus.OPEN, None, None, None
        self.store.save(case)
        self._announce(case_id)
        return self.refresh(case_id)

    # ---- dispute portals ------------------------------------------------------------------
    def poll_portal(self) -> list[Case]:
        """Read what is new on the portal. A complaint someone raised against us opens a case or joins the one for the
        same payment. Raises when the portal doesn't answer; the next call carries on from the same place."""
        if self.portal is None:
            return []
        updates, cursor = self.portal.list_updates(self._portal_cursor)
        out = [case for p in updates if (case := self._portal_news(p)) is not None]
        self._portal_cursor = cursor
        return out

    def _portal_news(self, p: PortalCase) -> Case | None:
        case = self.case_for(p.utr, p.rrn, *self.sources.aliases(p.utr))
        if p.ours:
            if case is None:
                return None  # raised outside Verita
        else:
            try:
                rail = case.rail if case else Rail(p.rail)
            except ValueError:
                self.gateway.record(self.tenant_id, "portal_complaint_skipped", "-", {
                    "portal": p.portal, "reference": p.reference, "why": "unknown kind of payment"})
                return None
            case = self.intake(Complaint(channel=p.portal, reference=p.reference, text=p.reason,
                                         received_at=p.updated_at or self.clock()), utr=p.utr, rrn=p.rrn, rail=rail)
        return self.portal_update(case.case_id, p)

    def portal_update(self, case_id: str, p: PortalCase) -> Case:
        with self._lock:
            case = self.get(case_id)
            before = next((x for x in case.portal_cases if x.reference == p.reference), None)
            if before == p:
                return case
            case.portal_cases = [x for x in case.portal_cases if x.reference != p.reference] + [p]
            if before is None or before.status is not p.status:
                case.log("portal", portal=p.portal, reference=p.reference, status=p.status.value,
                         resolution=p.resolution)
            if case.status is CaseStatus.WAITING_ON_PARTNER and p.reference == case.partner_reference and not p.is_open:
                case.status = CaseStatus.OPEN  # they answered: look at the files again
            self.store.save(case)
        return self.refresh(case_id)

    def check_portal(self, case_id: str) -> Case:
        """Ask the portal about this case's complaints now. Raises when it doesn't answer."""
        case = self.get(case_id)
        if self.portal is not None:
            for p in list(case.portal_cases):
                if p.portal == self.portal.name:
                    case = self.portal_update(case_id, self.portal.get_status(p.reference))
        return case

    def answer_portal(self, case_id: str, reference: str, *, text: str, by: str, close: bool = False) -> str:
        """Ask to answer a complaint on the portal, or to withdraw one of ours. Returns the gateway request, which
        someone else has to approve."""
        case, text = self.get(case_id), text.strip()
        if not text:
            raise DisputeError("write what the portal should be told")
        if not any(p.reference == reference for p in case.portal_cases):
            raise DisputeError("this case has no such complaint on the portal")
        action = "close_partner_dispute" if close else "respond_partner_dispute"
        args = {"case_id": case.case_id, "reference": reference, "reason" if close else "text": text}
        out = self.gateway.decide(DecisionRequest(
            tenant_id=self.tenant_id, action=action, args=args, channel="disputes", requested_by=by,
            subject=case.customer_id or case.utr, context=self.facts(case, by, reference)))
        request_id = out.decision.request_id
        case.log("portal_answer_requested", action=action, reference=reference, request_id=request_id, by=by)
        self.store.save(case)
        if out.token:
            self._execute_side(self.gateway.get(self.tenant_id, request_id), out.token, by=by)
        return request_id

    # ---- acting ---------------------------------------------------------------------------
    def facts(self, case: Case, author: str, reference: str = "") -> dict[str, Any]:
        rec, dl = case.reconciliation, case.deadline
        there = next((p for p in case.portal_cases if reference and p.reference == reference), None)
        return {
            "portal": {"known": there is not None, "open": there is not None and there.is_open,
                       "ours": there is not None and there.ours},
            "recon": {"outcome": rec.outcome.value if rec else "unknown", "rule": rec.rule if rec else "",
                      "sources_agree": rec.sources_agree if rec else 0,
                      "sources_seen": rec.sources_seen if rec else 0,
                      "amount_mismatch": rec.amount_mismatch if rec else True,
                      "amount_paise": rec.amount_paise if rec and rec.amount_paise is not None else -1},
            "deadline": {"days_left": dl.days_left if dl else 99, "days_late": dl.days_late if dl else 0,
                         "compensation_due": dl.compensation_due if dl else 0, "rule": dl.rule_id if dl else "",
                         "ours": dl.ours if dl else False, "obligated_party": dl.obligated_party if dl else "",
                         "payee": dl.compensation_payee if dl else ""},
            "funds": {"state": case.funds.value},
            "case": {"rail": case.rail.value, "scenario": case.scenario.value, "band": case.amount_band,
                     "our_role": self.role.value, "on_us": case.on_us, "international": case.international,
                     "complaints": len(case.complaints)},
            "author": {"kind": "engine" if author == ENGINE else "human"},
        }

    def _args(self, case: Case, action: Action, reason: str = "") -> dict[str, Any]:
        base = {"case_id": case.case_id, "utr": case.utr}
        if action is Action.REVERSE:
            return {**base, "rail": case.rail.value, "amount_paise": case.amount_paise or 0}
        if action is Action.REJECT:
            return {**base, "reason": reason or (case.recommendation.because if case.recommendation else "")}
        if action is Action.RAISE_PARTNER:
            rec, dl = case.recommendation, case.deadline
            against = (rec.against if rec else "") or (dl.obligated_party if dl and not dl.ours else "")
            return {**base, "against": against, "rail": case.rail.value, "amount_paise": case.amount_paise,
                    "reason": reason or (case.recommendation.because if case.recommendation else "")}
        raise DisputeError(f"{action.value} is not a governed action")

    def submit(self, case_id: str) -> Case:
        """Send the recommended action to the gateway. Shadow policy means a person usually confirms."""
        case = self.refresh(case_id)
        rec = case.recommendation
        assert rec is not None
        if case.request_id and self._pending(case.request_id):
            return case
        if rec.action is Action.WAIT:
            return case
        if rec.action is Action.RAISE_PARTNER and case.status is CaseStatus.WAITING_ON_PARTNER and any(
                p.reference == case.partner_reference and p.is_open for p in case.portal_cases):
            return case  # they have it already
        if rec.action in GOVERNED and case.request_id and self._unsettled(case.request_id):
            return case  # the last attempt may have moved the money; a second request could move it twice
        if rec.action is Action.ESCALATE:
            case.status = CaseStatus.ESCALATED
            case.log("escalated", because=rec.because)
            self.store.save(case)
            return case
        if rec.action is Action.CLOSE:
            return self._resolve(case, CaseStatus.RESOLVED, rec.because, by=ENGINE,
                                 on=self._reversed_on(case) or case.returned_on)
        return self._decide(case, rec.action, ENGINE)

    def _pending(self, request_id: str) -> bool:
        try:
            return self.gateway.get(self.tenant_id, request_id).state in {
                RequestState.AWAITING_APPROVAL, RequestState.AWAITING_STEP_UP}
        except GatewayError:
            return False

    def _unsettled(self, request_id: str) -> bool:
        try:
            return self.gateway.get(self.tenant_id, request_id).state in {
                RequestState.EXECUTING, RequestState.NEEDS_RECONCILIATION}
        except GatewayError:
            return False

    def _decide(self, case: Case, action: Action, author: str, reason: str = "") -> Case:
        out = self.gateway.decide(DecisionRequest(
            tenant_id=self.tenant_id, action=action.value, args=self._args(case, action, reason),
            context=self.facts(case, author), channel="disputes", subject=case.customer_id or case.utr,
            requested_by=author))
        case.request_id = out.decision.request_id
        case.log("submitted", action=action.value, request_id=out.decision.request_id, tier=int(out.decision.tier),
                 clause=out.decision.matched_clause, by=author)
        if out.token:
            self.audit.consider(case, request_id=out.decision.request_id, action=action.value,
                                clause=out.decision.matched_clause)
            return self._execute(case, out.decision.request_id, out.token, by=author)
        case.status = (CaseStatus.AWAITING_DECISION if out.state is RequestState.AWAITING_APPROVAL
                       else CaseStatus.ESCALATED)
        self.store.save(case)
        return case

    def decide(self, case_id: str, *, by: str, accept: bool, alternative: Action | None = None,
               reason: str) -> Case:
        """A person confirms the recommendation or picks something else. Every decision is a shadow sample."""
        case = self.get(case_id)
        rec = case.recommendation
        if rec is None or case.request_id is None or not self._pending(case.request_id):
            raise DisputeError("nothing is waiting for a decision on this case")
        if not reason.strip():
            raise DisputeError("give a reason")
        chosen = rec.action if accept else alternative
        if chosen is None or (not accept and chosen is rec.action):
            raise DisputeError("pick the action you'd take instead")
        token = ""  # the gateway first: a decision it refuses must not count towards autonomy
        if accept:
            token = self.gateway.approve(self.tenant_id, case.request_id, approver=by, reason=reason)
        else:
            self.gateway.reject(self.tenant_id, case.request_id, approver=by, reason=f"override: {reason}")
        self.store.add_shadow(self.tenant_id, ShadowRecord(
            case_id=case.case_id, rail=case.rail.value, scenario=case.scenario.value, band=case.amount_band,
            recommended=rec.action.value, decided=chosen.value, decided_by=by, reason=reason,
            at=self.clock().isoformat()))
        if accept:
            return self._execute(case, case.request_id, token, by=by)
        case.log("overridden", recommended=rec.action.value, chosen=chosen.value, by=by, reason=reason)
        if chosen in GOVERNED:
            return self._decide(case, chosen, by, reason)  # the person's own action is governed too
        if chosen is Action.ESCALATE:
            case.status = CaseStatus.ESCALATED
            self.store.save(case)
            return case
        return self._resolve(case, CaseStatus.RESOLVED, reason, by=by)

    def case_for_request(self, request_id: str) -> Case | None:
        return next((c for c in self.store.cases(self.tenant_id) if c.request_id == request_id), None)

    def after_review(self, request_id: str, *, approved: bool, token: str | None, by: str, reason: str) -> bool:
        """A person decided the request from the general approval queue instead of the case page."""
        rec = self.gateway.get(self.tenant_id, request_id)
        if rec.request.action in SIDE_ACTIONS:  # compensation and portal answers don't decide the case itself
            if approved and token:
                self._execute_side(rec, token, by=by)
            elif (about := self.store.get(self.tenant_id, str(rec.request.args.get("case_id", "")))) is not None:
                about.log("rejected_in_queue", action=rec.request.action, by=by, reason=reason)
                self.store.save(about)
            return True
        case = self.case_for_request(request_id)
        if case is None or case.recommendation is None:
            return False
        decided = case.recommendation.action if approved else Action.ESCALATE
        self.store.add_shadow(self.tenant_id, ShadowRecord(
            case_id=case.case_id, rail=case.rail.value, scenario=case.scenario.value, band=case.amount_band,
            recommended=case.recommendation.action.value, decided=decided.value, decided_by=by, reason=reason,
            at=self.clock().isoformat()))
        if approved and token:
            self._execute(case, request_id, token, by=by)
        else:
            case.status = CaseStatus.ESCALATED
            case.log("rejected_in_queue", by=by, reason=reason)
            self.store.save(case)
        return True

    def _execute_side(self, rec: RequestRecord, token: str, *, by: str) -> None:
        request_id, args = rec.request.request_id, rec.request.args
        result = self.gateway.execute(self.tenant_id, request_id, token=token, idempotency_key=request_id)
        case = self.get(str(args["case_id"]))
        if rec.request.action == "pay_compensation":
            case.log("compensation", amount_rupees=args["amount_rupees"], days_late=args["days_late"],
                     payee=args.get("payee", ""),
                     reference=result.reference, ok=result.ok, by=by, request_id=request_id)
        else:
            case.log("portal_answered" if result.ok else "portal_answer_failed", action=rec.request.action,
                     reference=args["reference"], by=by, **({} if result.ok else {"error": result.error}))
        self.store.save(case)
        if rec.request.action == "pay_compensation":
            self._announce(case.case_id)
        elif result.ok:
            self._look_at_portal(case.case_id, str(args["reference"]))

    def _look_at_portal(self, case_id: str, reference: str) -> Case:
        """Show how the complaint stands after something we did. If the portal doesn't answer, the next poll does it."""
        if self.portal is not None:
            try:
                return self.portal_update(case_id, self.portal.get_status(reference))
            except Exception as exc:
                log.warning("portal not read: %s", type(exc).__name__)
        return self.get(case_id)

    def _execute(self, case: Case, request_id: str, token: str, *, by: str) -> Case:
        result = self.gateway.execute(self.tenant_id, request_id, token=token, idempotency_key=request_id)
        action = self.gateway.get(self.tenant_id, request_id).request.action
        if not result.ok:
            case.status = CaseStatus.ESCALATED
            case.log("outcome_unknown" if result.outcome_unknown else "action_failed", action=action,
                     error=result.error, detail=result.detail)
            self.store.save(case)
            return case
        return self._executed(case, action, result.reference, by=by)

    def _executed(self, case: Case, action: str, reference: str | None, *, by: str, on: date | None = None) -> Case:
        case.log("executed", action=action, reference=reference, by=by, request_id=case.request_id)
        if action == Action.RAISE_PARTNER.value:
            case.partner_reference = reference
            case.status = CaseStatus.WAITING_ON_PARTNER
            self.store.save(case)
            return self._look_at_portal(case.case_id, reference) if reference else case
        status = CaseStatus.REJECTED if action == Action.REJECT.value else CaseStatus.RESOLVED
        return self._resolve(case, status, f"{action}: {reference}", by=by, on=on)

    def after_reconcile(self, request_id: str, *, happened: bool, by: str) -> bool:
        """A person settled an unknown outcome in the workspace: carry on from what really happened."""
        rec = self.gateway.get(self.tenant_id, request_id)
        case = self.store.get(self.tenant_id, str(rec.request.args.get("case_id", "")))
        if case is None:
            return False
        action, reference = rec.request.action, rec.result.reference if rec.result else None
        if action == "pay_compensation":
            case.log("compensation", amount_rupees=rec.request.args.get("amount_rupees"), reference=reference,
                     payee=rec.request.args.get("payee", ""),
                     ok=happened, by=by, request_id=request_id)
            self.store.save(case)
            self._announce(case.case_id)
            if not happened:
                self._compensate(case)  # it is still owed; a new request goes through the policy again
            return True
        if action in SIDE_ACTIONS:
            case.log("portal_answered" if happened else "did_not_happen", action=action, by=by,
                     reference=rec.request.args.get("reference"))
            self.store.save(case)
            return True
        if case.request_id != request_id:
            return False  # the case has moved on
        if happened:  # the clock stops when the money moved, not when someone got round to checking
            sent = rec.connector_called_at
            today = self.tat.today(self.clock())
            self._executed(case, action, reference, by=by, on=min(self.tat.today(sent), today) if sent else today)
            return True
        case.status = CaseStatus.OPEN
        case.log("did_not_happen", action=action, by=by)
        self.store.save(case)
        self.refresh(case.case_id)  # back to a recommendation someone can submit again
        return True

    def _resolve(self, case: Case, status: CaseStatus, resolution: str, *, by: str, on: date | None = None) -> Case:
        case.status, case.resolution = status, resolution
        case.resolved_on = on or self.tat.today(self.clock())
        case.deadline = self._clock_for(case, case.resolved_on)
        if status is CaseStatus.RESOLVED:
            self._pass_through(case, case.resolved_on)
        case.log("resolved", status=status.value, resolution=resolution, by=by)
        self.store.save(case)
        if status is CaseStatus.RESOLVED and case.deadline and case.deadline.compensation_due > 0:
            self._settle_delay(case, case.deadline)
        self._announce(case.case_id)
        return self.get(case.case_id)

    def _settle_delay(self, case: Case, dl: Deadline) -> None:
        """It was resolved late. Only the obligated party pays for that, and pays without being asked (para 4.8)."""
        outcome = case.reconciliation.outcome if case.reconciliation else None
        if outcome not in {Outcome.NOT_CREDITED, Outcome.ALREADY_REVERSED}:
            return
        if dl.ours and outcome is Outcome.NOT_CREDITED:
            self._compensate(case)
            return
        if dl.ours:
            case.log("compensation_needs_review", because="the money came back late, before this case could act; check "
                     "whether compensation was paid with it", owed_in_all=dl.compensation_due)
        else:
            case.log("compensation_owed_by_partner", party=dl.obligated_party, payee=dl.compensation_payee,
                     amount_rupees=dl.compensation_due, days_late=dl.days_late)
        self.store.save(case)

    def _announce(self, case_id: str) -> None:
        if self.notices is not None:
            self.notices.outcome(self.get(case_id))

    def _compensate(self, case: Case) -> None:
        dl = case.deadline
        assert dl is not None
        if any(h["event"] == "compensation" and h["ok"] for h in case.history):
            case.log("compensation_needs_review", because="some was already paid before the case was opened again",
                     owed_in_all=dl.compensation_due)
            self.store.save(case)
            return
        out = self.gateway.decide(DecisionRequest(
            tenant_id=self.tenant_id, action="pay_compensation", channel="disputes", requested_by=ENGINE,
            subject=case.customer_id or case.utr,
            args={"case_id": case.case_id, "utr": case.utr, "amount_rupees": dl.compensation_due,
                  "days_late": dl.days_late, "payee": dl.compensation_payee},
            context=self.facts(case, ENGINE)))
        if out.token:
            self._execute_side(self.gateway.get(self.tenant_id, out.decision.request_id), out.token, by=ENGINE)
            return
        case.log("compensation_held", amount_rupees=dl.compensation_due, request_id=out.decision.request_id)
        self.store.save(case)


def _code(institution: Any) -> str:
    return str(institution or "").strip().upper()


def _rail(name: Any) -> Rail | None:
    try:
        return Rail(str(name).strip().lower())
    except ValueError:
        return None


class DisputeContextProvider:
    """Reconcile from the latest files when a request is decided and again right before money moves.

    The caller's version of these facts is never used, so a forged one can't reach the policy.

    If a settlement line arrived after the decision showing the beneficiary was credited, the
    reversal's tier rises and the gateway blocks it.
    """

    ACTIONS = frozenset({"reverse_payment", "reject_dispute", "raise_partner_dispute", *SIDE_ACTIONS})

    def __init__(self, service_for_tenant: Callable[[str], DisputeService | None]) -> None:
        self.service_for_tenant = service_for_tenant

    def fresh_context(self, request: DecisionRequest) -> dict[str, Any] | None:
        if request.action not in self.ACTIONS:
            return None
        svc = self.service_for_tenant(request.tenant_id)
        if svc is None:
            return {"recon": {"outcome": "unknown", "sources_agree": 0, "amount_mismatch": True,
                              "amount_paise": -1}}
        case = svc.get(str(request.args["case_id"])).model_copy()  # reading facts must not change the case
        recon = svc.sources.reconcile(case.utr, case.rrn)
        svc._take(case, recon)
        case.deadline = svc._clock_for(case, case.resolved_on or svc._reversed_on(case))
        return svc.facts(case, request.requested_by, str(request.args.get("reference") or ""))
