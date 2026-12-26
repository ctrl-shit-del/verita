"""Razorpay as a reconciliation source, replayed from fixtures/razorpay. No network."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from razorpay_replay import MANIFEST, RECORDED, Replay, items

from verita_connectors.payments import Interrupted, RazorpayError, RazorpayReader, RazorpayRefundConnector
from verita_disputes import Outcome, Sources
from verita_gateway import PaidBack

WINDOW = (MANIFEST["from"], MANIFEST["to"])
LEDGER = "txn_id,utr,customer_id,amount,status,posted_at,rail\n"


def reader(replay: Replay, **kw: Any) -> tuple[RazorpayReader, list[float]]:
    waits: list[float] = []
    return RazorpayReader("rzp_test_x", "s", client=httpx.Client(transport=replay), sleep=waits.append,
                          jitter=lambda: 0.5, **{"page": 2, "recon_page": 2, **kw}), waits


def sources(*debits: tuple[str, str], replay: Replay | None = None) -> Sources:
    r, _ = reader(replay or Replay())
    s = Sources()
    for snap in (r.run(r.start(*WINDOW)), r.run_settlement(r.start_settlement(MANIFEST["recon_day"]))):
        report = s.load(snap.name, snap.data)
        assert not report.quarantined
    s.load("ledger.csv", (LEDGER + "\n".join(f"L{i},{utr},cust_test,{amount},DEBIT,2026-12-24T10:00:00+05:30,upi_p2m"
                                             for i, (utr, amount) in enumerate(debits))).encode())
    return s


def test_every_page_is_read_and_personal_fields_are_dropped() -> None:
    replay = Replay()
    r, _ = reader(replay)
    snap = r.run(r.start(*WINDOW))
    rows = [json.loads(x) for x in snap.data.decode().splitlines()]
    assert [x["entity"] for x in rows[1:]].count("payment") == len(replay.data["payments"])
    assert [x["entity"] for x in rows[1:]].count("refund") == len(replay.data["refunds"])
    assert sum(p.startswith("/v1/payments?") for p in replay.paths) == 4  # 6 payments, 2 at a time, and an empty page
    assert all(x["international"] is False for x in rows[1:] if x["entity"] == "payment")  # para 4.3 needs it
    for private in (b"void@razorpay.com", b"9000090000", b"success@razorpay", b"Test Transaction"):
        assert private not in snap.data


def test_the_same_data_gives_the_same_file_so_loading_it_again_does_nothing() -> None:
    a, b = (reader(Replay(), page=n)[0] for n in (2, 100))
    first, second = a.run(a.start(*WINDOW)), b.run(b.start(*WINDOW))
    assert first == second
    s = Sources()
    s.load(first.name, first.data)
    assert s.load(second.name, second.data).already_loaded


@pytest.mark.parametrize("trouble", [429, 503, httpx.ReadTimeout("slow"), httpx.ConnectError("no")])
def test_it_backs_off_and_carries_on(trouble: Any) -> None:
    calm, _ = reader(Replay())
    r, waits = reader(Replay({1: trouble, 2: trouble}))
    assert r.run(r.start(*WINDOW)) == calm.run(calm.start(*WINDOW))
    assert waits == ([10.5, 10.5] if isinstance(trouble, int) else [1.5, 3.0])  # Retry-After, or doubling, with jitter


def test_an_interrupted_pull_resumes_where_it_stopped() -> None:
    replay = Replay(dict.fromkeys(range(2, 5), 429))
    r, _ = reader(replay, max_attempts=3)
    pull = r.start(*WINDOW)
    with pytest.raises(Interrupted, match="429"):
        r.run(pull)
    read_before = replay.paths[:2]
    snap = r.run(pull)
    calm, _ = reader(Replay())
    assert snap == calm.run(calm.start(*WINDOW))
    assert not set(read_before) & set(replay.paths[5:])  # pages already read aren't asked for again


def test_a_refusal_or_a_stuck_list_is_an_error_not_an_empty_file() -> None:
    r, _ = reader(Replay({0: 401}))
    with pytest.raises(RazorpayError, match="401"):
        r.run(r.start(*WINDOW))
    one = Replay().data["payments"][:2]
    stuck, _ = reader(httpx.MockTransport(lambda _: httpx.Response(200, json={"items": one})))  # type: ignore[arg-type]
    with pytest.raises(RazorpayError, match="same page"):
        stuck.run(stuck.start(*WINDOW))
    odd, _ = reader(httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True})))  # type: ignore[arg-type]
    with pytest.raises(RazorpayError, match="no items"):
        odd.run(odd.start(*WINDOW))


def test_a_refund_of_an_older_payment_brings_its_payment_along() -> None:
    r, _ = reader(Replay())
    snap = r.run(r.start(MANIFEST["from"] + 3600, MANIFEST["to"]))  # after every payment, before the refunds
    s = Sources()
    assert not s.load(snap.name, snap.data).quarantined
    assert {x.raw["payment_id"] for x in s.for_reference("635800000001")} == {"pay_Test0000000001"}


@pytest.mark.parametrize(("utr", "amount", "outcome", "rule"), [
    ("635800000001", "1500.00", Outcome.CONFLICT, "RC-13"),  # two refunds that don't add up to all of it
    ("5733649", "899.00", Outcome.ALREADY_REVERSED, "RC-11"),  # refunded in full
    ("635800000003", "500.00", Outcome.NOT_CREDITED, "RC-7"),  # failed at the gateway
    ("635800000005", "1200.00", Outcome.PENDING, "RC-9"),  # captured, but its settlement failed
    ("635800000006", "999.00", Outcome.PENDING, "RC-12"),  # a refund still on its way
])
def test_what_reconciliation_makes_of_it(utr: str, amount: str, outcome: Outcome, rule: str) -> None:
    r = sources((utr, amount)).reconcile(utr)
    assert (r.outcome, r.rule) == (outcome, rule)
    assert all(rec.file_sha256 and rec.line for rec in r.records)


def test_a_settled_payment_counts_as_credited() -> None:
    replay = Replay()
    replay.data["settlements"][1]["status"] = "processed"
    r = sources(("635800000005", "1200.00"), replay=replay).reconcile("635800000005")
    assert r.outcome is Outcome.CREDITED and r.statuses["settlement"] == "credited"


def test_a_failed_refund_is_not_money_back() -> None:
    replay = Replay()
    for x in replay.data["refunds"]:
        x["status"] = "failed"
    for p in replay.data["payments"]:
        p["amount_refunded"] = 0
    s = sources(("5733649", "899.00"), replay=replay)
    assert s.reconcile("5733649").rule == "RC-9"
    assert "refund_failed" in {x.status for x in s.for_reference("5733649")}


def test_an_old_snapshot_cannot_undo_a_later_status() -> None:
    late, early = Replay(), Replay()
    early.data["payments"][-1]["status"] = "failed"  # a UPI payment that failed first and was captured on a retry
    r = sources(("635800000001", "1500.00"), replay=late)
    e, _ = reader(early)
    snap = e.run(e.start(*WINDOW))
    r.load(snap.name, snap.data)
    assert r.reconcile("635800000001").statuses["gateway"] == "success"


@pytest.mark.parametrize("line", [
    '{"entity":"payment","id":"pay_X","amount":0,"status":"captured","acquirer_data":{"rrn":"1"}}',
    '{"entity":"payment","id":"pay_X","amount":10.5,"status":"captured","acquirer_data":{"rrn":"1"}}',
    '{"entity":"payment","id":"pay_X","amount":10,"currency":"USD","status":"captured","acquirer_data":{"rrn":"1"}}',
    '{"entity":"payment","id":"pay_X","amount":10,"status":"surprise","acquirer_data":{"rrn":"1"}}',
    '{"entity":"payment","id":"pay_X","amount":10,"status":"captured"}',
    '{"entity":"refund","id":"rfnd_X","payment_id":"pay_Y","amount":10,"status":"processed"}',
    '{"entity":"invoice"}', "[]", "{",
])
def test_lines_it_cannot_be_sure_of_are_quarantined(line: str) -> None:
    s = Sources()
    report = s.load("x.jsonl", ('{"entity":"verita.razorpay.payments","version":"1"}\n' + line).encode())
    assert len(report.quarantined) == 1 and not s.records


def test_without_an_rrn_only_test_mode_goes_by_the_payment_id() -> None:
    replay = Replay()
    for p in replay.data["payments"]:
        p["acquirer_data"] = {}
    client = httpx.Client(transport=replay)
    plain = RazorpayReader("rzp_test_x", "s", client=client)
    s = Sources()
    snap = plain.run(plain.start(*WINDOW))
    assert s.load(snap.name, snap.data).quarantined and not s.for_reference("pay_Test0000000002")
    byid = RazorpayReader("rzp_test_x", "s", client=client, match_on_payment_id=True)
    s = Sources()
    for snap in (byid.run(byid.start(*WINDOW)), byid.run_settlement(byid.start_settlement(MANIFEST["recon_day"]))):
        assert not s.load(snap.name, snap.data).quarantined
    lines = s.for_reference("pay_Test0000000002")
    assert {x.status for x in lines} >= {"success", "refunded"} and all(x.rrn == "" for x in s.records)
    with pytest.raises(ValueError, match="only for test keys"):
        RazorpayReader("rzp_live_x", "s", match_on_payment_id=True)


def test_the_cumulative_rule_reads_the_same_source() -> None:
    replay = Replay()
    conn = RazorpayRefundConnector("rzp_test_x", "s", client=httpx.Client(transport=replay), sleep=lambda _: None)
    conn.reader = reader(replay)[0]  # two at a time
    assert conn.paid_back("refund_payment", "pay_Test0000000001") == [
        PaidBack(300, "req_fixture0000000001"), PaidBack(100, None)]  # the failed one doesn't count
    assert conn.paid_back("refund_payment", "pay_Test0000000006") == [PaidBack(999, None)]  # a pending one does


def test_fixtures_say_where_they_came_from() -> None:
    assert MANIFEST["origin"] == "documented"
    assert json.loads((RECORDED / "manifest.json").read_text())["origin"] == "recorded"


def _fields(value: Any, path: str = "") -> set[str]:
    if isinstance(value, list):
        return set().union(*(_fields(x, path) for x in value))
    if not isinstance(value, dict):
        return set()
    return {f"{path}{k}" for k in value} | set().union(*(_fields(v, f"{path}{k}.") for k, v in value.items()))


@pytest.mark.parametrize("name", ["payments", "refunds", "recon", "settlements"])
def test_the_scenarios_have_every_field_the_real_api_returned(name: str) -> None:
    assert _fields(items(name, RECORDED)) - _fields(items(name)) == set()


def test_the_real_answers_can_be_read() -> None:
    about = json.loads((RECORDED / "manifest.json").read_text())
    replay = Replay(folder=RECORDED)
    r, _ = reader(replay, match_on_payment_id=True)  # test payments don't always have an RRN
    s = Sources()
    snap = r.run(r.start(about["from"], about["to"]))
    assert s.load(snap.name, snap.data).quarantined == []
    assert len(s.records) >= len(replay.data["refunds"]) and replay.data["payments"]
    for p in replay.data["payments"]:
        for private in ("name", "last4", "token_iin"):
            assert not p.get("card") or f'"{private}"'.encode() not in snap.data
