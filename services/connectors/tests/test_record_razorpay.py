"""evals/record_razorpay.py, offline: when it may replace the fixtures, and when it must leave them alone."""

from __future__ import annotations

import json
import shutil
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from razorpay_replay import FOLDER, Replay

from sandbox import ROOT
from verita_connectors.payments import RazorpayReader

sys.path.insert(0, str(Path(ROOT) / "evals"))

import record_razorpay as rec

DAY = date(2026, 12, 24)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return Path(shutil.copytree(FOLDER, tmp_path / "razorpay"))


def reader(replay: Replay) -> RazorpayReader:
    return RazorpayReader("rzp_test_x", "s", client=httpx.Client(transport=replay), sleep=lambda _: None)


def contents(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.parent.rglob("*") if p.is_file()}


def run(folder: Path, replay: Replay, first: date = DAY, last: date = DAY) -> int:
    return rec.save(folder, rec.record(reader(replay), first, last), first, last)


def test_a_recording_replaces_the_fixtures_and_says_what_changed(folder: Path, capsys: Any) -> None:
    replay = Replay()
    replay.data["refunds"][0]["status"] = "processed"
    replay.data["payments"][0].update(email="real.person@example.org", new_field=1, card={
        "name": "Real Person", "last4": "9876", "network": "Visa", "token_iin": None})
    replay.data["refunds"] = [r for r in replay.data["refunds"] if r["id"] != "rfnd_Test000000003"]
    assert run(folder, replay, DAY, DAY + timedelta(days=2)) == 0
    out = capsys.readouterr().out
    assert "refunds: 5 -> 4 (removed rfnd_Test000000003; changed rfnd_Test000000005" in out
    assert "new fields new_field" in out and "recon: 5 -> 5" in out
    assert json.loads((folder / "manifest.json").read_text())["origin"] == "recorded"
    written = (folder / "payments.json").read_text()
    assert not any(x in written for x in ("real.person", "Real Person", "9876"))
    assert json.loads(written)["items"][0]["card"] == {
        "name": "Test Customer", "last4": "1111", "network": "Visa", "token_iin": None}  # the shape stays
    assert [p.name for p in folder.parent.iterdir()] == ["razorpay"]  # the temporary folder is gone


def test_nothing_found_writes_nothing(folder: Path, capsys: Any) -> None:
    replay, before = Replay(), contents(folder)
    replay.data = {n: [] for n in replay.data}
    assert run(folder, replay) == 1 and contents(folder) == before
    assert "Nothing was written" in capsys.readouterr().out


def _set(name: str, **changes: Any) -> Any:
    return lambda d: d[name][0].update(changes)


@pytest.mark.parametrize(("spoil", "why"), [
    (_set("payments", amount="99900"), "bad amount"),
    (lambda d: d["refunds"][0].pop("status"), "missing status"),
    (_set("payments", error_description="call +919812345678"), "looks like"),
    (_set("payments", bank_account="asha@okbank"), "looks like"),
    (_set("recon", settled="yes"), "bad settled"),
    (_set("settlements", created_at=None), "bad created_at"),
])
def test_a_recording_that_fails_the_check_writes_nothing(folder: Path, capsys: Any, spoil: Any, why: str) -> None:
    replay, before = Replay(), contents(folder)
    spoil(replay.data)
    assert run(folder, replay) == 1 and contents(folder) == before
    out = capsys.readouterr().out
    assert why in out and "+9198" not in out and "okbank" not in out


def test_the_first_recording_needs_no_folder(tmp_path: Path) -> None:
    assert run(tmp_path / "razorpay" / "recorded", Replay()) == 0
    assert rec.FOLDER == FOLDER / "recorded"  # never the hand-written ones


def test_an_emptied_file_is_pointed_out(folder: Path, capsys: Any) -> None:
    replay = Replay()
    replay.data["recon"] = []
    assert run(folder, replay) == 0
    assert "recon: 5 -> 0" in (out := capsys.readouterr().out) and "WARNING: now empty" in out


def test_a_file_that_cannot_be_replaced_puts_the_others_back(folder: Path, monkeypatch: Any) -> None:
    before, real = contents(folder), rec.os.replace

    def full_disk(a: Path, b: Path) -> None:
        if b.name == "recon.json":
            raise OSError("no space")
        real(a, b)

    monkeypatch.setattr(rec.os, "replace", full_disk)
    replay = Replay()
    replay.data["payments"][0]["fee"] = 1
    with pytest.raises(OSError, match="no space"):
        run(folder, replay)
    assert contents(folder) == before


def test_a_refund_brings_its_older_payment_along(folder: Path) -> None:
    found = rec.record(reader(Replay()), DAY + timedelta(days=30), DAY + timedelta(days=30))
    named = {x["payment_id"] for x in found["refunds"]} | {x["entity_id"] for x in found["recon"]
                                                           if x["type"] == "payment"}
    assert named <= {p["id"] for p in found["payments"]}


def test_a_settlement_report_cut_short_is_not_recorded_as_none() -> None:
    replay = Replay()
    real = replay.handler

    def flaky(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503) if "recon" in request.url.path else real(request)

    client = RazorpayReader("rzp_test_x", "s", client=httpx.Client(transport=httpx.MockTransport(flaky)),
                            sleep=lambda _: None)
    with pytest.raises(rec.Interrupted):
        rec.record(client, DAY, DAY)


def test_which_days(capsys: Any) -> None:
    today = date(2026, 12, 26)
    assert rec.days([], today) == (today, today)
    assert rec.days(["--date", "2026-12-24"], today) == (DAY, DAY)
    assert rec.days(["--since", "2026-12-24"], today) == (DAY, today)
    for bad in (["--date", "2026-12-27"], ["--since", "2026-01-01"], ["--date", "x"],
                ["--date", "2026-12-24", "--since", "2026-12-24"]):
        with pytest.raises(SystemExit):
            rec.days(bad, today)
