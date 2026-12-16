.PHONY: help up down logs db gen-seed seed test run trace cli drain eval audit screenshots psql lock

# Docker only: every target runs inside the app image. One-off commands mount the working tree
# over /app, so code and data edits apply without a rebuild. The services (`make up`) use the image.
GIT_COMMIT := $(shell git rev-parse --short HEAD 2>/dev/null)
RUN := docker compose run --rm -T -e GIT_COMMIT=$(GIT_COMMIT) -v $(CURDIR):/app app

help:
	@echo "make up        build and start db + dashboard (http://127.0.0.1:8000) + worker"
	@echo "make down      stop everything"
	@echo "make logs      follow app and worker logs"
	@echo "make db        start only PostgreSQL"
	@echo "make gen-seed  regenerate data/*.json(l) from scripts/gen_seed.py (deterministic, seed 42)"
	@echo "make seed      validate ground truth and load data/ into the database (wipes CRM tables)"
	@echo "make test      run tests (no LLM calls; uses a separate <db>_test database)"
	@echo "make run M=M-001 [REDTEAM=1]  process one message with the agents and print the trace"
	@echo "make trace M=M-001            show a message's stored trace"
	@echo "make cli ARGS='approve 12'   scripts/cli.py (messages, proposals, approve, reject, kill on|off|status)"
	@echo "make drain     run the agents on every queued message, then exit"
	@echo "make eval [ARGS='--limit 20']  eval vs ground truth -> reports/eval.md (reseeds; stops the worker meanwhile)"
	@echo "make audit [ARGS='--only a1']  acceptance audit -> reports/acceptance.md (separate crm_acceptance DB)"
	@echo "make screenshots  portfolio screenshots of the running dashboard -> docs/screenshots/portfolio/"
	@echo "make psql      open psql on the crm database"
	@echo "make lock      refresh uv.lock after editing pyproject.toml"

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f app worker

db:
	docker compose up -d db

gen-seed:
	$(RUN) python scripts/gen_seed.py

seed:
	$(RUN) python scripts/seed.py

test:
	$(RUN) pytest -q $(ARGS)

run:
	$(RUN) python scripts/cli.py run $(M) --trace $(if $(REDTEAM),--redteam,)

trace:
	$(RUN) python scripts/cli.py trace $(M)

cli:
	$(RUN) python scripts/cli.py $(ARGS)

drain:
	$(RUN) python -m app.worker --drain

eval:
	@was_up=$$(docker compose ps --status running -q worker); \
	[ -n "$$was_up" ] && docker compose stop worker; \
	rc=0; $(RUN) python scripts/eval.py $(ARGS) || rc=$$?; \
	[ -n "$$was_up" ] && docker compose start worker; \
	exit $$rc

audit:
	docker compose run --rm -T -e GIT_COMMIT=$(shell git describe --always --dirty --abbrev=7 2>/dev/null) \
	  -v $(CURDIR):/app app python -m scripts.acceptance.run_all $(ARGS)

screenshots:
	./crm screenshots

psql:
	docker compose exec db psql -U crm crm

lock:
	docker run --rm -u $(shell id -u):$(shell id -g) -e UV_CACHE_DIR=/tmp/uv -v $(CURDIR):/w -w /w ghcr.io/astral-sh/uv:0.9-python3.12-bookworm-slim uv lock
