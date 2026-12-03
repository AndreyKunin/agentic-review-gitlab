# Developer and CI entry points (plan step 0, test plan §9).
# Works from PowerShell, cmd and sh: recipes are plain commands, no shell syntax. Rules about where a
# level may run live in tests/support/levels.py, not here.

UV ?= uv

.PHONY: help sync lint format test-unit test-functional test-integration test-all test-live readme

help:
	@echo sync              install the locked dependencies into .venv
	@echo lint              ruff lint, ruff format check, mypy
	@echo format            apply ruff formatting and safe fixes
	@echo test-unit         level 1, unit tests - Windows or Linux; linux_only tests skipped off Linux
	@echo test-functional   level 2, functional tests - in Docker: sh tests/functional/run.sh (Windows: in WSL)
	@echo test-integration  level 3, integration tests - Linux only, WSL distro ai-review-it
	@echo test-all          levels 1, 2, 3 in order, stopping at the first failing level
	@echo test-live         by hand only: one adapter against its real provider - needs AI_REVIEW_LIVE=1
	@echo readme            regenerate the root README.md - available from plan step 22

sync:
	$(UV) sync --locked

lint:
	$(UV) run --locked ruff check .
	$(UV) run --locked ruff format --check .
	$(UV) run --locked mypy
	$(UV) run --locked mypy --platform linux

format:
	$(UV) run --locked ruff format .
	$(UV) run --locked ruff check --fix .

test-unit:
	$(UV) run --locked pytest tests/unit

test-functional:
	$(UV) run --locked pytest tests/functional

test-integration:
	$(UV) run --locked pytest tests/integration

test-all: test-unit test-functional test-integration

# Never part of test-all: calls a real provider (costs money). Skipped unless AI_REVIEW_LIVE=1.
test-live:
	$(UV) run --locked pytest tests/live -s

readme:
	$(error 'ai-review docs readme' is built in plan step 22, design section 11)
