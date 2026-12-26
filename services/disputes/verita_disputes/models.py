"""Dispute cases for failed digital payments.

A case is keyed by the payment's reference (UTR for UPI/IMPS, RRN for card and ATM). Every
complaint about the same payment, from any channel or dispute portal, joins the same case, so the
team works one case instead of chasing duplicates.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from .portals import PortalCase


class Rail(StrEnum):
    UPI_P2P = "upi_p2p"
    UPI_P2M = "upi_p2m"
    IMPS = "imps"
    ATM = "atm"
    CARD_POS = "card_pos"
    CARD_TO_CARD = "card_to_card"
    CARD_NOT_PRESENT = "card_not_present"  # e-commerce
    AEPS = "aeps"  # Aadhaar Enabled Payment System, including Aadhaar Pay
    APBS = "apbs"  # Aadhaar Payment Bridge System
    NACH = "nach"
    PPI_ON_US = "ppi_on_us"  # wallet or prepaid card, both ends with the same issuer
    PPI_OFF_US = "ppi_off_us"  # rides on another rail (`Case.rode_on`), whose row applies


class Scenario(StrEnum):
    BENEFICIARY_NOT_CREDITED = "beneficiary_not_credited"
    MERCHANT_NOT_CONFIRMED = "merchant_not_confirmed"
    CASH_NOT_DISPENSED = "cash_not_dispensed"
    DEBIT_AFTER_REVOCATION = "debit_after_revocation"  # the customer had revoked the mandate
    ORIGINATOR_DELAY = "originator_delay"  # the originator bank was late in starting it (para 4.4b)


class Party(StrEnum):
    """Who has to resolve a failed payment and pay for delay."""

    BENEFICIARY_BANK = "beneficiary_bank"
    ORIGINATOR_BANK = "originator_bank"
    ACQUIRER = "acquirer"
    ISSUER = "issuer"
    CUSTOMER_BANK = "customer_bank"


class Payee(StrEnum):
    """Who gets the compensation."""

    BENEFICIARY = "beneficiary"
    ORIGINATOR = "originator"
    ACCOUNT_HOLDER = "account_holder"  # the customer who was debited


DEFAULT_SCENARIO = {
    Rail.UPI_P2P: Scenario.BENEFICIARY_NOT_CREDITED,
    Rail.IMPS: Scenario.BENEFICIARY_NOT_CREDITED,
    Rail.UPI_P2M: Scenario.MERCHANT_NOT_CONFIRMED,
    Rail.CARD_POS: Scenario.MERCHANT_NOT_CONFIRMED,
    Rail.ATM: Scenario.CASH_NOT_DISPENSED,
    Rail.CARD_TO_CARD: Scenario.BENEFICIARY_NOT_CREDITED,
    Rail.CARD_NOT_PRESENT: Scenario.MERCHANT_NOT_CONFIRMED,
    Rail.AEPS: Scenario.BENEFICIARY_NOT_CREDITED,
    Rail.APBS: Scenario.BENEFICIARY_NOT_CREDITED,
    Rail.NACH: Scenario.BENEFICIARY_NOT_CREDITED,
    Rail.PPI_ON_US: Scenario.BENEFICIARY_NOT_CREDITED,
    Rail.PPI_OFF_US: Scenario.BENEFICIARY_NOT_CREDITED,
}


class TenantRole(StrEnum):
    """Which part the company running Verita has in a payment. It decides whether we resolve and compensate, or
    dispute the party that has to."""

    ORIGINATOR_BANK = "originator_bank"  # holds the account that was debited
    BENEFICIARY_BANK = "beneficiary_bank"
    ACQUIRER = "acquirer"
    PSP = "psp"
    TPAP = "tpap"  # third-party app provider

    def answers_for(self, party: str) -> bool:
        """Whether this role is that party in Table 1. The bank of the customer who was debited is the issuer of a
        card or wallet and the "customer's bank" of a mandate (para 4.6 writes "issuer / originator"). Table 1 puts
        no duty on a PSP or an app provider."""
        return party in _ANSWERS_FOR.get(self, ())


_ANSWERS_FOR: dict[TenantRole, set[str]] = {
    TenantRole.ORIGINATOR_BANK: {Party.ORIGINATOR_BANK, Party.ISSUER, Party.CUSTOMER_BANK},
    TenantRole.BENEFICIARY_BANK: {Party.BENEFICIARY_BANK},
    TenantRole.ACQUIRER: {Party.ACQUIRER},
}


class Funds(StrEnum):
    """Where the money of an uncredited payment is, as far as the files show."""

    NOT_BACK = "not_back"  # no file shows it coming back
    WITH_US = "with_us"  # we are the payer's bank and have received it (R, para 4.6)
    SENT_BACK = "sent_back"  # it went back to the payer's bank, and that isn't us


class Outcome(StrEnum):
    """What reconciliation established about the payment."""

    NOT_CREDITED = "not_credited"  # debited, never reached the beneficiary, not yet reversed: reversal due
    CREDITED = "credited"  # the beneficiary or merchant was credited: the complaint can be rejected with proof
    ALREADY_REVERSED = "already_reversed"  # money is back with the customer
    PENDING = "pending"  # not enough data yet (settlement file not received)
    CONFLICT = "conflict"  # sources disagree: a person must look
    NOT_FOUND = "not_found"  # no debit for this reference in the ledger


class Action(StrEnum):
    REVERSE = "reverse_payment"
    REJECT = "reject_dispute"
    RAISE_PARTNER = "raise_partner_dispute"
    WAIT = "wait_for_data"
    ESCALATE = "escalate_to_team"
    CLOSE = "close_no_action"


class CaseStatus(StrEnum):
    OPEN = "open"
    RECOMMENDED = "recommended"
    AWAITING_DECISION = "awaiting_decision"
    WAITING_ON_PARTNER = "waiting_on_partner"
    RESOLVED = "resolved"
    REJECTED = "rejected"
    ESCALATED = "escalated"


class Complaint(BaseModel):
    channel: str  # whatsapp | email | widget | app | udir | branch | ...
    reference: str  # the channel's own id (ticket, message, portal complaint number)
    received_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    text: str = ""
    customer_id: str | None = None
    originator_bank: str = ""  # the two institutions, if whoever took the complaint knows them
    beneficiary_bank: str = ""


class SourceRecord(BaseModel):
    """One line from one system about the payment, with where it came from."""

    source: str  # ledger | gateway | switch | settlement | bank_statement
    utr: str
    rrn: str = ""
    amount_paise: int
    status: str  # normalised: debited | reversed | success | failed | pending | credited | not_credited | returned
    at: str = ""
    file: str = ""
    line: int = 0
    file_sha256: str = ""
    raw: dict[str, Any] = Field(default_factory=dict)
    also_in: list[str] = Field(default_factory=list)  # "file#line" of the same line in other files


class QuarantinedRow(BaseModel):
    """A row that couldn't be read. Nobody knows what it says, so a case it may belong to needs a person."""

    source: str
    file: str
    line: int
    file_sha256: str
    reason: str
    raw: str = ""


