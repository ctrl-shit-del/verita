# Contributing to Verita

Thanks for helping. The most valuable contributions right now are real-world knowledge: what
settlement, switch and MIS files actually look like, how dispute portals behave, and edge cases
from payments operations. Code is welcome too.

## Set up

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
make check                # must pass before you open a pull request
make up                   # optional: Postgres for the database tests (see README)
make live-check           # optional: real providers, using the keys in your .env
```

## Ground rules for code

- **Fail closed.** A policy clause that can't be evaluated escalates; unknown state means stopped.
- **No model decides whether money moves.** Reconciliation and recommendations stay rule-based and
  explainable (each rule has an id that appears in the evidence).
- **Every money action goes through the gateway** with a token, an idempotency key and a fresh check.
- **Requesters never approve their own requests; policy changes need two people.**
- **Tests never touch the network.** Use `httpx.MockTransport` or a fake. Anything live goes behind
  `make live-check` and the pytest marker `live`, and is skipped without its keys.
- New environment variables go in `.env.example`, without a value; a test checks this.
- New behaviour comes with tests. New safety-relevant behaviour also gets a red-team scenario in
  `evals/`.
- Keep the core packages (`packages/gateway`, `services/agent`) domain-neutral; payment-specific
  logic belongs in `services/disputes` or `policies/`.

## Pull requests

- One topic per pull request, with a short description of the why.
- `make check` green (ruff, mypy, tests, evals). CI runs the same with Postgres.
- If you change a policy, say what replaying it over past decisions would change.

## Sharing file formats

[docs/parsers.md](docs/parsers.md) shows how to add a bank's layout yourself. Or open an issue with the
"File format" template. Please anonymise: replace UTRs, RRNs, account
numbers, names and amounts with realistic fakes, and keep the column layout, codes and quirks.
