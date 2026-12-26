"""The scenes that `make demo-disputes` prints."""

from __future__ import annotations

from fastapi.testclient import TestClient

from sandbox import demo_config
from sandbox.dispute_scenes import Scenes
from sandbox.stack import build_stack
from verita_disputes import UdirPortal
from verita_disputes.udir_mock import MockUdir, build_app


def test_the_demo_shows_every_outcome() -> None:
    udir = MockUdir()
    portal = UdirPortal("http://testserver", udir.org_id, client=TestClient(build_app(udir)))  # type: ignore[arg-type]
    said = dict(Scenes(build_stack(portal=portal, **demo_config("disputes-demo")), udir).play())
    bank, razorpay, rejected, late, complaint, refund = ("\n".join(x) for x in said.values())
    assert "example-bank-settlement/1" in bank and "unknown settlement status 'HOLD'" in bank and "RC-10" in bank
    assert "by whatsapp (sent)" in bank and "by email (sent)" in bank and "Rs 250.50" in bank
    assert "razorpay" in razorpay and "not credited" in razorpay and "by sms (sent)" in razorpay
    assert "raise partner dispute with the acquirer" in razorpay and "came back on" in razorpay
    assert "closed your report" in rejected and "cms.rbi.org.in" in rejected
    assert "returned Rs 650" in late and "we've paid you Rs" in late
    assert "joined DSP-" in complaint and "the portal wants an answer by" in complaint
    assert "reversed_by_provider" in refund and "opened your report again" in refund
