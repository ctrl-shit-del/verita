"""Conversations, codes, watch-list and outbox survive a restart (Postgres)."""

from __future__ import annotations

import json
import os
import uuid

import psycopg
import pytest

from sandbox.stack import WIDGET_SECRET, Stack, build_stack
from verita_channels import issue_widget_token
from verita_channels.stores import migrate as migrate_channels
from verita_gateway import verify_chain
from verita_ledger import migrate as migrate_ledger

ADMIN = os.environ.get("VERITA_TEST_ADMIN_DSN", "postgresql://verita@/verita?host=/tmp&port=5433")
APP = os.environ.get("VERITA_TEST_APP_DSN", "postgresql://verita_app:verita_app@/verita?host=/tmp&port=5433")
ASHA = "919876500001"


def _reachable() -> bool:
    try:
        with psycopg.connect(ADMIN, connect_timeout=2):
            return True
    except psycopg.OperationalError:
        return False


pytestmark = pytest.mark.skipif(not _reachable(), reason="no Postgres available")


@pytest.fixture(scope="module", autouse=True)
def schema() -> None:
    migrate_ledger(ADMIN)
    migrate_channels(ADMIN)


def fresh() -> tuple[Stack, str]:
    tenant = f"t_{uuid.uuid4().hex[:8]}"
    return build_stack(tenant=tenant, pg_dsn=APP, assistant_money=True), tenant


def wa(st: Stack, text: str) -> None:
    body, sig = st.whatsapp.inbound(ASHA, text=text)
    assert st.client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sig}).status_code == 200


def test_step_up_survives_a_restart_between_request_and_code() -> None:
    st, tenant = fresh()
    wa(st, "I was charged twice for my EMI, refund the duplicate 1500")
    code = st.sms.last_code(ASHA)
    restarted = build_stack(tenant=tenant, pg_dsn=APP, reuse=st, assistant_money=True)  # new processes, same database and providers
    wa(restarted, code)
    assert "Thanks for verifying" in restarted.whatsapp.texts_to(ASHA)[-1]
    assert len(restarted.world.razorpay.refunds) == 1
    assert code not in json.dumps(restarted.service.transcript("whatsapp", ASHA))
    ev = restarted.world.evidence
    assert verify_chain(ev.records(tenant), ev.payloads(tenant)).ok


def test_wrong_code_attempts_persist_across_restarts() -> None:
    st, tenant = fresh()
    wa(st, "I was charged twice for my EMI, refund the duplicate 1500")
    code = st.sms.last_code(ASHA)
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    wa(st, wrong)
    wa(st, wrong)
    restarted = build_stack(tenant=tenant, pg_dsn=APP, reuse=st, assistant_money=True)
    wa(restarted, wrong)  # third wrong attempt, on a different process: still locks
    assert "stopped this request" in restarted.whatsapp.texts_to(ASHA)[-1]
    assert restarted.world.razorpay.refunds == {}


def test_webhook_after_restart_still_reaches_the_customer() -> None:
    st, tenant = fresh()
    wa(st, "please refund the late fee")
    rid = next(iter(st.world.razorpay.refunds))
    restarted = build_stack(tenant=tenant, pg_dsn=APP, reuse=st, assistant_money=True)
    body, sig = restarted.world.razorpay.settle(rid, "processed")
    assert restarted.client.post("/v1/webhooks/razorpay", content=body,
                                 headers={"X-Razorpay-Signature": sig}).status_code == 200
    assert "has been processed" in restarted.whatsapp.texts_to(ASHA)[-1]


def test_widget_outbox_survives_a_restart() -> None:
    st, tenant = fresh()
    tok = issue_widget_token(tenant, "cust_asha", WIDGET_SECRET)
    h = {"Authorization": f"Bearer {tok}"}
    st.client.post("/v1/widget/messages", json={"text": "please refund the late fee"}, headers=h)
    rid = next(iter(st.world.razorpay.refunds))
    body, sig = st.world.razorpay.settle(rid, "processed")
    st.client.post("/v1/webhooks/razorpay", content=body, headers={"X-Razorpay-Signature": sig})
    restarted = build_stack(tenant=tenant, pg_dsn=APP, reuse=st, assistant_money=True)  # widget polls after the restart
    events = restarted.client.get("/v1/widget/events", headers=h).json()["messages"]
    assert events and "has been processed" in events[0]["text"]


def test_conversation_rows_are_isolated_per_tenant() -> None:
    st, tenant = fresh()
    wa(st, "hi")
    with psycopg.connect(APP) as conn, conn.transaction():
        conn.execute("SELECT set_config('verita.tenant_id', %s, true)", ("someone-else",))
        assert conn.execute("SELECT count(*) FROM conversations WHERE tenant_id = %s", (tenant,)).fetchone() == (0,)
