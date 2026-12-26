"""Record real Razorpay test-mode answers next to the hand-written fixtures, in fixtures/razorpay/recorded/.

    make record-razorpay                               # today
    make record-razorpay ARGS="--date 2026-12-24"      # one day
    make record-razorpay ARGS="--since 2026-12-20"     # from that day to today

Test keys only. Everything about a person is replaced before it is written, whatever the account holds. The recording
goes to a temporary folder first and replaces the last one only when it isn't empty and passes the checks below; until
then nothing is touched.

The hand-written scenarios one folder up are never changed. If a test then says that they lack a field which the real
API returns, add it to them.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evals"))

from live_check import load_env  # noqa: E402

from verita_connectors.payments import RazorpayError, RazorpayReader  # noqa: E402
from verita_connectors.payments.razorpay_source import PAYMENT_ID, Interrupted  # noqa: E402

FOLDER = ROOT / "services" / "connectors" / "tests" / "fixtures" / "razorpay" / "recorded"
IST = ZoneInfo("Asia/Kolkata")
FILES = ("payments", "refunds", "recon", "settlements")
MAX_DAYS = 90  # the settlement report is asked for day by day
FAKE: dict[str, Any] = {"email": "void@razorpay.com", "contact": "+919000090000", "vpa": "success@razorpay",
                        "description": "Test Transaction", "name": "Test Customer", "last4": "1111",
                        "token_iin": "411111", "iin": "411111", "account_number": "0000000000", "customer_id": None,
                        "token_id": None, "receipt": None, "order_receipt": None, "ip": None}
Item = dict[str, Any]
Recording = dict[str, list[Item]]


def _without_people(v: Any) -> Any:
    """The same shape at any depth, such as a payment's card, with the personal values replaced."""
    if isinstance(v, dict):
        return {k: (FAKE[k] if k in FAKE and x else _without_people(x)) for k, x in v.items()}
    return [_without_people(x) for x in v] if isinstance(v, list) else v


def scrub(x: Item) -> Item:
    out = _without_people(x)
    notes = x.get("notes")
    out["notes"] = {k: v for k, v in notes.items() if k == "verita_request"} if isinstance(notes, dict) else []
    return out


# ---- record ------------------------------------------------------------------------------------
def record(reader: RazorpayReader, first: date, last: date) -> Recording:
    """Everything between two days, and the payments and settlements it refers to."""
    start, end = _midnight(first), _midnight(last + timedelta(days=1)) - 1
    pull = reader.start(start, end)
    payments = {str(p["id"]): p for p in reader.read(pull.payments)}
    refunds = reader.read(pull.refunds)
    recon: dict[str, Item] = {}
    try:
        for n in range((last - first).days + 1):
            for x in reader.read(reader.start_settlement((first + timedelta(days=n)).isoformat()).lines):
                recon[identity(x)] = x
    except Interrupted:
        raise  # it may well exist: don't record that there is none
    except RazorpayError as exc:
        print(f"no settlement report with these keys: {exc}")
        recon = {}
    named = {str(r["payment_id"]) for r in refunds} | {_payment_of(x) for x in recon.values()}
    for payment_id in sorted(p for p in named - set(payments) if PAYMENT_ID.fullmatch(p)):
        payments[payment_id] = reader.payment(payment_id)
    ids = sorted({str(x["settlement_id"]) for x in recon.values() if x.get("settlement_id")})
    found = {"payments": list(payments.values()), "refunds": refunds, "recon": list(recon.values()),
             "settlements": [reader.get(f"/v1/settlements/{i}") for i in ids]}
    return {name: [scrub(x) for x in rows] for name, rows in found.items()}


def _midnight(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=IST).timestamp())


def _payment_of(line: Item) -> str:
    return str(line.get("payment_id") or (line.get("entity_id") if line.get("type") == "payment" else "") or "")


def identity(x: Item) -> str:
    return str(x.get("id") or f"{x.get('type')}:{x.get('entity_id')}")


