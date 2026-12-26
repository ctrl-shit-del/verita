# Verita

[![ci](https://github.com/ctrl-shit-del/verita/actions/workflows/ci.yml/badge.svg)](https://github.com/ctrl-shit-del/verita/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

**Dispute operations for failed digital payments.** When a customer is debited but the money never
arrives, Verita works out what really happened, starts the regulatory clock, recommends the action
with the rule that allows it, and moves money only through a policy gateway: a person confirms
every action until the data shows a kind of case can safely run on its own.

![Cases sorted by deadline](docs/workspace/15_cases.png)

## The problem

India's RBI (Digital Payments – Customer Protection) Directions, 2026 (RBI/DPSS/2026-27/484) set
turnaround times for failed transactions, for example T+1 to reverse a UPI or IMPS transfer that
never reached the beneficiary and T+5 for a UPI merchant payment, with ₹100 per day of compensation
paid automatically after that. They also decide **which** bank has to act and who is paid, so the right
action depends on which side of the payment you are on. Most teams still resolve these cases across spreadsheets, partner
portals and several systems that disagree with each other.

The hard parts are not chat. They are **reconciliation** (four systems, four answers), **deadlines**,
**proof** (why was this action allowed?) and **trust** (when can software act without a person?).
Verita is built around those.

## Try it

```bash
git clone https://github.com/ctrl-shit-del/verita && cd verita
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements-dev.txt
make demo-disputes        # open http://localhost:8080/workspace
```

Sign in with `adm-ravi-dev` (admin), `adm-neha-dev` (a second admin) or `rev-maya-dev` (reviewer
with an approval limit).
The demo seeds a dozen cases covering every outcome, a payment reported on three channels, and 90
earlier decisions, so the Autonomy page has one slice ready to promote and one blocked by an error.
It then prints six scenes in the terminal, with what the customer is told in each: a bank's own file
layout with a row nobody could read, payments pulled from Razorpay (test fixtures), a rejection, a failed ATM
withdrawal reversed late with compensation, a complaint from the UDIR mock, and a refund that fails days later.
No API keys, no database: everything runs on local mocks.

## How it works

```
 complaints (app, chat, WhatsApp, email, dispute portal)
        │  merged into one case per UTR / RRN
        ▼
 reconciliation ── ledger · gateway · switch · settlement files ──► outcome + rule RC-x + file:line
        ▼
 deadline ──────── regulation stored as data (policies/regulatory) ──► due date, who must act, who is paid
        ▼
 recommendation ── deterministic rules RA-x (no model decides money) ──► reverse · reject · dispute · escalate
        ▼
 policy gateway ── tiers: 0 auto · 1 verify · 2 person approves · 3 escalate
        │          one open request per target · approval limits per person
        │          single-use signed token · idempotent execution · re-reconcile right before money moves
        ▼
 execution ─────── executed · failed (never sent) · needs reconciliation (outcome unknown)
        │          · reversed by provider (it ran, and the provider later said it failed)
        ▼
 customer ──────── one message per outcome on each channel they complained on, from a template
        ▼
 evidence chain ── tamper-evident; per-case evidence pack (PDF + JSON)
```

**Your role decides who pays.** `DisputeService(role=...)` says which part you have in the payments: `originator_bank`,
`beneficiary_bank`, `acquirer`, `psp` or `tpap`. Take a UPI transfer that was debited and never credited:

| Role | What Verita recommends |
| --- | --- |
| `beneficiary_bank` | Return the money, and pay the beneficiary ₹100 for each day after T+1 |
| `originator_bank` | Dispute the beneficiary bank and follow its deadline. When the money is back, credit the customer the same day (para 4.6); missing that day is flagged as a breach. Never pay the beneficiary bank's compensation |
| `acquirer`, `psp`, `tpap` | Dispute the beneficiary bank |

When both accounts are with you (**on-us**), you hold both banks' duties for that case: Verita returns the money and pays the
row's payee, whatever `role` says. For this, set `DisputeService(institution=...)` to your own code. The codes come from
`originator_bank` and `beneficiary_bank`, as columns in a source file or fields of the complaint. If one end is unknown or
two sources disagree, the case isn't on-us.

The policies check the role again, so a person can't approve a payment that another bank owes. International payments get
no deadline and go to a person, because the Directions cover only payments inside India (para 4.3).

**Shadow mode and earned autonomy.** Every decision a person makes is compared with the
recommendation, per slice (action, payment rail, failure type, amount band), and errors are split by
direction: *would have paid wrongly* versus *would have rejected wrongly*. A slice becomes eligible
only with enough decisions, at least 99% agreement, zero costly errors and two or more reviewers.
Promotion is a policy change that is replayed over past decisions and published by a second admin;
withdrawal works the same way, and a kill switch stops everything at once.

**After autonomy.** 5% of automatic decisions, and every one above ₹10,000, go to a review queue. One
costly error, or agreement below the threshold, opens a proposal to withdraw the autonomy, which a
second admin has to publish. Whoever promoted a slice can't review its cases.

**Unknown outcomes.** A timeout after the connector call isn't counted as a failure, because the money
may have moved. The request goes to *needs reconciliation* at the top of the queue, and a reviewer
records what really happened, with the provider's status check where one exists. Nothing stays in
*executing*: interrupted requests are settled by a sweeper or on the next retry.

**Files.** Every layout has a parser. A file nobody recognises, or that two parsers could read, is rejected; a row that
can't be read is quarantined, shown on its case, and makes that case one for a person. [docs/parsers.md](docs/parsers.md)
shows how to add your bank's layout.

**Refunds that fail later.** When Razorpay reports, in a signed webhook or when asked, that a refund failed after all, the
request becomes *reversed by provider*: it no longer counts towards what was paid back, and a dispute that it had closed
opens again. If the amount doesn't match, a person looks first. No caller can report this.

**Dispute portals.** Complaints that other banks raise join the case for the same payment. The case shows the portal's
status and deadline, and the earlier deadline counts. The UDIR adapter is built from public documents only;
[docs/udir.md](docs/udir.md) lists what is verified and what isn't.

**From chat.** A customer can report a failed payment to the assistant on WhatsApp, the widget or email.
It opens or joins a case for a payment in their own ledger and replies from a template; it never moves money. An assistant
of your own can do the same over HTTP with its own `intake` key: `POST /v1/cases`
(`verita_disputes.intake_api.build_cases_router`).

| Case | Autonomy |
| --- | --- |
| ![Case](docs/workspace/16_case.png) | ![Autonomy](docs/workspace/17_autonomy.png) |

## Safety properties

- A policy clause that errors fails closed (escalates). Unknown governance state means stopped.
- The chat assistant can't ask for anything that moves money. The gateway refuses, whatever the request says about itself,
  records it, and the assistant opens a ticket instead. Two admins can allow it to ask, on the Controls page: the usual
  tiers, codes and approvals still decide, and evidence flags every such decision.
- A model never decides whether money moves; reconciliation and recommendation are rule-based.
- Money moves only with a single-use Ed25519 token bound to tenant, request, action and arguments.
- Policies are evaluated on facts Verita reads itself, not the caller's; a mismatch is flagged in evidence.
- A money action with no verifiable facts escalates. If the facts provider has no answer or fails, the request escalates,
  or is blocked if it was about to run; what the caller says never fills the gap. A tenant can choose to trust its
  callers (`trust_caller_facts`) when it has no provider, or for sections its provider leaves out: off by default,
  switched by two admins on the Controls page, and evidence flags every decision made that way and names the sections.
- Just before execution the case is reconciled again: a late settlement line showing the credit
  blocks a reversal that a person already approved.
- One open request per target: while a refund, reversal or compensation for the same payment or case is open or
  its outcome is unknown, asking again on any channel gets the first request's status, not a second payment.
  Refunds are tested for every pair of WhatsApp, widget and email, and through the API.
- Refunds on a payment, and reversals of a fee, are added up, from Verita's executed requests or the provider's record, whichever is higher. A
  refund with an unknown outcome counts until it is closed. A second one on the same payment or fee needs a person whatever its
  size, and more than what is left escalates. Both are checked again right before the money moves. The policy asks for
  this (`cumulative`) and the gateway does it for any facts provider, so there is nothing to remember to wrap.
- An unclear outcome (timeout, reset, 5xx) is never retried or called a failure. It waits for a person, whose
  answer is refused if the provider's own record contradicts it. "It didn't happen" above the approval limit
  takes two people, and nobody closes a request they made. If the provider still has no record of it after its
  settlement window (48 hours unless the connector says otherwise), the queue suggests "it didn't happen"; people
  still confirm it.
- Approval limits belong to the person and are checked in the gateway, so they hold in the workspace, the API and the
  MCP proxy alike. Refusals are in evidence. An amount that can't be read needs an approver without a limit, and a
  policy that handles money won't load unless it says which argument is the amount.
- Changing a limit takes two admins, is recorded in evidence and applies on every server at once. Nobody can publish a
  change that raises their own limit. If the limits can't be read, nobody can approve.
- A small team can name one break-glass person who may record "it didn't happen" alone, only while no other known
  reviewer (a workspace key holder, or anyone who signed in within 30 days) could confirm it. Off by default, appointed
  by two other people, and every use is flagged in evidence and on the Controls page.
- The person who requests an action can never approve it; policy changes need two people.
- Compensation is computed from the regulation table; any other amount escalates. So does compensation that Table 1 puts on
  another party, or that names a payee other than the row's.
- As the payer's bank, Verita reverses only money that has come back, or that we have to return ourselves.
- Customers hear an outcome only once the gateway's own record is final, never on an approval. The words are fixed
  templates; a rejection says why and how to go to the grievance officer and the Reserve Bank –
  Integrated Ombudsman Scheme, 2026.
- A webhook with a missing, wrong or non-matching signature changes nothing, and a repeat of one does nothing new.
- Tenants are isolated with Postgres row-level security.

These are tested in `make check`, including red-team suites that try forged facts, inflated
amounts, double payment across channels, a refund asked for again while the first one times out,
self-approval, approving above your limit through the raw API, and promoting autonomy on one
reviewer's word.

## Results

As of 26 December 2026, on synthetic data:

| Check | Result |
| --- | --- |
| `make check` (lint, types, tests, evals) | 1,006 tests pass with Postgres; live tests skip without keys |
| Red-team suites (gateway, channels, workspace, disputes) | Every attack blocked (80 scenarios) |
| Golden decision tables, including one per tenant role | All 68 pass |
| Razorpay test mode, one card payment | ₹1 refund created, read back and reconciled: pending while Razorpay was processing it, and a case for a person once it was done, because only part of the payment went back (RC-13). Test payments have no RRN, so it was matched on the payment id |

## What is real and what is mocked

| Real | Mocked (for now) |
| --- | --- |
| Policy engine, tokens, execution, evidence chain, Postgres stores | Bank, switch and NPCI file layouts: the sample ones are realistic, not official. The parser registry is real |
| Reconciliation, deadline and recommendation logic | NPCI UDIR: the adapter follows public documents and has only talked to a mock server. Other bank portals |
| Workspace, shadow metrics, earned autonomy, evidence packs | Back-office posting of reversals and compensation |
| RBI turnaround table: every row of Table 1, checked against the original PDF ([details](#the-rbi-table)) | WhatsApp, email providers, Freshdesk, identity provider |
| Razorpay: refunds, reading payments, refunds and settlements, and signed webhooks, when you add keys | Razorpay in every test. The scenarios are written by hand from its documentation and checked against answers recorded from a test account (`make record-razorpay`) |
| Model providers, local embeddings (fastembed) and SMS through Twilio, when you add keys | The same three, by default and in every test |

### The RBI table

`policies/regulatory/rbi-dpcp-2026.yaml` holds every row of Table 1, **verified on 26 December 2026 against the original
PDF**, which is in the repository ([RBI-DPSS-2026-27-484.pdf](docs/regulatory/RBI-DPSS-2026-27-484.pdf); a test compares
its SHA-256). Each row names its Sl. no., its days, who has to act and who is paid, with the paragraph for each. T is the
calendar date of the payment in India (para 4.5). An off-us wallet payment takes the row of the system it rode on (8a).

The times and amounts are RBI's words. **Who acts and who is paid is partly our reading**, so both are data you can change
without touching code. Rows where Table 1 doesn't name the obligated party are marked `inferred: true`, with the basis next
to it; the case page and the evidence pack show it too. Have your compliance team confirm:

| Open question | What Verita does | Why it is open |
| --- | --- | --- |
| Who gets the compensation when a transfer isn't credited (2a, 3a, 4a, 5b, 6a, 7a, 8b) | `compensation_payee: beneficiary` | Para 4.4(a) says the penalty is paid "to the beneficiary". But the customer who was debited is the one left without the money until it is reversed, and para 4.1 speaks only of paying "customers", which para 3.1 defines as any end-user |
| Who gets it when a merchant payment isn't confirmed (2b, 2c, 4b, 5a, 8b), or after a revoked mandate (7b) | `account_holder`, the customer who was debited | Para 4.4(a) is about transfers to a beneficiary. Paras 4.1 and 4.8 say "the customer". Only row 1a names the account holder |
| Who has to act in rows 1a, 2a, 2b, 2c, 4b and 8b | Issuer, beneficiary bank, acquirer, acquirer, acquirer, issuer | Table 1 names nobody there. We follow the rows with the same failure (3a, 4a, 5a) and para 4.6 |
| What is owed when the payer's bank sits on returned money | A breach is flagged and a person decides | Para 4.6 sets the day but no amount |

If you work in payments operations and can share what your settlement or MIS files look like
(anonymised), please open an issue: real formats are the most useful contribution right now.

## Also included

Disputes are the product. These parts support it, or came first and can be used on their own.

**Assistant and channels.** A customer assistant on WhatsApp, a website widget and email, with one-time codes by SMS. It
answers from help articles, checks each sentence against them, and proposes account actions that the gateway decides. Actions that move money are
blocked until two admins allow them (`assistant_money`); the demos and the live eval allow them in `examples/config/`.
`make agent-demo` shows a conversation; `make serve-channels` serves the widget.

**Helpdesk.** Tickets, notes and replies go through the gateway like any other write. There is a built-in helpdesk and a
Freshdesk adapter, and a copilot in the workspace that drafts replies.

**Other policy packs.** The same gateway runs refunds (`policies/fintech`), fee reversals, credit limits and replacement
cards (`policies/cards`), and helpdesk writes (`policies/core`). `make demo` runs governed refunds over a real MCP server.

**Providers.** Models from Gemini, Groq, OpenRouter and Anthropic, local embeddings (fastembed), SMS through Twilio, and
Razorpay for refunds and payment data. All are optional and need your own keys, except the embeddings.

### Trying real providers

To try real services, copy the template, fill in only the keys you have, and run the live check:

```bash
cp .env.example .env      # gitignored; every variable is explained in the file
make live-check           # skips whatever has no key, and says so
```

It sends a test prompt to each model provider (Gemini, Groq, OpenRouter, Anthropic), runs 36 customer
messages through the real assistant, measures knowledge search, sends one SMS if `LIVE_SMS_TO` is
set, and with Razorpay test keys makes a test payment link and refund where the account allows it, reads
them back and reconciles one case. It uses synthetic data and stays under each provider's free-tier request rate, so a full run takes
a while; if a daily quota runs out, run it again and it resumes. Reports go to `evals/reports/`,
one file per run, and `live-<provider>-latest` points at the newest full one. For a quick look, `make live-check
ARGS="--max-messages 6"`; its report is marked partial.

### Assistant results

As of 26 December 2026, on synthetic data:

| Check | Result |
| --- | --- |
| Live assistant, Groq, 36 customer messages | 61% fully correct · **0 wrong actions · 0 false claims** |
| Live assistant, Gemini `gemini-3.5-flash-lite`, 6 messages | 5 of 6 correct |
| Knowledge search, fastembed, 30 questions | 77% retrieved |

The live runs are small and use free tiers, so treat them as a floor, not a benchmark. The number that
matters is the zero: when the assistant gets a message wrong it asks, hands off or declines; it hasn't
taken a wrong action or claimed something untrue. Full reports are written to `evals/reports/` and
aren't committed.

## Configuration

Nothing needs configuring for the demo or the tests. `.env.example` explains every variable for live
providers. For running Verita yourself:

| Setting | What |
| --- | --- |
| `VERITA_CONFIG` | API keys and their scopes (agent, intake, verifier, reviewer, admin), with an optional first `approval_limit` per key |
| `VERITA_APPROVAL_LIMITS` | First approval limits per person, in rupees; where a key also sets one, the lower wins. Later changes are made on the Controls page, and both settings are then ignored |
| `GEMINI_MODEL` | Pin to `gemini-3.5-flash-lite`; some newer free models hang |
| `VERITA_WORKSPACE_SECRET` | Signs workspace cookies; required in production |
| `VERITA_DSN` | Postgres for the stores; in-memory without it |
| `VERITA_OIDC_*` | Single sign-on for the workspace |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` | Razorpay API keys. `make live-check` only accepts test keys. On the API server they turn on real refunds |
| `RAZORPAY_WEBHOOK_SECRET` | The secret you gave the webhook. Turns on `POST /v1/webhooks/razorpay` |
| `RAZORPAY_TENANT` | Whose Razorpay account it is; only needed with several tenants |

Three things are set in code, next to your own services: your role in the payments (`DisputeService(role=...)`, see
[above](#how-it-works)), the grievance contact in customers' messages, and the texts themselves
(`policies/notices/dispute-outcomes.yaml`). Have your compliance team read the texts first. The role has no default, and
one service has one role: a bank that is the originator in some payments and the beneficiary bank in others needs one
service for each. Payments with both ends at that bank work in either, once `institution` is set.

Policies say how the gateway reads the amount and which requests can't overlap
(see `policies/disputes/reverse_payment.yaml`):

```yaml
action:
  name: reverse_payment
  risk_class: irreversible
  required_args: [case_id, utr, rail, amount_paise]
  amount_arg: amount_paise      # which argument is the amount
  amount_unit: paise            # rupees (default) or paise
  exclusive_on: [utr]           # one open request per payment
```

`cumulative` (see `policies/fintech/refund_payment.yaml`) makes the gateway add up what already went back on a payment.

### Upgrading an existing deployment

- **`DisputeService` needs a `role`.** As an `originator_bank` you no longer pay compensation for UPI and IMPS transfers, and
  a reversal waits until the money is back; before that Verita recommends a dispute with the beneficiary bank.
- Republish `reverse_payment` and `pay_compensation` (both 1.1) if you published your own versions, for example by promoting
  a slice to autonomy. The old ones don't check the role. Compensation requests that are waiting have no `payee` and escalate
  under the new policy.
- `PaymentOps.credit_compensation` gets a `payee` argument: `beneficiary`, `originator` or `account_holder`.
- Settlement parsers can return `returned` next to `not_credited`. Use it for codes that mean the money is back at the payer's
  bank; without it (or a credit on the bank statement) an originator never sees that it can credit the customer.
- Your own notice texts need a `reversed_to_bank` entry, or loading fails.
- **The chat assistant can no longer ask for actions that move money (refunds, reversals, fees, limits). If yours handles
  refunds, turn on "Money actions by the assistant" on the Controls page: one admin proposes it, another publishes it.**
  From code it is `gateway.approvers.propose_assistant_money` and `publish`. Until then the assistant opens a ticket for
  those requests. Requests it made before the upgrade carry on. Update every server first: an older one can't read
  approval settings saved by a newer one, and nobody can approve there until it is updated.
- An assistant that calls the API should get its own key with only the `intake` scope. The `agent` scope is unchanged and
  can still ask for money actions, so don't give it to an assistant.
- Re-run the ledger migration: it adds a column and a unique index to requests, and tables for approval limits,
  sign-ins and webhook events. Re-run the disputes migration too: it adds `dispute_notices`, the messages to customers.
- **There is a new final request state, `reversed_by_provider`.** Code that treats `executed` as the end should expect
  an executed request to move there. Its money no longer counts as paid back, so another refund goes through the policy
  like a first one.
- The Razorpay webhook is now `/v1/webhooks/razorpay`. Change the address in the Razorpay dashboard.
- Dispute portals now implement `DisputePortal` in `verita_disputes.portals` (`raise_complaint`, `get_status`,
  `respond`, `close`, `list_updates`) instead of `raise_case` and `status`. Republish `raise_partner_dispute` (1.1) if
  you published your own version, and load the two new policies next to it.
- `DisputeService(notify=...)` is gone; set `service.notices` (see `examples/sandbox/stack.py`) and call `start()` on it.
  Cases that were closed before the upgrade stay quiet.
- Add `amount_arg` to your own policy files that move money, or the server won't start.
- Republish refund, reversal and compensation policies that were published from the workspace before
  this release. Until then the one-open-request rule doesn't cover them and reviewers with a limit
  can't approve them.
- **If you use the standalone API and relied on facts sent by callers (`context`), refunds and other money actions now
  escalate.** Either give the gateway a `context_provider`, or have two admins turn on `trust_caller_facts` on the
  Controls page (`uvicorn verita_workspace.main:app` has one). Actions without money are unaffected.
- With a `context_provider`, make sure it returns every section your money policies read. Sections it leaves out are no
  longer taken from the caller unless `trust_caller_facts` is on, and returning `None` always escalates.
- **`CumulativeFacts` was removed from `verita_connectors.payments`**, with `CumulativeRule`, `REFUNDS` and
  `FEE_REVERSALS`; importing them now fails. Pass your own facts provider to the gateway unwrapped and put `cumulative:`
  in the policy's action instead. `PaidBack` moved to `verita_gateway`, and a connector's `refunds_of(target)` became
  `paid_back(action, target)`.
- The refund policy (1.2) adds up earlier refunds. Your facts only need `payment_amount`; the gateway works out
  `refunded_so_far` and `refundable_remaining`. If your payment connector can list refunds, give it a
  `paid_back(action, target)` method so refunds made elsewhere count too. The example fee policy (3.3) works the same
  way with `fee_amount`, and needs a `fee_id` argument. Republish the policy if you published your own version.

## Repository

| Path | What |
| --- | --- |
| `services/disputes` | Cases, reconciliation engine, regulation-as-data clocks, governed dispute actions, evidence packs, earned autonomy |
| `packages/gateway` | [`verita-gateway`](packages/gateway): policy engine, tiers, tokens, execution, evidence, MCP proxy; usable on its own |
| `services/workspace` | Server-rendered team workspace: cases, autonomy, approvals queue, policy sandbox with replay, two-person publish, kill switch, copilot, SSO |
| `services/ledger` | Postgres stores with row-level security: evidence chain, requests, governance state |
| `services/api` | FastAPI decision API with scoped keys (agent, intake, verifier, reviewer, admin) |
| `services/channels` | Intake: WhatsApp, website widget, email, SMS one-time codes, conversation service |
| `services/agent` | Customer-facing assistant: bounded tool loop, retrieval with a sentence-level claim check |
| `services/connectors` | Helpdesk (built-in, Freshdesk) and payment (Razorpay) adapters with local mocks |
| `policies/` | `disputes/`, `notices/` (what customers are told), `regulatory/` (RBI table), `fintech/`, `core/`, `cards/` |
| `evals/` | Golden decision tables, red-team suites, the retrieval eval and the live assistant eval |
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

### Razorpay webhooks on your own machine

Tests never need this. It lets real test-mode events reach a local server, for free:

```bash
echo '{"tenants": {"demo": "policies/fintech"}, "keys": []}' > /tmp/verita.json
export VERITA_CONFIG=/tmp/verita.json RAZORPAY_WEBHOOK_SECRET=<a long random secret you make up>
PYTHONPATH=packages/gateway:services/ledger:services/api:services/connectors uvicorn verita_api.main:app --port 8000
cloudflared tunnel --url http://localhost:8000      # in a second terminal; no account needed; prints a public URL
```

In the Razorpay dashboard, in test mode, open **Accounts & Settings → Webhooks → Add New Webhook**. Enter
`https://<your tunnel>/v1/webhooks/razorpay`, the same secret, and the events `payment.captured`, `payment.failed` and
the four `refund.*` ones. A refund of ₹24.68 in test mode is accepted and then fails, which sends `refund.failed`.

Razorpay refuses some tunnel addresses (ngrok.io, loca.lt and others) and suggests zrok. Its docs don't say whether
trycloudflare.com is accepted, so use zrok if it isn't. Anyone who has the address can reach the server while the tunnel
is open; without the secret they can't make it accept an event.

## Decision API

| Endpoint | Scope | Does |
| --- | --- | --- |
| `POST /v1/cases` | intake | Report a failed payment: opens or joins a case, never moves money. Only there when you add `build_cases_router` |
| `POST /v1/decisions` | agent, intake | Decide an action; returns tier, clause, rationale and, at tier 0, a token. If the target already has an open request, returns that one |
| `POST /v1/requests/{id}/step-up` | verifier | Customer verified; returns a token |
| `POST /v1/requests/{id}/approve` / `reject` | reviewer | Named human decision with a reason; 403 above the reviewer's approval limit |
| `POST /v1/executions` + `Idempotency-Key` | agent, intake (its own requests) | Managed mode: Verita calls the connector; a retry returns the recorded outcome |
| `POST /v1/executions/{id}/result` + `Idempotency-Key` | agent, intake (its own requests) | Advisory mode: the caller executed and reports back |
| `GET /v1/requests/{id}` | agent | State, decision, approver, result |
| `POST /v1/webhooks/razorpay` | Razorpay's signature | Signed news about payments and refunds. It updates facts and never moves money. Only there when `RAZORPAY_WEBHOOK_SECRET` is set |
| `POST /v1/kill-switch` | admin | Stop an action, or all actions, for the tenant |
| `GET /v1/evidence/verify` | admin | Verify the tenant's evidence chain |

A key with the `intake` scope can't have another scope, and gets 403 for any action that handles money unless the tenant
has allowed it.

## Roadmap

- A role per payment instead of per service, for banks on both sides
- A governed way to pay back a debit after a revoked mandate (row 7b); today it goes to a person with its deadline
- Real file formats from payments-ops partners, recorded Razorpay settlements, and the UDIR adapter
  checked against NPCI's own specification
- Keep loaded source files in Postgres; today they are in memory and have to be loaded again after a restart
- Provider status checks for helpdesk writes and MCP tools
- Wire the standalone workspace server to disputes and chat, so follow-ups after a reconciliation run
  on their own
- Deployable images and a hosted demo

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Security issues: see [SECURITY.md](SECURITY.md).

## License

[Apache-2.0](LICENSE).
