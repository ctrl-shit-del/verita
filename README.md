# Verita

AI service assistant for regulated businesses. This repo is Phase 0: the governed-action
core that every channel and agent will sit on.

| Path | What |
| --- | --- |
| `packages/gateway` | `verita-gateway` (Apache-2.0): policy engine, tiers, tokens, execution, evidence, MCP proxy |
| `services/ledger` | Postgres stores: per-tenant evidence chain with head locking, requests, idempotency, nonces, row-level security |
| `services/api` | FastAPI decision API with scoped keys (agent, verifier, reviewer, admin) |
| `services/connectors` | Helpdesk layer: built-in ticket store, Freshdesk API v2 adapter, mock Freshdesk server, webhooks |
| `services/agent` | Agent runtime: bounded tool loop, scoped toolbox, priority engine, knowledge search, Anthropic provider |
| `services/channels` | WhatsApp Cloud API channel, website widget, SMS one-time codes, conversation service |
| `services/connectors/.../payments` | Razorpay refunds (idempotent), mock Razorpay, signed refund webhooks |
| `evals/` | Golden decision tables and the red-team suite (`make evals`) |
| `policies/` | Policy packs: `cards/` (ported from the hackathon), `fintech/` (flagship refund flow) |
| `examples/flagship_demo.py` | Governed refunds over a real MCP server, end to end |
| `examples/agent_demo.py` | A customer conversation: answer, refund, verification, ticket (`HELPDESK=freshdesk` for mock Freshdesk) |
| `examples/sandbox` | Synthetic fintech world used by tests, evals and demos |
| `legacy/` | Hackathon prototype, reference only |

## Run it

```bash
pip install -r requirements-dev.txt
make demo          # governed refunds over MCP, no setup needed
make agent-demo    # customer conversation end to end, no API keys
make channel-demo  # WhatsApp + SMS codes + Razorpay webhooks, all on local mocks
make serve-channels  # then open http://localhost:8080/demo for the widget
make check         # ruff, mypy, business-word guard, tests, evals

make up            # Postgres 16 + pgvector and Redis in Docker
VERITA_TEST_ADMIN_DSN=postgresql://verita:verita@localhost:5432/verita \
VERITA_TEST_APP_DSN=postgresql://verita_app:verita_app@localhost:5432/verita make test

VERITA_CONFIG=infra/dev-config.json make serve   # API on :8000, in-memory stores
```

## API

| Endpoint | Scope | Does |
| --- | --- | --- |
| `POST /v1/decisions` | agent | Decide an action; returns tier, clause, rationale, customer message, and a token at tier 0 |
| `POST /v1/requests/{id}/step-up` | verifier | Customer verified; returns a token |
| `POST /v1/requests/{id}/approve` / `reject` | reviewer | Named human decision with a reason; approve returns a token |
| `POST /v1/executions` + `Idempotency-Key` | agent | Managed mode: Verita calls the connector |
| `POST /v1/executions/{id}/result` + `Idempotency-Key` | agent | Advisory mode: caller executed and reports the outcome |
| `GET /v1/requests/{id}` | agent | Request state, decision, approver, result |
| `POST /v1/kill-switch` | admin | Stop an action (or all) for the tenant |
| `GET /v1/evidence/verify` | admin | Verify the tenant's evidence chain |

## Phase 0 status

Phase 1a done: WhatsApp channel, website widget, SMS step-up, Razorpay refunds with webhooks.
Phase 0 complete: gateway core, Postgres ledger, MCP proxy, decision API, agent runtime,
helpdesk layer (built-in + Freshdesk), golden tables and red-team suite in CI.
Next (Phase 1b): hybrid retrieval with claim check, workspace approvals inbox, Postgres-backed sessions.
See CLAUDE.md.
