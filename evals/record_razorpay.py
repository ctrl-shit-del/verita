"""Record Razorpay test-mode answers as the fixtures the tests replay.

    python evals/record_razorpay.py [yyyy-mm-dd]     # a day with test payments and refunds; default: today

Test keys only. Everything about a person is replaced before it is written, whatever the account holds. The tests in
services/connectors/tests/test_razorpay_source.py describe the documented set of payments, so adjust them to what your
account has.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evals"))

from live_check import load_env  # noqa: E402

from verita_connectors.payments import RazorpayError, RazorpayReader  # noqa: E402

FOLDER = ROOT / "services" / "connectors" / "tests" / "fixtures" / "razorpay"
IST = ZoneInfo("Asia/Kolkata")
FAKE: dict[str, Any] = {"email": "void@razorpay.com", "contact": "+919000090000", "vpa": "success@razorpay",
                        "description": "Test Transaction", "card": None, "upi": None, "customer_id": None,
                        "token_id": None, "receipt": None, "order_receipt": None, "ip": None}


def scrub(x: dict[str, Any]) -> dict[str, Any]:
    out = {k: (FAKE[k] if k in FAKE and v else v) for k, v in x.items()}
    notes = x.get("notes")
    out["notes"] = {k: v for k, v in notes.items() if k == "verita_request"} if isinstance(notes, dict) else []
    return out


def main(argv: list[str]) -> int:
    env = dict(os.environ)
    load_env(ROOT / ".env", env)
    key, secret = env.get("RAZORPAY_KEY_ID", ""), env.get("RAZORPAY_KEY_SECRET", "")
    if not key.startswith("rzp_test_") or not secret:
        print("RAZORPAY_KEY_ID (a test key, rzp_test_...) and RAZORPAY_KEY_SECRET are needed.")
        return 1
    day = datetime.fromisoformat(argv[0] if argv else datetime.now(IST).date().isoformat()).replace(tzinfo=IST)
    start, end = int(day.timestamp()), int((day + timedelta(days=1)).timestamp()) - 1
    reader = RazorpayReader(key, secret)
    pull = reader.start(start, end)
    saved: dict[str, list[dict[str, Any]]] = {
        "payments": reader.read(pull.payments), "refunds": reader.read(pull.refunds), "recon": [], "settlements": []}
    try:
        report = reader.start_settlement(day.date().isoformat())
        saved["recon"] = reader.read(report.lines)
        ids = sorted({str(x["settlement_id"]) for x in saved["recon"] if x.get("settlement_id")})
        saved["settlements"] = [reader.get(f"/v1/settlements/{i}") for i in ids]
    except RazorpayError as exc:
        print(f"no settlement report: {exc}")
    for name, rows in saved.items():
        doc = {"entity": "collection", "count": len(rows), "items": [scrub(x) for x in rows]}
        (FOLDER / f"{name}.json").write_text(json.dumps(doc, indent=1) + "\n")
        print(f"{name}: {len(rows)}")
    (FOLDER / "manifest.json").write_text(json.dumps({
        "origin": "recorded", "checked": datetime.now(IST).date().isoformat(), "from": start, "to": end,
        "recon_day": day.date().isoformat()}, indent=1) + "\n")
    print("Look through the files before you commit them.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
