"""Tell the customer how their dispute ended, on every channel they complained on.

- Only the gateway's own record counts: a message is queued when the request behind the outcome has really run (or its
  provider took the money back), and that is checked again right before sending. An approval alone sends nothing.
- One message per outcome and channel. The queue is stored with that key, so a repeat adds nothing.
- Sending happens later, in `run_once`. It never holds up or undoes the outcome. A failed send is tried again with
  growing pauses. If a message may have arrived (the connection dropped while waiting for the answer), it isn't sent
  again on its own: the case page shows it, and a person can.
- Every word comes from policies/notices, and how to escalate from the regulatory policy file.
"""

from __future__ import annotations

import hashlib
import logging
import string
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import yaml

from verita_gateway import Gateway, GatewayError, RequestRecord, RequestState

from .models import Case, Notice, NoticeState, Payee
from .store import CaseStore

if TYPE_CHECKING:
    from .deadlines import TatTable

log = logging.getLogger("verita.disputes")

FIELDS = {"case", "utr", "amount", "reference", "reason", "days", "escalation"}
OUTCOMES = {"reverse_payment": "reversed", "reject_dispute": "rejected", "pay_compensation": "compensation"}
RETRY_AFTER = [timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2),
               timedelta(hours=6), timedelta(hours=24)]
LEASE = timedelta(minutes=10)  # a send that has taken this long belongs to a process that died
MAX_LENGTH = 1000  # WhatsApp allows 1,024 characters in a template's variable
_UNCLEAR = {"ReadTimeout", "WriteTimeout", "ReadError", "WriteError", "RemoteProtocolError", "TimeoutError",
            "SMTPServerDisconnected"}


class Messenger(Protocol):
    """The channel layer. verita_channels.ConversationService is one."""

    @property
    def channels(self) -> set[str]:
        """The channels it can write to. A complaint from anywhere else (the host's app, a portal) gets no message."""

    def address_for(self, channel: str, reference: str, customer_id: str) -> str | None:
        """Where this customer reads that channel, or None when we can't write to them there."""

    def tell(self, channel: str, address: str, customer_id: str, text: str, *, reference: str) -> None:
        """Send it, and make it part of the conversation. Raises when it wasn't sent."""


class NoticeTemplates:
    def __init__(self, doc: dict[str, Any], escalation: str) -> None:
        self.version = f"{doc['id']}@{doc['version']}"
        self.outcomes = {str(k): " ".join(str(v).split()) for k, v in doc["outcomes"].items()}
        self.reasons = {str(k): " ".join(str(v).split()) for k, v in doc["reasons"].items()}
        self.escalation = escalation
        missing = {*OUTCOMES.values(), "reversed_to_bank", "reopened"} - set(self.outcomes)
        if missing:
            raise ValueError(f"no wording for: {', '.join(sorted(missing))}")
        for name, text in self.outcomes.items():
            unknown = {f for _, f, _, _ in string.Formatter().parse(text) if f is not None} - FIELDS
            if unknown:
                raise ValueError(f"{name}: unknown field {', '.join(sorted(unknown))}")
        if "{reason}" not in self.outcomes["rejected"] or "{escalation}" not in self.outcomes["rejected"]:
            raise ValueError("a rejection must give the reason and say how to escalate")

    @classmethod
    def load(cls, path: str | Path, tat: TatTable, *, grievance_contact: str) -> NoticeTemplates:
        """`grievance_contact`: where customers reach your grievance officer, such as an email address."""
        if not tat.escalation or not grievance_contact.strip():
            raise ValueError("the regulatory policy's escalation wording and a grievance contact are both needed")
        return cls(yaml.safe_load(Path(path).read_text(encoding="utf-8")),
                   tat.escalation.format(grievance_contact=grievance_contact.strip()))


def _rupees(value: float) -> str:
    return f"Rs {value:,.0f}" if value == int(value) else f"Rs {value:,.2f}"