# ---- check -------------------------------------------------------------------------------------
def _whole(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _word(v: Any) -> bool:
    return isinstance(v, str) and bool(v)


def _id(prefix: str) -> Callable[[Any], bool]:
    return lambda v: isinstance(v, str) and re.fullmatch(prefix + "_[A-Za-z0-9]+", v) is not None


SCHEMA: dict[str, dict[str, Callable[[Any], bool]]] = {
    "payments": {"id": _id("pay"), "entity": lambda v: v == "payment", "amount": _whole, "currency": _word,
                 "status": _word, "method": _word, "amount_refunded": _whole, "created_at": _whole,
                 "acquirer_data": lambda v: isinstance(v, dict) or v == []},
    "refunds": {"id": _id("rfnd"), "entity": lambda v: v == "refund", "amount": _whole, "currency": _word,
                "payment_id": _id("pay"), "status": _word, "created_at": _whole},
    "recon": {"entity_id": _word, "type": _word, "debit": _whole, "credit": _whole, "amount": _whole,
              "currency": _word, "settled": lambda v: isinstance(v, bool)},
    "settlements": {"id": _id("setl"), "entity": lambda v: v == "settlement", "amount": _whole, "status": _word,
                    "created_at": _whole},
}
PERSONAL = re.compile(r"[\w.+-]+@[\w.-]+|\+\d{10,15}")


def problems(folder: Path) -> list[str]:
    """What is wrong with a recording on disk. Names fields and ids, never values."""
    out: list[str] = []
    rows: Recording = {}
    for name in FILES:
        doc = json.loads((folder / f"{name}.json").read_text(encoding="utf-8"))
        rows[name] = doc["items"]
        if doc["count"] != len(rows[name]):
            out.append(f"{name}: count doesn't match")
        seen: set[str] = set()
        for x in rows[name]:
            who = identity(x)
            out += [f"{name} {who}: {'bad' if f in x else 'missing'} {f}"
                    for f, good in SCHEMA[name].items() if f not in x or not good(x[f])]
            if who in seen:
                out.append(f"{name} {who}: twice")
            seen.add(who)
            if set(PERSONAL.findall(json.dumps(x))) - set(map(str, FAKE.values())):
                out.append(f"{name} {who}: something that looks like an email address, UPI id or phone number")
    paid, settled = ({x.get("id") for x in rows[n]} for n in ("payments", "settlements"))
    out += [f"refunds {identity(r)}: its payment isn't recorded" for r in rows["refunds"]
            if r.get("payment_id") not in paid]
    for x in rows["recon"]:
        if x.get("type") in {"payment", "refund"} and _payment_of(x) not in paid:
            out.append(f"recon {identity(x)}: its payment isn't recorded")
        if x.get("settlement_id") and x["settlement_id"] not in settled:
            out.append(f"recon {identity(x)}: its settlement isn't recorded")
    return out


# ---- compare and replace -------------------------------------------------------------------------
def _some(ids: Sequence[str]) -> str:
    return ", ".join(ids[:3]) + (f" and {len(ids) - 3} more" if len(ids) > 3 else "")


def differences(old: Path, new: Path) -> list[str]:
    out = []
    for name in FILES:
        before, after = ({identity(x): x for x in json.loads((f / f"{name}.json").read_text(encoding="utf-8"))["items"]}
                         if (f / f"{name}.json").exists() else {} for f in (old, new))
        parts = [f"{what} {_some(ids)}" for what, ids in (
            ("added", [i for i in after if i not in before]), ("removed", [i for i in before if i not in after]),
            ("changed", [i for i in after if i in before and after[i] != before[i]])) if ids]
        fields = [{k for x in rows.values() for k in x} for rows in (before, after)]
        if before and after:
            parts += [f"{what} {', '.join(sorted(keys))}" for what, keys in (
                ("new fields", fields[1] - fields[0]), ("fields gone", fields[0] - fields[1])) if keys]
        line = f"{name}: {len(before)} -> {len(after)}" + (f" ({'; '.join(parts)})" if parts else " (no change)")
        out.append(line + ("  WARNING: now empty" if before and not after else ""))
    return out


def replace(folder: Path, new: Path) -> None:
    """All files or none: if one can't be replaced, the others go back."""
    names = [f"{n}.json" for n in (*FILES, "manifest")]
    before = {n: (folder / n).read_bytes() for n in names if (folder / n).exists()}
    try:
        for n in names:
            os.replace(new / n, folder / n)
    except OSError:
        for n in names:
            if n in before:
                (folder / n).write_bytes(before[n])
            else:
                (folder / n).unlink(missing_ok=True)
        raise


def save(folder: Path, found: Recording, first: date, last: date) -> int:
    if not any(found.values()):
        print(f"Nothing found from {first} to {last}: no payments, refunds or settlements. Nothing was written."
              " Try --date or --since.")
        return 1
    folder.mkdir(parents=True, exist_ok=True)
    # next to the last recording, so that moving a file into place is one step
    with tempfile.TemporaryDirectory(prefix=".recording-", dir=folder.parent) as tmp:
        new = Path(tmp)
        for name in FILES:
            doc = {"entity": "collection", "count": len(found[name]), "items": found[name]}
            (new / f"{name}.json").write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
        (new / "manifest.json").write_text(json.dumps({
            "origin": "recorded", "checked": datetime.now(IST).date().isoformat(), "from": _midnight(first),
            "to": _midnight(last + timedelta(days=1)) - 1, "recon_day": last.isoformat()}, indent=1) + "\n",
            encoding="utf-8")
        if wrong := problems(new):
            print("The recording failed its check, so nothing was written:")
            print("\n".join(f"  {p}" for p in wrong[:20]))
            return 1
        summary = differences(folder, new)
        replace(folder, new)
    print(f"Recorded in {folder}:")
    print("\n".join(f"  {s}" for s in summary))
    print("Look through the files before you commit them.")
    return 0


def days(argv: Sequence[str] | None, today: date) -> tuple[date, date]:
    ap = argparse.ArgumentParser(description="Record Razorpay test-mode answers.")
    when = ap.add_mutually_exclusive_group()
    when.add_argument("--date", type=date.fromisoformat, metavar="YYYY-MM-DD", help="one day (default: today)")
    when.add_argument("--since", type=date.fromisoformat, metavar="YYYY-MM-DD", help="from this day to today")
    args = ap.parse_args(argv)
    first = args.date or args.since or today
    last = today if args.since else first
    if first > today:
        ap.error("that day hasn't come yet")
    if (last - first).days >= MAX_DAYS:
        ap.error(f"at most {MAX_DAYS} days at once")
    return first, last


def main(argv: Sequence[str] | None = None) -> int:
    first, last = days(argv, datetime.now(IST).date())
    env = dict(os.environ)
    load_env(ROOT / ".env", env)
    key, secret = env.get("RAZORPAY_KEY_ID", ""), env.get("RAZORPAY_KEY_SECRET", "")
    if not key.startswith("rzp_test_") or not secret:
        print("RAZORPAY_KEY_ID (a test key, rzp_test_...) and RAZORPAY_KEY_SECRET are needed.")
        return 1
    try:
        found = record(RazorpayReader(key, secret), first, last)
    except RazorpayError as exc:
        print(f"Razorpay didn't answer in full, so nothing was written: {exc}")
        return 1
    return save(FOLDER, found, first, last)


if __name__ == "__main__":
    sys.exit(main())
