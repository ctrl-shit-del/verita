"""Channel demo: a WhatsApp conversation with real webhook plumbing, all on local mocks.

    make channel-demo

Shows: signed WhatsApp webhooks in, Razorpay refunds with idempotency, SMS one-time codes
caught before the model, Razorpay webhooks driving follow-up messages, the 24-hour window
switching to an approved template, and a failed refund alerting the team.
"""

from __future__ import annotations

import sys
import time

from sandbox import TENANT, demo_config
from sandbox.stack import build_stack

ASHA = "919876500001"


def main() -> int:
    st = build_stack(**demo_config("channel-demo"))
    shown = 0

    def say(text: str | None = None, button: str | None = None, label: str | None = None) -> None:
        nonlocal shown
        body, sig = st.whatsapp.inbound(ASHA, text=text, button_id=button)
        st.client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sig})
        print(f"Asha (WhatsApp): {label or text or '[taps ' + str(button) + ']'}")
        flush()

    def flush() -> None:
        nonlocal shown
        for m in st.whatsapp.sent[shown:]:
            kind = m["type"]
            if kind == "text":
                print(f"Verita:          {m['text']['body']}")
            elif kind == "interactive":
                buttons = ", ".join(b["reply"]["title"] for b in m["interactive"]["action"]["buttons"])
                print(f"Verita:          {m['interactive']['body']['text']}  [buttons: {buttons}]")
            else:
                params = " ".join(p["text"] for p in m["template"]["components"][0]["parameters"])
                print(f"Verita:          (template {m['template']['name']}) {params}")
        shown = len(st.whatsapp.sent)
        print()

    def webhook(refund_id: str, outcome: str) -> None:
        body, sig = st.world.razorpay.settle(refund_id, outcome)
        st.client.post("/v1/webhooks/razorpay", content=body, headers={"X-Razorpay-Signature": sig})
        print(f"(Razorpay webhook: refund.{outcome} for {refund_id})")
        flush()

    say("how long does a refund take?")
    say("please refund the late fee")
    first = next(iter(st.world.razorpay.refunds))
    webhook(first, "processed")

    say("I was charged twice for my EMI, refund the duplicate 1500")
    code = st.sms.last_code(ASHA)
    print(f"(SMS to +{ASHA}: {st.sms.sent[-1][1]})\n")
    say("000000" if code != "000000" else "111111", label="[types a wrong code]")
    say(code, label="[types the code from the SMS]")
    second = list(st.world.razorpay.refunds)[1]

    print("(...25 hours pass; the 24-hour WhatsApp service window closes...)\n")
    later = time.time() + 25 * 3600
    st.window._clock = lambda: later
    st.whatsapp.now = lambda: later
    webhook(second, "speed_changed")
    webhook(second, "failed")

    print("Razorpay refunds:")
    for r in st.world.razorpay.refunds.values():
        print(f"  {r['id']}  Rs {r['amount'] / 100:,.0f} on {r['payment_id']}  status={r['status']}  "
              f"idempotency={r['notes']['verita_request']}")
    for t in st.world.helpdesk.open_tickets_for("asha@example.com"):
        print(f"\nTicket {t.id} (P{int(t.priority)}): {t.subject}")
    kinds = [r.kind for r in st.world.evidence.records(TENANT)]
    print(f"\nEvidence chain: {len(kinds)} records ({', '.join(sorted(set(kinds)))})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
