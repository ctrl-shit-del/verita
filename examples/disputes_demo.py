"""Dispute-operations demo: seeded cases, shadow decisions and a slice ready for autonomy.

    make demo-disputes      # then open http://localhost:8080/workspace

Sign in with one of the dev keys:
    rev-maya-dev   reviewer (approval limit Rs 15,000)
    adm-ravi-dev   admin
    adm-neha-dev   admin (a second admin, so you can try two-person publishing)

What is seeded (all mock data, dated from today in India time):
- a dozen cases covering every reconciliation outcome: not credited, credited, already reversed, pending,
  sources disagree, amount mismatch, unknown reference, a merchant payment on T+5, a large amount,
  and one already four days past its deadline with compensation building up
- one payment reported on WhatsApp, email and the dispute portal, merged into a single case
- 90 earlier shadow decisions by two reviewers: the "501-2,000" slice is eligible for autonomy,
  the "up to 500" slice is blocked by one costly error
- six scenes, printed at startup: a bank's own file layout with an unreadable row, payments pulled from Razorpay (test
  fixtures), a rejection, a late reversal with compensation, a complaint from the UDIR mock, and a refund that a signed
  webhook later reports as failed. Each shows what the customer is told

Try: open Cases, decide a case, download its evidence pack, then go to Autonomy and propose the
eligible slice as ravi, and publish it as neha.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from sandbox import TENANT, demo_config
from sandbox.dispute_scenes import Scenes
from sandbox.disputes_data import synthetic_cases
from sandbox.stack import build_stack
from verita_disputes import Action, Complaint, Rail, UdirPortal
from verita_disputes.udir_mock import MockUdir, build_app

IST = ZoneInfo("Asia/Kolkata")
udir = MockUdir()
_portal = UdirPortal("http://testserver", udir.org_id, client=TestClient(build_app(udir)))  # type: ignore[arg-type]
stack = build_stack(autonomy_samples=40, portal=_portal, **demo_config("disputes-demo"))  # one scene refunds from chat
app = stack.app
_svc = stack.world.disputes


def _open(utr: str, channel: str = "whatsapp", rail: Rail = Rail.UPI_P2P) -> str:
    return _svc.intake(Complaint(channel=channel, reference=f"{channel}-{utr}", customer_id="cust_asha"),
                       utr=utr, rail=rail).case_id


def seed() -> None:
    for utr in ("UTR1001", "UTR1002", "UTR1003", "UTR1004", "UTR1005", "UTR1006", "UTR1007", "UTR1008",
                "UTR1010", "UTR1011"):
        _open(utr)
    _open("UTR1009", rail=Rail.UPI_P2M)
    _open("UTR1001", "email")
    _open("UTR1001", "udir")

    yesterday = datetime.now(IST).date() - timedelta(days=1)
    for i, utr in enumerate(synthetic_cases(_svc.sources, 46, base=yesterday, start=9000)):
        case = _svc.submit(_open(utr, "app"))
        if i == 7:  # one reviewer refuses a recommended reversal: a costly error for this slice
            _svc.decide(case.case_id, by="maya@acme", accept=False, alternative=Action.REJECT,
                        reason="beneficiary bank confirmed the credit by phone")
        else:
            _svc.decide(case.case_id, by=("maya@acme", "neha@acme")[i % 2], accept=True,
                        reason="settlement file shows R")
    for i, utr in enumerate(synthetic_cases(_svc.sources, 44, base=yesterday, start=9500, amount="1800.00")):
        case = _svc.submit(_open(utr, "app"))
        _svc.decide(case.case_id, by=("neha@acme", "maya@acme")[i % 2], accept=True,
                    reason="settlement file shows R")

    _svc.submit(_svc.store.by_utr(TENANT, "UTR1004").case_id)  # pending at its deadline: chased on the portal
    _svc.submit(_svc.store.by_utr(TENANT, "UTR1001").case_id)  # waiting for a person



seed()

if __name__ == "__main__":
    import uvicorn

    for title, lines in Scenes(stack, udir).play():
        print(f"\n{title}\n" + "\n".join(f"  {x}" for x in lines), flush=True)
    print(flush=True)
    _svc.notices.start(5)
    print("Verita dispute demo: http://localhost:8080/workspace  (keys: rev-maya-dev, adm-ravi-dev, adm-neha-dev)",
          flush=True)
    uvicorn.run(app, host="127.0.0.1", port=8080, log_level="warning")
