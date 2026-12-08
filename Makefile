# Developer and CI entry points (plan step 0, test plan §9).
# Works from PowerShell, cmd and sh: recipes are plain commands, no shell syntax. Rules about where a
# level may run live in tests/support/levels.py, not here.

UV ?= uv

# The functional and integration levels run in Linux, where Docker (and the local GitLab) are: on Windows
# through the WSL distro that has them (override with make WSL_DISTRO=...), elsewhere directly.
WSL_DISTRO ?= Ubuntu-22.04
ifeq ($(OS),Windows_NT)
# a 32-bit make (e.g. ezwinports') sees SysWOW64 as System32, which has no wsl.exe: Sysnative is the real one
WSL_EXE := $(or $(wildcard $(subst \,/,$(SystemRoot))/Sysnative/wsl.exe),wsl.exe)
IN_LINUX = $(WSL_EXE) -d $(WSL_DISTRO) --
else
IN_LINUX =
endif

.PHONY: help sync lint format test-unit test-functional test-env-check test-integration test-all test-live readme

help:
	@echo sync              install the locked dependencies into .venv
	@echo lint              ruff lint, ruff format check, mypy
	@echo format            apply ruff formatting and safe fixes
	@echo test-unit         level 1, unit tests - Windows or Linux, linux_only tests skipped off Linux
	@echo test-functional   level 2, functional tests in their Docker environment - on Windows in WSL_DISTRO
	@echo test-env-check    is this machine ready for the integration level - read-only
	@echo test-integration  level 3: setup, integration tests, teardown - k3d in Docker, on Windows in WSL_DISTRO
	@echo test-all          levels 1, 2, 3 in order, stopping at the first failing level
	@echo test-live         by hand only: one adapter against its real provider - needs AI_REVIEW_LIVE=1
	@echo readme            regenerate the generated parts of README.md and openapi.json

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
	$(IN_LINUX) sh tests/functional/run.sh

test-env-check:
	$(IN_LINUX) sh tests/integration/check.sh

test-integration:
	$(IN_LINUX) sh tests/integration/cycle.sh

test-all: test-unit test-functional test-integration

# Never part of test-all: calls a real provider (costs money). Skipped unless AI_REVIEW_LIVE=1.
test-live:
	$(UV) run --locked pytest tests/live -s

readme:
	$(UV) run --locked ai-review docs readme
