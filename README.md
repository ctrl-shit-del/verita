# Verita

[![ci](https://github.com/ctrl-shit-del/verita/actions/workflows/ci.yml/badge.svg)](https://github.com/ctrl-shit-del/verita/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

**Dispute operations for failed digital payments.** When a customer is debited but the money never
arrives, Verita works out what really happened, starts the regulatory clock, recommends the action
with the rule that allows it, and moves money only through a policy gateway: a person confirms
every action until the data shows a kind of case can safely run on its own.

![Cases sorted by deadline](docs/workspace/15_cases.png)

## Why

India's RBI (Digital Payments – Customer Protection) Directions, 2026 (RBI/DPSS/2026-27/484) set
turnaround times for failed transactions, for example T+1 to reverse a UPI or IMPS transfer that
never reached the beneficiary and T+5 for a UPI merchant payment, with ₹100 per day of compensation
paid automatically after that. Most teams still resolve these cases across spreadsheets, partner
portals and several systems that disagree with each other.

The hard parts are not chat. They are **reconciliation** (four systems, four answers), **deadlines**,
**proof** (why was this action allowed?) and **trust** (when can software act without a person?).
Verita is built around those.

## Quickstart

```bash
git clone https://github.com/ctrl-shit-del/verita && cd verita
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements-dev.txt
make demo-disputes        # open http://localhost:8080/workspace
```

Sign in with `adm-ravi-dev` (admin), `adm-neha-dev` (a second admin) or `rev-maya-dev` (reviewer).
The demo seeds a dozen cases covering every outcome, a payment reported on three channels, and 90
earlier decisions, so the Autonomy page has one slice ready to promote and one blocked by an error.
No API keys, no database: everything runs on local mocks.

To try real services, copy the template, fill in only the keys you have, and run the live check:

```bash
cp .env.example .env      # gitignored; every variable is explained in the file
make live-check           # skips whatever has no key, and says so
```

It sends a test prompt to each model provider (Gemini, Groq, OpenRouter, Anthropic), runs 36 customer
messages through the real assistant, measures knowledge search, and sends one SMS if `LIVE_SMS_TO` is
set. It uses synthetic data and stays under each provider's free-tier request rate, so a full run takes
a while; if a daily quota runs out, run it again and it resumes. Reports go to `evals/reports/`.

## How it works

```
 complaints (app, WhatsApp, email, dispute portal)
        │  merged into one case per UTR / RRN
        ▼
 reconciliation ── ledger · gateway · switch · settlement files ──► outcome + rule RC-x + file:line
        ▼
 deadline ──────── regulation stored as data (policies/regulatory) ──► due date, compensation owed
        ▼
 recommendation ── deterministic rules RA-x (no model decides money) ──► reverse · reject · chase · escalate
        ▼
 policy gateway ── tiers: 0 auto · 1 verify · 2 person approves · 3 escalate
        │          single-use signed token · idempotent execution · re-reconcile right before money moves
        ▼
 evidence chain ── tamper-evident; per-case evidence pack (PDF + JSON)
```

**Shadow mode and earned autonomy.** Every decision a person makes is compared with the
recommendation, per slice (action, payment rail, failure type, amount band), and errors are split by
direction: *would have paid wrongly* versus *would have rejected wrongly*. A slice becomes eligible
only with enough decisions, at least 99% agreement, zero costly errors and two or more reviewers.
Promotion is a policy change that is replayed over past decisions and published by a second admin;
withdrawal works the same way, and a kill switch stops everything at once.

**After autonomy.** 5% of automatic decisions, and every one above ₹10,000, go to a review queue. One
costly error, or agreement below the threshold, opens a proposal to withdraw the autonomy, which a
second admin has to publish. Whoever promoted a slice can't review its cases.

**From chat.** A customer can report a failed payment to the assistant on WhatsApp, the widget or email.
It opens or joins a case for a payment in their own ledger and replies from a template; it never moves money.

| Case | Autonomy |
| --- | --- |
| ![Case](docs/workspace/16_case.png) | ![Autonomy](docs/workspace/17_autonomy.png) |

## Safety properties

- A policy clause that errors fails closed (escalates). Unknown governance state means stopped.
- A model never decides whether money moves; reconciliation and recommendation are rule-based.
- Money moves only with a single-use Ed25519 token bound to tenant, request, action and arguments.
- Policies are evaluated on facts Verita reads itself, not the caller's; a mismatch is flagged in evidence.
- Just before execution the case is reconciled again: a late settlement line showing the credit
  blocks a reversal that a person already approved.
- One open request per target: while a refund, reversal or compensation for the same payment or case is open or
  its outcome is unknown, asking again on any channel gets the first request's status, not a second payment.
- An unclear outcome (timeout, reset, 5xx) is never retried or called a failure. It waits for a person, whose
  answer is refused if the provider's own record contradicts it. "It didn't happen" above the approval limit
  takes two people, and nobody closes a request they made.
- Approval limits belong to the person and are checked in the gateway, so they hold in the workspace, the API and the
  MCP proxy alike. Refusals are in evidence. An amount that can't be read needs an approver without a limit, and a
  policy that handles money won't load unless it says which argument is the amount.
- The person who requests an action can never approve it; policy changes need two people.
- Compensation is computed from the regulation table; any other amount escalates.
- Tenants are isolated with Postgres row-level security.

These are tested in `make check`, including red-team suites that try forged facts, inflated
amounts, double payment across channels, self-approval and promoting autonomy on one reviewer's word.

## What is real and what is mocked

| Real | Mocked (for now) |
| --- | --- |
| Policy engine, tokens, execution, evidence chain, Postgres stores | Settlement / switch / gateway file formats (realistic, not official layouts) |
| Reconciliation, deadline and recommendation logic | NPCI UDIR and bank dispute portals |
| Workspace, shadow metrics, earned autonomy, evidence packs | Back-office posting of reversals and compensation |
| RBI turnaround table (check the published Directions before relying on it) | WhatsApp, email providers, Razorpay, Freshdesk, identity provider |
| Model providers, local embeddings (fastembed) and SMS through Twilio, when you add keys | The same three, by default and in every test |

If you work in payments operations and can share what your settlement or MIS files look like
(anonymised), please open an issue: real formats are the most useful contribution right now.

## Repository

| Path | What |
| --- | --- |
| `services/disputes` | Cases, reconciliation engine, regulation-as-data clocks, governed dispute actions, evidence packs, earned autonomy |
| `packages/gateway` | [`verita-gateway`](packages/gateway): policy engine, tiers, tokens, execution, evidence, MCP proxy; usable on its own |
| `services/workspace` | Server-rendered team workspace: cases, autonomy, approvals queue, policy sandbox with replay, two-person publish, kill switch, copilot, SSO |
| `services/ledger` | Postgres stores with row-level security: evidence chain, requests, governance state |
| `services/api` | FastAPI decision API with scoped keys (agent, verifier, reviewer, admin) |
| `services/channels` | Intake: WhatsApp, website widget, email, SMS one-time codes, conversation service |
| `services/agent` | Customer-facing assistant: bounded tool loop, retrieval with a sentence-level claim check |
| `services/connectors` | Helpdesk (built-in, Freshdesk) and payment (Razorpay) adapters with local mocks |
| `policies/` | `disputes/`, `regulatory/` (RBI table), `fintech/`, `core/`, `cards/` |
| `evals/` | Golden decision tables and four red-team suites |
| `examples/` | Demos and the synthetic sandbox used by tests |
| `legacy/` | The original hackathon prototype, kept for reference |

## Other demos and commands

```bash
make check            # ruff, mypy, tests, evals (what CI runs)
make demo             # governed refunds over a real MCP server
make agent-demo       # a customer conversation end to end
make live-check       # real providers, only those with keys in .env (never part of make check)
make retrieval-eval   # knowledge search quality, offline
make serve-channels   # widget at /demo, workspace at /workspace (port 8080)

make up               # Postgres 16 + pgvector and Redis in Docker, for the Postgres tests
export VERITA_TEST_ADMIN_DSN=postgresql://verita:verita@localhost:5432/verita
export VERITA_TEST_APP_DSN=postgresql://verita_app:verita_app@localhost:5432/verita
make test
```

Production entry points: `uvicorn verita_api.main:app` (decision API) and
`uvicorn verita_workspace.main:app` (API plus workspace; set `VERITA_WORKSPACE_SECRET`, optional
`VERITA_DSN` and `VERITA_OIDC_*` for SSO).

## Decision API

| Endpoint | Scope | Does |
| --- | --- | --- |
| `POST /v1/decisions` | agent | Decide an action; returns tier, clause, rationale and, at tier 0, a token |
| `POST /v1/requests/{id}/step-up` | verifier | Customer verified; returns a token |
| `POST /v1/requests/{id}/approve` / `reject` | reviewer | Named human decision with a reason |
| `POST /v1/executions` + `Idempotency-Key` | agent | Managed mode: Verita calls the connector |
| `POST /v1/executions/{id}/result` + `Idempotency-Key` | agent | Advisory mode: the caller executed and reports back |
| `GET /v1/requests/{id}` | agent | State, decision, approver, result |
| `POST /v1/kill-switch` | admin | Stop an action, or all actions, for the tenant |
| `GET /v1/evidence/verify` | admin | Verify the tenant's evidence chain |

## Roadmap

- Real file formats from payments-ops partners; a UDIR adapter written to the published spec
- Tell customers in their own channel when their dispute is resolved
- Deployable images and a hosted demo

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Security issues: see [SECURITY.md](SECURITY.md).

## License

[Apache-2.0](LICENSE).
