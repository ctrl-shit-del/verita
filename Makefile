PY ?= python3
export PYTHONPATH := packages/gateway:services/ledger:services/api

.PHONY: check lint type test up down demo serve guard

check: lint type guard test

lint:
	$(PY) -m ruff check packages services evals

type:
	$(PY) -m mypy packages/gateway/verita_gateway services/ledger/verita_ledger services/api/verita_api

test:
	$(PY) -m pytest -q

# Rule 4 in CLAUDE.md: no business-specific names in core code.
guard:
	@! grep -rniE --include="*.py" "\\brefund|fee_reversal|\\bemi\\b|credit_limit|replacement_card" \
		packages/gateway/verita_gateway services/api/verita_api services/ledger/verita_ledger \
		|| (echo "Business-specific name found in core code" && exit 1)

up:
	docker compose -f infra/docker-compose.yml up -d

down:
	docker compose -f infra/docker-compose.yml down

demo:
	$(PY) examples/flagship_demo.py

serve:
	$(PY) -m uvicorn verita_api.main:app --reload