class Finding(BaseModel):
    rule: str  # RC-x, the reconciliation rule that fired
    text: str
    evidence: list[str] = Field(default_factory=list)  # "source:file#line"


class Reconciliation(BaseModel):
    outcome: Outcome
    rule: str
    findings: list[Finding]
    statuses: dict[str, str]  # source -> normalised status ("missing" when absent)
    sources_seen: int
    sources_agree: int  # how many sources support the outcome
    amount_paise: int | None = None
    amount_mismatch: bool = False
    records: list[SourceRecord] = Field(default_factory=list)
    quarantined: list[QuarantinedRow] = Field(default_factory=list)  # rows naming this payment that can't be read


class Deadline(BaseModel):
    rule_id: str
    citation: str
    reference: str
    t: date | None = None  # T: the calendar date of the payment (para 4.5)
    tat_days: int | None = None
    due: date  # by regulation
    days_left: int  # to whichever comes first: that, the portal's, or crediting the customer (para 4.6)
    days_late: int
    compensation_per_day: int
    compensation_due: int
    obligated_party: str
    obligated_party_basis: str = ""  # the paragraph or cell it rests on
    inferred: bool = False  # Table 1 doesn't name the obligated party
    compensation_payee: str = ""
    compensation_payee_basis: str = ""
    ours: bool = False  # whether the obligated party is us; if not, this is the deadline of the party we dispute
    portal_due: date | None = None  # when a dispute portal wants an answer; never changes what is owed

    @property
    def regulated(self) -> bool:
        """False when only a portal's own deadline is known."""
        return self.tat_days is not None

    @property
    def breached(self) -> bool:
        return self.days_late > 0

    @property
    def at_risk(self) -> bool:
        return not self.breached and self.days_left <= 0


