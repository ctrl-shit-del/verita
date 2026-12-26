# verita-gateway

Governed actions for AI agents. The model proposes; policy decides; every write is
authorised by a single-use signed token, executed once, and recorded in a tamper-evident
evidence chain.

```bash
pip install verita-gateway            # core
pip install "verita-gateway[mcp]"     # with the MCP proxy
```

Part of [Verita](https://github.com/ctrl-shit-del/verita); usable on its own in any agent stack.

- **Policies as data.** Ordered clause tables in YAML with CEL conditions. Static checks
  reject duplicate, unreachable or invalid clauses. A clause that cannot be evaluated
  fails closed (escalates), never open.
- **Tiers that only tighten.** `final = max(risk-class floor, policy tier, trust floor)`.
  0 execute, 1 verify first, 2 human approval, 3 escalate.
- **Single-use Ed25519 tokens** bound to tenant, request, action and argument hash.
- **Exactly-once execution.** Compare-and-set state transitions, mandatory idempotency
  keys, a fresh-state re-check before every write, and a kill switch.
- **Approval limits.** `Gateway(approval_limits={"maya@acme": 15000})` caps what a person can approve on any route.
  Those are the first limits; after that two people change them with `gateway.approvers`, without a restart.
  Policies that handle money declare `amount_arg` (and `amount_unit: paise` if needed), or they don't load.
- **Verified facts.** `context_provider.fresh_context(request)` reads the facts from your system, when a request is
  decided and again right before it runs. Without them an action with money at stake escalates; the caller's `context`
  is not enough unless two people turn on `trust_caller_facts`.
- **An assistant that can't move money.** `gw.decide(request, by_assistant=True)` raises `AssistantRefused` for any action
  that handles money, until two people turn on `assistant_money`. Set `by_assistant` from who is calling, never from what
  they sent. Being allowed to ask never changes the tier.
- **Cumulative amounts.** `cumulative` in a policy's action adds up what already went back on one target.
- **Evidence.** Per-tenant hash chain; payloads stored beside it so personal data can be
  erased without breaking verification; signed checkpoints catch a rewritten history.
- **MCP proxy.** Put any MCP server's tools behind the gateway. Tools without a policy are
  denied by default.

```python
from verita_gateway import *

registry = PolicyRegistry.from_directory("policies/fintech")
signer = TokenSigner()
gw = Gateway(registries={"acme": registry}, store=InMemoryRequestStore(), evidence=InMemoryEvidenceStore(),
             signer=signer, verifier=TokenVerifier(signer.public_key, InMemoryNonceStore()),
             connectors={"refund_payment": my_connector}, context_provider=my_system)

out = gw.decide(DecisionRequest(tenant_id="acme", action="refund_payment",
                                subject="cust_1", args={"payment_id": "pay_1", "amount": 300}))
if out.token:
    gw.execute("acme", out.decision.request_id, token=out.token, idempotency_key=out.decision.request_id)
```

CLI: `verita check-policy policies/*.yaml` and `verita verify evidence.jsonl`.

Licensed under Apache-2.0.
