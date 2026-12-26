"""Run the channel stack locally and try the widget in a browser.

    make serve-channels        # then open http://localhost:8080/demo

Development-only helpers (never in production):
    GET  /dev/sms                         SMS messages "sent" (to read one-time codes)
    GET  /dev/whatsapp                    WhatsApp messages "sent"
    POST /dev/refunds/{id}/{outcome}      fire a signed Razorpay webhook (processed|failed|speed_changed)
    GET  /dev/refunds                     refunds in the mock Razorpay

VERITA_MODEL_PROVIDER picks a real model (see .env.example); unset, a simulated one runs offline.
The workspace is mounted at /workspace (dev keys in sandbox.stack.WORKSPACE_KEYS).
"""

from __future__ import annotations

from typing import Any

from sandbox import demo_config
from sandbox.simulated_model import SimulatedModel
from sandbox.stack import build_stack
from verita_agent import FunctionProvider, embedder_from_env, provider_from_env
from verita_gateway import Sweeper

stack = build_stack(provider_from_env(simulated=FunctionProvider(SimulatedModel())),
                    embedder=embedder_from_env(), **demo_config("serve-channels"))
app = stack.app
Sweeper(stack.world.gateway).start()
stack.world.disputes.notices.start(5)


@app.get("/dev/sms")
def dev_sms() -> list[dict[str, str]]:
    return [{"to": p, "text": t} for p, t in stack.sms.sent]


@app.get("/dev/whatsapp")
def dev_whatsapp() -> list[dict[str, Any]]:
    return stack.whatsapp.sent


@app.get("/dev/refunds")
def dev_refunds() -> list[dict[str, Any]]:
    return list(stack.world.razorpay.refunds.values())


@app.post("/dev/refunds/{refund_id}/{outcome}")
def dev_settle(refund_id: str, outcome: str) -> dict[str, Any]:
    body, sig = stack.world.razorpay.settle(refund_id, outcome)
    r = stack.client.post("/v1/webhooks/razorpay", content=body, headers={"X-Razorpay-Signature": sig})
    return {"webhook_status": r.status_code}
