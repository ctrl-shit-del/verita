# Verita

AI service assistant for regulated businesses. This repo is Phase 0: the governed-action
core that every channel and agent will sit on.

| Path | What |
| --- | --- |
| `packages/gateway` | `verita-gateway` (Apache-2.0): policy engine, tiers, tokens, execution, evidence, MCP proxy |
| `services/ledger` | Postgres stores: per-tenant evidence chain with head locking, requests, idempotency, nonces, row-level security |
| `services/api` | FastAPI decision API with scoped keys (agent, verifier, reviewer, admin) |
| `policies/` | Policy packs: `cards/` (ported from the hackathon), `fintech/` (flagship refund flow) |
| `examples/flagship_demo.py` | Governed refunds over a real MCP server, end to end |
| `legacy/` | Hackathon prototype, reference only |

## Run it

```bash
pip install -r requirements-dev.txt
make demo          # flagship walkthrough, no setup needed
make check         # ruff, mypy, business-word guard, tests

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

Done: T1 scaffold, T2 models, T3 policy engine, T4 tokens, T5 execution, T6 evidence +
Postgres ledger, T7 MCP proxy, T8 decision API.
Next: T9 agent runtime, T10 Freshdesk adapter, T11 eval and red-team suites in CI.
