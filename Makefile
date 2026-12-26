PY ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
export PYTHONPATH := packages/gateway:services/ledger:services/api:services/connectors:services/agent:services/channels:services/workspace:services/disputes:examples

.PHONY: check lint type test evals retrieval-eval live-check record-razorpay up down demo demo-disputes agent-demo channel-demo serve serve-channels guard

check: lint type guard test evals

lint:
	$(PY) -m ruff check packages services evals examples

type:
	$(PY) -m mypy packages/gateway/verita_gateway services/ledger/verita_ledger services/api/verita_api \
		services/connectors/verita_connectors services/agent/verita_agent services/channels/verita_channels \
		services/workspace/verita_workspace services/disputes/verita_disputes

test:
	$(PY) -m pytest -q

evals:
	$(PY) evals/run.py

# Real services, only when their keys are in .env or the environment. Never part of `make check`.
live-check:
	$(PY) evals/live_check.py $(ARGS)

# Real test-mode answers -> services/connectors/tests/fixtures/razorpay/recorded, e.g. make record-razorpay ARGS="--since 2026-12-26"
record-razorpay:
	$(PY) evals/record_razorpay.py $(ARGS)

retrieval-eval:
	$(PY) evals/retrieval_eval.py

# Rule 4 in CLAUDE.md: no business-specific names in core code.
guard:
	@! grep -rniE --include="*.py" "\\brefund|fee_reversal|\\bemi\\b|credit_limit|replacement_card" \
		packages/gateway/verita_gateway services/api/verita_api services/ledger/verita_ledger \
		services/connectors/verita_connectors/helpdesk services/agent/verita_agent services/channels/verita_channels \
		services/workspace/verita_workspace \
		|| (echo "Business-specific name found in core code" && exit 1)

up:
	docker compose -f infra/docker-compose.yml up -d

down:
	docker compose -f infra/docker-compose.yml down

demo:
	$(PY) examples/flagship_demo.py

agent-demo:
	$(PY) examples/agent_demo.py

channel-demo:
	$(PY) examples/channel_demo.py

demo-disputes:
	$(PY) examples/disputes_demo.py

serve-channels:
	$(PY) -m uvicorn serve_channels:app --app-dir examples --port 8080

serve:
	$(PY) -m uvicorn verita_api.main:app --reload
