"""Sample source files for the dispute sandbox: one payment per reconciliation situation.

Dates are relative to "yesterday" in India time, so the T+1 clocks are live whenever you run it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from verita_disputes import SourceRecord, Sources

IST = ZoneInfo("Asia/Kolkata")

# utr: (customer, rail, amount, ledger, gateway, switch_code, settlement, day offset from yesterday)
# settlement: C credited, R returned to the payer's bank the next day, N not credited and not back
CASES: dict[str, tuple[str, str, str, list[str], str | None, str | None, str | None, int]] = {
    "UTR1001": ("cust_asha", "upi_p2p", "1500.00", ["DEBIT"], "FAILED", "U30", "R", 0),       # not credited
    "UTR1002": ("cust_asha", "upi_p2p", "2000.00", ["DEBIT"], "SUCCESS", "00", "C", 0),      # credited
    "UTR1003": ("cust_vikram", "upi_p2p", "750.00", ["DEBIT", "REVERSAL"], "FAILED", "U30", None, -1),
    "UTR1004": ("cust_asha", "upi_p2p", "300.00", ["DEBIT"], "PENDING", "RB", None, 0),      # pending
    "UTR1005": ("cust_vikram", "upi_p2p", "5000.00", ["DEBIT"], "FAILED", "U30", "C", 0),    # conflict
    "UTR1006": ("cust_asha", "upi_p2p", "1200.00", ["DEBIT"], "FAILED", "U30", "R", 0),      # amount mismatch
    "UTR1008": ("cust_asha", "upi_p2p", "450.00", ["DEBIT"], "FAILED", "U30", None, 0),  # all failed; bank says back
    "UTR1009": ("cust_vikram", "upi_p2m", "899.00", ["DEBIT"], "FAILED", "ZM", "N", -3),     # merchant, T+5
    "UTR1010": ("cust_vikram", "upi_p2p", "60000.00", ["DEBIT"], "FAILED", "U30", "R", 0),   # large
    "UTR1011": ("cust_asha", "upi_p2p", "650.00", ["DEBIT"], "FAILED", "U30", "N", -4),      # late, and not back
}
# UTR1007 deliberately has no ledger line (wrong reference).


def _yesterday(clock: Callable[[], datetime] | None) -> date:
    now = clock() if clock else datetime.now(UTC)
    return now.astimezone(IST).date() - timedelta(days=1)


def sample_files(base: date) -> dict[str, bytes]:
    ledger = ["txn_id,utr,customer_id,amount,status,posted_at,rail"]
    gateway = ["utr,rrn,amount,status,updated_at"]
    switch: list[str] = []
    settlement = ["utr,rrn,amount,credit_status,settlement_date"]
    statement = ["value_date,description,utr,debit,credit,balance"]
    for i, (utr, (cust, rail, amount, entries, gw, sw, st, offset)) in enumerate(CASES.items(), start=1):
        day = base + timedelta(days=offset)
        rrn = f"6{day:%y%j}{i:05d}"
        for j, entry in enumerate(entries):
            ts = datetime(day.year, day.month, day.day, 10 + j, 15, tzinfo=IST).isoformat()
            ledger.append(f"L{i:04d}{j},{utr},{cust},{amount},{entry},{ts},{rail}")
        if gw:
            gateway.append(f"{utr},{rrn},{amount},{gw},{day}T10:16:00+05:30")
        if sw:
            sw_amount = "1210.00" if utr == "UTR1006" else amount
            switch.append(json.dumps({"utr": utr, "rrn": rrn, "amount": sw_amount, "resp_code": sw,
                                      "ts": f"{day}T10:15:30+05:30"}))
        if st:
            settlement.append(f"{utr},{rrn},{amount},{st},{day + timedelta(days=1)}")
        if utr == "UTR1008":
            statement.append(f"{day + timedelta(days=1)},UPI return,{utr},,{amount},900000.00")
    return {"statement_day.csv": "\n".join(statement).encode(), "ledger_day.csv": "\n".join(ledger).encode(),
            "gateway_day.csv": "\n".join(gateway).encode(),
            "switch_day.jsonl": "\n".join(switch).encode(), "settlement_day.csv": "\n".join(settlement).encode()}


def dispute_sources(clock: Callable[[], datetime] | None = None) -> Sources:
    s = Sources()
    files = sample_files(_yesterday(clock))
    s.load("ledger_day.csv", files["ledger_day.csv"])
    s.load("gateway_day.csv", files["gateway_day.csv"])
    s.load("switch_day.jsonl", files["switch_day.jsonl"])
    s.load("settlement_day.csv", files["settlement_day.csv"])
    s.load("statement_day.csv", files["statement_day.csv"])
    return s


def _post_reversal(sources: Sources) -> Callable[[str, int, str], None]:
    """The mock back office posts a reversal line to the ledger feed, like core banking would."""

    def post(utr: str, amount_paise: int, posting_id: str) -> None:
        sources.records.append(SourceRecord(source="ledger", utr=utr, amount_paise=amount_paise, status="reversed",
                                            at=datetime.now(IST).isoformat(), file="ledger_live", line=0,
                                            raw={"posting_id": posting_id}))

    return post


def add_settlement(sources: Sources, utr: str, credit_status: str) -> None:
    """Simulate a late settlement file arriving for one payment."""
    base = next(r for r in sources.records if r.utr == utr and r.source == "ledger")
    data = f"utr,rrn,amount,credit_status,settlement_date\n{utr},,{base.amount_paise / 100:.2f},{credit_status}," \
           f"{date.today()}".encode()
    sources.load(f"settlement_late_{utr}.csv", data)


def synthetic_cases(sources: Sources, n: int, *, base: date, start: int = 5000, amount: str = "400.00",
                    rail: str = "upi_p2p") -> list[str]:
    """n more 'debited, not credited' payments, for shadow-mode volume."""
    utrs = []
    lines = ["txn_id,utr,customer_id,amount,status,posted_at,rail"]
    settle = ["utr,rrn,amount,credit_status,settlement_date"]
    gw = ["utr,rrn,amount,status,updated_at"]
    sw: list[str] = []
    for k in range(start, start + n):
        utr = f"UTR{k}"
        utrs.append(utr)
        lines.append(f"S{k},{utr},cust_asha,{amount},DEBIT,{base}T09:00:00+05:30,{rail}")
        gw.append(f"{utr},,{amount},FAILED,{base}T09:00:05+05:30")
        sw.append(json.dumps({"utr": utr, "amount": amount, "resp_code": "U30", "ts": f"{base}T09:00:04+05:30"}))
        settle.append(f"{utr},,{amount},R,{base + timedelta(days=1)}")
    sources.load(f"ledger_synth_{start}.csv", "\n".join(lines).encode())
    sources.load(f"gateway_synth_{start}.csv", "\n".join(gw).encode())
    sources.load(f"switch_synth_{start}.jsonl", "\n".join(sw).encode())
    sources.load(f"settlement_synth_{start}.csv", "\n".join(settle).encode())
    return utrs


