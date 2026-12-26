"""Short scenes for `make demo-disputes`: real parsers, Razorpay data, a UDIR complaint, a refund that fails later,
and what the customer is told each time. Everything runs on local mocks and made-up data."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from verita_connectors.payments import RazorpayReader
from verita_disputes import Case, Complaint, Kind, Rail
from verita_disputes.parsers import CsvFormat
from verita_disputes.udir_mock import MockUdir

from . import ROOT
from .stack import Stack

IST = ZoneInfo("Asia/Kolkata")
ASHA = "919876500001"
RAZORPAY = ROOT / "services" / "connectors" / "tests" / "fixtures" / "razorpay"
EXAMPLE_BANK_FILE = ROOT / "services" / "disputes" / "tests" / "fixtures" / "example_bank_settlement.txt"
LEDGER = "txn_id,utr,customer_id,amount,status,posted_at,rail\n"

# The worked example of docs/parsers.md.
EXAMPLE_BANK = CsvFormat(
    kind=Kind.SETTLEMENT, format_id="example-bank-settlement", version="1", delimiter="|",
    columns=("txn ref", "bank rrn", "txn amt", "result", "settled on"), utr="txn ref", rrn="bank rrn",
    amount="txn amt", at="settled on", status="result", statuses={"paid": "credited", "rtn": "returned"})


def _razorpay_answers(request: httpx.Request) -> httpx.Response:
    """Razorpay's API, answered from the test fixtures. Only what a pull of payments and refunds asks for."""
    q, path = request.url.params, request.url.path.removeprefix("/v1/")

    def items(name: str) -> list[dict[str, Any]]:
        return list(json.loads((RAZORPAY / f"{name}.json").read_text())["items"])

    if path.endswith("/refunds"):
        rows = [r for r in items("refunds") if r["payment_id"] == path.split("/")[1]]
    elif "/" in path:
        return httpx.Response(200, json=next(x for x in items("payments") if x["id"] == path.split("/")[1]))
    else:
        rows = items(path)
    skip = int(q.get("skip", 0))
    return httpx.Response(200, json={"items": rows[skip:skip + int(q.get("count", 10))]})