def _may_have_arrived(exc: BaseException | None) -> bool:
    while exc is not None:
        if {c.__name__ for c in type(exc).__mro__} & _UNCLEAR:
            return True
        exc = exc.__cause__ or exc.__context__
    return False


class Notices:
    def __init__(self, *, tenant_id: str, gateway: Gateway, store: CaseStore, messenger: Messenger,
                 templates: NoticeTemplates, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.tenant_id, self.gateway, self.store = tenant_id, gateway, store
        self.messenger, self.templates, self.clock = messenger, templates, clock
        self._behind = True  # look through all cases on the first run, and after a failure to queue
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- queue ----------------------------------------------------------------------------
    def outcome(self, case: Case) -> None:
        """Queue what this case's customer should hear now. Never raises: the outcome stands either way."""
        try:
            self._queue(case)
        except Exception as exc:
            self._behind = True
            log.warning("messages not queued: %s", type(exc).__name__)

    def _queue(self, case: Case) -> None:
        for event in case.history:
            outcome, request_id = self._outcome_of(event), str(event.get("request_id") or "")
            if outcome is None or not request_id:
                continue
            rec = self._final(outcome, request_id)
            if rec is None:
                continue
            for channel in self._channels(case, before=str(event["at"])):
                if channel not in self.messenger.channels:
                    continue
                notice = Notice(tenant_id=self.tenant_id, case_id=case.case_id, outcome=outcome, request_id=request_id,
                                channel=channel, next_at=self.clock(), template=self.templates.version)
                try:
                    notice.text = self._text(case, outcome, rec)
                except KeyError:  # nobody has written what to say about this
                    notice.state, notice.error = NoticeState.FAILED, "there is no wording for this reason"
                self.store.add_notice(notice)

    @staticmethod
    def _outcome_of(event: dict[str, Any]) -> str | None:
        if event["event"] == "executed":
            return OUTCOMES.get(event["action"])
        if event["event"] == "compensation" and event.get("ok"):
            # The case's customer is the one who was debited, so a beneficiary's money isn't theirs to hear about.
            return None if event.get("payee") == Payee.BENEFICIARY else "compensation"
        return "reopened" if event["event"] == "reopened" else None

    def _final(self, outcome: str, request_id: str) -> RequestRecord | None:
        try:
            rec = self.gateway.get(self.tenant_id, request_id)
        except GatewayError:
            return None
        if outcome == "reopened":
            return rec if rec.state is RequestState.REVERSED_BY_PROVIDER else None
        return rec if rec.state is RequestState.EXECUTED and OUTCOMES.get(rec.request.action) == outcome else None

    @staticmethod
    def _channels(case: Case, before: str = "") -> list[str]:
        """Where this case's own customer complained before this happened. Later complaints are answered on the spot."""
        limit = datetime.fromisoformat(before) if before else None
        return list(dict.fromkeys(c.channel for c in case.complaints
                                  if case.customer_id and c.customer_id == case.customer_id
                                  and (limit is None or c.received_at <= limit)))

    def _text(self, case: Case, outcome: str, rec: RequestRecord) -> str:
        paid = outcome == "compensation"
        amount = float(rec.request.args["amount_rupees"]) if paid else (case.amount_paise or 0) / 100
        found = case.reconciliation.outcome.value if case.reconciliation else ""
        wording = "reversed_to_bank" if outcome == "reversed" and not case.reversal_reaches_customer else outcome
        text = self.templates.outcomes[wording].format(
            case=case.case_id, utr=case.utr, amount=_rupees(amount), days=rec.request.args.get("days_late", ""),
            reference=rec.result.reference if rec.result else "", escalation=self.templates.escalation,
            reason=self.templates.reasons[found] if outcome == "rejected" else "")
        if len(text) > MAX_LENGTH:
            raise ValueError("the message is too long for WhatsApp")
        return text

    # ---- send -----------------------------------------------------------------------------
    def run_once(self, limit: int = 100) -> int:
        """Send what is due. Safe on several servers at once: each message is taken by one of them."""
        if self._behind:
            self._behind = False
            for case in self.store.cases(self.tenant_id):
                self.outcome(case)
        sent = 0
        for _ in range(limit):
            notice = self.store.claim_notice(self.tenant_id, self.clock(), LEASE)
            if notice is None:
                break
            sent += self._send(notice)
        return sent

    def _send(self, n: Notice) -> int:
        case = self.store.get(self.tenant_id, n.case_id)
        try:
            address = self._address(case, n.channel) if case else None
            if self._final(n.outcome, n.request_id) is None:
                n.state, n.error = NoticeState.DROPPED, "it is no longer true"
            elif case is None or case.customer_id is None or address is None:
                n.state, n.error = NoticeState.FAILED, "we have no way to reach the customer there"
            else:
                self.messenger.tell(n.channel, address, case.customer_id, n.text, reference=n.case_id)
                n.state, n.sent_at, n.error = NoticeState.SENT, self.clock(), None
        except Exception as exc:
            n.error = type(exc).__name__  # the message of an error can carry a phone number
            if _may_have_arrived(exc):
                n.state = NoticeState.UNCLEAR
            elif n.attempts > len(RETRY_AFTER):
                n.state = NoticeState.FAILED
            else:
                n.state, n.next_at = NoticeState.QUEUED, self.clock() + RETRY_AFTER[n.attempts - 1]
        self.store.save_notice(n)
        if n.state is not NoticeState.QUEUED:
            try:
                self.gateway.record(self.tenant_id, "customer_notice", n.request_id, {
                    "case_id": n.case_id, "outcome": n.outcome, "channel": n.channel, "state": n.state.value,
                    "template": n.template, "attempts": n.attempts,
                    "text_sha256": hashlib.sha256(n.text.encode()).hexdigest()})
            except Exception as exc:
                log.warning("message not recorded in evidence: %s", type(exc).__name__)
        return 1 if n.state is NoticeState.SENT else 0

    def _address(self, case: Case, channel: str) -> str | None:
        for c in reversed(case.complaints):
            if c.channel == channel and case.customer_id and c.customer_id == case.customer_id:
                found = self.messenger.address_for(channel, c.reference, case.customer_id)
                if found:
                    return found
        return None

    def will_tell(self, case: Case, request_id: str, channel: str, address: str) -> bool:
        """Whether a message about this request goes (or went) to that address, so nobody sends a second one."""
        return any(n.request_id == request_id and n.channel == channel and n.state in {
            NoticeState.QUEUED, NoticeState.SENDING, NoticeState.SENT} and self._address(case, channel) == address
            for n in self.store.notices(self.tenant_id, case.case_id))

    def for_case(self, case_id: str) -> list[Notice]:
        return self.store.notices(self.tenant_id, case_id)

    def send_again(self, case_id: str, notice_id: str, *, by: str) -> bool:
        """A person decided to send a message that failed, or that may not have arrived, once more."""
        n = next((x for x in self.for_case(case_id) if x.id == notice_id), None)
        if n is None or n.state not in {NoticeState.FAILED, NoticeState.UNCLEAR} or not n.text:
            return False
        self.gateway.record(self.tenant_id, "customer_notice_again", n.request_id, {
            "case_id": case_id, "outcome": n.outcome, "channel": n.channel, "by": by})
        n.state, n.attempts, n.next_at, n.error = NoticeState.QUEUED, 0, self.clock(), None
        self.store.save_notice(n)
        return True

    # ---- in the background ----------------------------------------------------------------
    def start(self, interval: float = 15.0) -> Notices:
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, args=(interval,), name="verita-notices", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _run(self, interval: float) -> None:
        while not self._stop.wait(interval):
            try:
                self.run_once()
            except Exception as exc:  # the database is away: the next round goes on
                self._behind = True
                log.warning("messages not sent: %s", type(exc).__name__)