class PassThrough(BaseModel):
    """Para 4.6: once the money is back with the payer's bank, that bank credits the customer the same day."""

    received_on: date
    credited_on: date | None = None
    days_late: int = 0  # until it was credited, or until now
    citation: str = "RBI/DPSS/2026-27/484, para 4.6"

    @property
    def due(self) -> date:
        return self.received_on

    @property
    def breached(self) -> bool:
        return self.days_late > 0


class Recommendation(BaseModel):
    action: Action
    because: str
    rule: str  # the recommendation rule (RA-x)
    cites: list[str]  # regulation rule id, reconciliation rule, evidence refs
    against: str = ""  # who a dispute is raised against


class Case(BaseModel):
    case_id: str
    tenant_id: str
    utr: str
    rrn: str = ""  # the payment's other reference, if a source file ties the two together
    rail: Rail
    rode_on: Rail | None = None  # for an off-us wallet payment: the system that carried it
    scenario: Scenario
    international: bool = False  # one end is outside India, so the Directions don't cover it (para 4.3)
    amount_paise: int | None = None
    customer_id: str | None = None
    txn_date: date | None = None
    our_role: str = ""  # TenantRole; empty on cases from before it was a setting
    on_us: bool = False  # both ends are with us, so we hold both banks' duties whatever `our_role` says
    funds: Funds = Funds.NOT_BACK
    returned_on: date | None = None  # R: when the money got back to the payer's bank, if a file says when
    pass_through: PassThrough | None = None  # only when we are the payer's bank and the money came back
    status: CaseStatus = CaseStatus.OPEN
    complaints: list[Complaint] = Field(default_factory=list)
    reconciliation: Reconciliation | None = None
    deadline: Deadline | None = None
    recommendation: Recommendation | None = None
    request_id: str | None = None  # gateway request for the current action
    partner_reference: str | None = None  # the complaint we raised
    portal_cases: list[PortalCase] = Field(default_factory=list)  # every portal complaint about this payment
    resolution: str | None = None
    resolved_on: date | None = None  # when the money moved, which can be before the case was closed
    history: list[dict[str, Any]] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def log(self, event: str, **detail: Any) -> None:
        self.history.append({"at": datetime.now(UTC).isoformat(), "event": event, **detail})
        self.updated_at = datetime.now(UTC)

    @property
    def amount_band(self) -> str:
        return amount_band(self.amount_paise)

    @property
    def reversal_reaches_customer(self) -> bool:
        """Our reversal credits the customer only if we are their bank. Otherwise it goes to their bank first."""
        return self.on_us or self.our_role in {"", TenantRole.ORIGINATOR_BANK}


BANDS = [(50_000, "up to 500"), (200_000, "501-2,000"), (1_000_000, "2,001-10,000"), (5_000_000, "10,001-50,000")]


def amount_band(paise: int | None) -> str:
    if paise is None:
        return "unknown"
    for limit, label in BANDS:
        if paise <= limit:
            return label
    return "above 50,000"


class NoticeState(StrEnum):
    QUEUED = "queued"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"  # given up
    UNCLEAR = "unclear"  # it may have arrived, so it isn't sent again on its own
    DROPPED = "dropped"  # no longer true by the time it could be sent


class Notice(BaseModel):
    """One message to the customer about how their case ended. Unique per case, outcome, request and channel."""

    tenant_id: str
    case_id: str
    outcome: str  # reversed | rejected | compensation | reopened
    request_id: str  # the gateway request that makes it true
    channel: str
    text: str = ""
    template: str
    state: NoticeState = NoticeState.QUEUED
    attempts: int = 0
    next_at: datetime
    claimed_at: datetime | None = None
    sent_at: datetime | None = None
    error: str | None = None

    @property
    def id(self) -> str:
        return f"{self.outcome}:{self.request_id}:{self.channel}"

    def claim(self, now: datetime, lease: timedelta) -> bool:
        """Take it for sending. A message whose sender died halfway becomes unclear instead."""
        if self.state is NoticeState.SENDING and self.claimed_at and self.claimed_at < now - lease:
            self.state, self.error = NoticeState.UNCLEAR, "the server stopped while sending it"
            return False
        if self.state is not NoticeState.QUEUED or self.next_at > now:
            return False
        self.state, self.claimed_at, self.attempts = NoticeState.SENDING, now, self.attempts + 1
        return True