class Scenes:
    def __init__(self, stack: Stack, udir: MockUdir) -> None:
        self.st, self.udir, self.svc = stack, udir, stack.world.disputes
        self.yesterday = str(datetime.now(IST).date() - timedelta(days=1))  # so the clocks are live on any day

    def _debit(self, utr: str, amount: str, day: str, rail: str = "upi_p2p") -> None:
        self.svc.sources.load(f"ledger_{utr}.csv", (
            f"{LEDGER}L-{utr},{utr},cust_asha,{amount},DEBIT,{day}T10:00:00+05:30,{rail}").encode())

    def _complain(self, utr: str, *channels: str, rail: Rail = Rail.UPI_P2P) -> Case:
        for ch in channels:
            case = self.svc.intake(Complaint(channel=ch, reference=f"{ch}-{utr}", customer_id="cust_asha"),
                                   utr=utr, rail=rail)
        return case

    def _finish(self, case: Case) -> Case:
        case = self.svc.submit(case.case_id)
        return self.svc.decide(case.case_id, by="maya@acme", accept=True, reason="the files agree")

    def _told(self, case: Case) -> list[str]:
        self.svc.notices.run_once()
        return [f"to the customer by {n.channel} ({n.state.value}): {n.text}"
                for n in self.svc.notices.for_case(case.case_id)]

    @staticmethod
    def _found(case: Case) -> str:
        r = case.reconciliation
        assert r is not None
        lines = ", ".join(f"{x.file}#{x.line} {x.status.replace('_', ' ')}" for x in r.records)
        return f"{case.case_id}: {r.outcome.value.replace('_', ' ')} ({r.rule}) from {lines or 'no readable line'}"

    @staticmethod
    def _next(case: Case) -> str:
        r = case.recommendation
        assert r is not None
        return r.action.value.replace("_", " ") + (f" with the {r.against.replace('_', ' ')}" if r.against else "")

    def bank_file(self) -> list[str]:
        self.svc.sources.registry.register(EXAMPLE_BANK)
        self._debit("EXB0002", "250.50", self.yesterday)
        self._debit("EXB0003", "99.00", self.yesterday)
        report = self.svc.sources.load(EXAMPLE_BANK_FILE.name, EXAMPLE_BANK_FILE.read_bytes())
        case, unclear = self._complain("EXB0002", "whatsapp", "email"), self._complain("EXB0003", "app")
        out = [f"{report.file} was read as {report.parser}", self._found(case),
               f"{self._found(unclear)}. One row was unreadable: {unclear.reconciliation.quarantined[0].reason}"
               if unclear.reconciliation else ""]
        return out + self._told(self._finish(case))

    def razorpay(self) -> list[str]:
        window = json.loads((RAZORPAY / "manifest.json").read_text())
        reader = RazorpayReader("rzp_test_demo", "demo",
                                client=httpx.Client(transport=httpx.MockTransport(_razorpay_answers)))
        snap = reader.run(reader.start(window["from"], window["to"]))
        self.svc.sources.load(snap.name, snap.data)
        self._debit("635800000003", "500.00", self.yesterday, "upi_p2m")
        case = self._complain("635800000003", "sms", rail=Rail.UPI_P2M)
        out = [f"pulled {len(snap.data.splitlines()) - 1} payments and refunds", self._found(case),
               f"we are the payer's bank and the money isn't back: {self._next(case)}"]
        case = self._finish(case)
        today = datetime.now(IST).date()
        self.svc.sources.load("statement_635800000003.csv", (
            "value_date,description,utr,debit,credit,balance\n"
            f"{today},UPI return,635800000003,,500.00,900000.00").encode())
        case = self.svc.refresh(case.case_id)
        out.append(f"our bank statement shows it came back on {today}: {self._next(case)}")
        return [*out, *self._told(self._finish(case))]

    def udir_complaint(self) -> list[str]:
        self._debit("635900000042", "820.00", str(datetime.now(IST).date()))
        crn = self.udir.receive("635900000042", amount="820.00")
        self.svc.poll_portal()
        case = self._complain("635900000042", "widget")
        d = case.deadline
        assert d is not None
        return [f"{crn} came in from another bank and joined {case.case_id} with the customer's own complaint",
                f"the portal wants an answer by {d.portal_due}, the regulation by {d.due}: {d.days_left} day(s) left"]

    def rejection(self) -> list[str]:
        self._debit("EXB0001", "1500.00", self.yesterday)
        case = self._complain("EXB0001", "whatsapp")
        return [self._found(case), *self._told(self._finish(case))]

    def refund_fails_later(self) -> list[str]:
        rz, utr = self.st.world.razorpay, "635800000088"
        rz.payments["pay_A3"]["rrn"] = utr
        self._debit(utr, "400.00", str(datetime.now(IST).date()), "upi_p2m")
        body, sig = self.st.whatsapp.inbound(ASHA, text="please refund the late fee")
        self.st.client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sig})
        refund = next(r for r in rz.refunds if rz.refunds[r]["payment_id"] == "pay_A3")
        out = []
        for outcome in ("processed", "failed"):
            body, sig = rz.settle(refund, outcome)
            answer = self.st.client.post("/v1/webhooks/razorpay", content=body, headers={"X-Razorpay-Signature": sig})
            out.append(f"signed webhook refund.{outcome}: {answer.status_code}")
            if outcome == "processed":
                case = self.svc.submit(self._complain(utr, "whatsapp", rail=Rail.UPI_P2M).case_id)
                out.append(f"{case.case_id} is {case.status.value}: the refund shows")
        case = self.svc.get(case.case_id)
        state = next(r.state.value for r in self.st.world.gateway.list_requests(self.svc.tenant_id)
                     if r.result and r.result.reference == refund)
        return [*out, f"{case.case_id} is open again; the refund request is {state}", *self._told(case)]

    def compensation(self) -> list[str]:
        utr, paid = "635900000077", datetime.now(IST).date() - timedelta(days=9)  # an ATM withdrawal: T + 5
        self._debit(utr, "650.00", str(paid), "atm")
        self.svc.sources.load("settlement_late.csv", (
            f"utr,rrn,amount,credit_status,settlement_date\n{utr},{utr},650.00,N,{paid + timedelta(days=1)}").encode())
        case = self._complain(utr, "sms", rail=Rail.ATM)
        return self._told(self._finish(case))

    def play(self) -> list[tuple[str, list[str]]]:
        return [("A bank's own settlement layout", self.bank_file()),
                ("Payments pulled from Razorpay (test fixtures)", self.razorpay()),
                ("The money had arrived after all: rejected", self.rejection()),
                ("An ATM paid out nothing, four days late: reversed, and compensation paid", self.compensation()),
                ("A complaint from the UDIR mock", self.udir_complaint()),
                ("A refund that fails later", self.refund_fails_later())]
