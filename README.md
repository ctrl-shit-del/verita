# Verita

AI service assistant for regulated businesses: it answers from your help content, takes governed
actions (refunds, tickets) through a policy gateway, and hands humans a workspace to approve,
audit and change policy safely.

| Path | What |
| --- | --- |
| `packages/gateway` | `verita-gateway` (Apache-2.0): policy engine, tiers, tokens, execution, evidence, MCP proxy |
| `services/ledger` | Postgres stores: per-tenant evidence chain with head locking, requests, idempotency, nonces, row-level security |
| `services/api` | FastAPI decision API with scoped keys (agent, verifier, reviewer, admin) |
| `services/connectors` | Helpdesk layer: built-in ticket store, Freshdesk API v2 adapter, mock Freshdesk server, webhooks |
| `services/agent` | Agent runtime: bounded tool loop, scoped toolbox, priority engine, hybrid retrieval with claim check, Anthropic provider |
| `services/channels` | WhatsApp, website widget, email (signed inbound, sender auth, threading), SMS one-time codes, conversation service, Postgres-backed sessions |
| `services/workspace` | Team workspace: copilot (record search, grounded replies), queue, case briefs, approvals, policy sandbox with replay, two-person publish, kill switch, SSO |
| `services/connectors/.../payments` | Razorpay refunds (idempotent), mock Razorpay, signed refund webhooks |
| `evals/` | Golden decision tables and three red-team suites: agent, channels, workspace/grounding/copilot/email/SSO (`make evals`) |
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
make serve-channels  # widget at /demo, workspace at /workspace, email webhook at /webhooks/email (port 8080)
                     # dev keys: rev-maya-dev (reviewer, limit 15,000), adm-ravi-dev / adm-neha-dev (admins)
make check         # ruff, mypy, business-word guard, tests, evals

make up            # Postgres 16 + pgvector and Redis in Docker
VERITA_TEST_ADMIN_DSN=postgresql://verita:verita@localhost:5432/verita \
VERITA_TEST_APP_DSN=postgresql://verita_app:verita_app@localhost:5432/verita make test

VERITA_CONFIG=infra/dev-config.json make serve   # API on :8000, in-memory stores
VERITA_WORKSPACE_SECRET=... uvicorn verita_workspace.main:app   # API + workspace at /workspace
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

## Workspace

| Page | Who | Does |
| --- | --- | --- |
| Copilot | reviewer | Search customers, payments, tickets, requests and articles; customer view; draft a grounded reply and send it through the gateway (unsupported claims or internal guidance need a second person) |
| Queue | reviewer | Requests waiting for approval (oldest first), escalations, recent activity |
| Request | reviewer | Case brief: matched clause, facts the decision used, the customer's other requests, evidence trail; approve or reject with a reason code |
| Policies | reviewer | Active clause tables and proposed changes |
| Sandbox | admin | Edit a candidate policy, replay it over past decisions (flips, newly automatic money, segments), propose |
| Proposal | admin | A second admin publishes; the proposer cannot |
| Controls | admin | Kill switch per action or for everything |
| Evidence | reviewer | Chain verification and the latest records |

Screens: `docs/workspace/` (queue, case brief, sandbox replay, two-person publish, approval result, copilot search, draft, held reply).

Sign-in: workspace keys, or OIDC SSO (`VERITA_OIDC_*`, see `verita_workspace/main.py`); `VERITA_KEY_LOGIN=0` makes it SSO-only.

## Status

- Phase 0: gateway core, Postgres ledger, MCP proxy, decision API, agent runtime, helpdesk layer, evals in CI.
- Phase 1a: WhatsApp channel, website widget, SMS step-up, Razorpay refunds with webhooks.
- Phase 1b: Postgres-backed conversations, hybrid retrieval with sentence-level claim check, policy replay,
  workspace (approvals that reach the customer, sandbox, two-person publish, kill switch).
- Phase 1c: governance state in Postgres (shared across nodes), copilot with grounded replies through the gateway,
  email channel, OIDC SSO, requester-can't-approve rule.
- Next: mail-provider adapters, real embedding/SMS providers, live LLM eval, deployment (Terraform, AWS). See CLAUDE.md.
