# Developer commands. Everything runs inside Docker, so the host only needs Docker.
# Windows without `make`: use scripts/dev.ps1 with the same target names.

COMPOSE := docker compose
RUN_API := $(COMPOSE) run --rm api
RUN_API_NODEPS := $(COMPOSE) run --rm --no-deps api

.DEFAULT_GOAL := help
.PHONY: help up down restart logs ps migrate revision test test-unit lint format typecheck frontend-check eval check shell

help: ## List available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-12s %s\n", $$1, $$2}'

up: ## Build and start the stack in the background
	$(COMPOSE) up -d --build

down: ## Stop the stack (data volumes are kept)
	$(COMPOSE) down

restart: down up ## Restart the stack

logs: ## Follow API logs
	$(COMPOSE) logs -f api

ps: ## Show service status
	$(COMPOSE) ps

migrate: ## Apply database migrations
	$(COMPOSE) run --rm migrate

revision: ## Create a migration: make revision m="add users table"
	$(RUN_API) alembic revision --autogenerate -m "$(m)"

test: ## Run the full test suite with coverage (starts Postgres if needed)
	$(RUN_API) pytest --cov

test-unit: ## Run tests that need no database
	$(RUN_API_NODEPS) pytest -m "not integration"

lint: ## Ruff lint + format check
	$(RUN_API_NODEPS) sh -c "ruff check . && ruff format --check ."

format: ## Auto-format and fix lint issues
	$(RUN_API_NODEPS) sh -c "ruff format . && ruff check --fix ."

typecheck: ## MyPy (strict)
	$(RUN_API_NODEPS) mypy

frontend-check: ## Frontend format check, lint, typecheck and tests (in Docker)
	docker build --target check frontend

eval: ## LLM/analytics evaluation suite (offline baseline, no API key)
	$(RUN_API_NODEPS) python -m evals

check: lint typecheck test frontend-check eval ## Everything CI runs

shell: ## Shell inside the backend container
	$(RUN_API_NODEPS) bash
