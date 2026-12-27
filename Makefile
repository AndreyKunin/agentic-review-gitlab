# Developer and CI entry points: tests, the image, deployments (INSTALL.md "Building and deploying from the source with make").
# Works from PowerShell, cmd and sh: recipes are plain commands, no shell syntax. Rules about where a
# test level may run live in tests/support/levels.py, not here.
#
# Parameters come from .env.local in the repository root (gitignored; template: .env.example). A value on
# the command line wins over the file, the file over the environment. CI has no .env.local: its values come
# from .gitlab-ci.yml and the project's CI/CD variables. A target stops with the name of any parameter it
# needs that is not set.

MAKE_ENV_FILE ?= .env.local
-include $(MAKE_ENV_FILE)

UV ?= uv

# require NAMES: stops with the first of NAMES that is empty; expands to nothing otherwise
require = $(strip $(foreach name,$(1),$(if $(strip $($(name))),,$(error $(name) is not set: add it to $(MAKE_ENV_FILE) (template .env.example) or give it as make $(name)=...))))

# The Docker targets and the functional and integration levels run in Linux, where Docker (and the local
# GitLab) are: on Windows through the WSL distro WSL_DISTRO, elsewhere directly.
ifeq ($(OS),Windows_NT)
# a 32-bit make (e.g. ezwinports') sees SysWOW64 as System32, which has no wsl.exe: Sysnative is the real one
WSL_EXE := $(or $(wildcard $(subst \,/,$(SystemRoot))/Sysnative/wsl.exe),wsl.exe)
IN_LINUX = $(call require,WSL_DISTRO)$(WSL_EXE) -d $(WSL_DISTRO) --
else
IN_LINUX =
endif

# The image: local IMAGE_NAME:IMAGE_TAG, the same in IMAGE_REGISTRY, and what a deployment runs. `make image`
# builds from a fresh base without the layer cache, as CI does: a cached `apt-get upgrade` layer would keep
# security fixes out (the scan found that 2026-12-08).
IMAGE = $(call require,IMAGE_NAME IMAGE_TAG)$(IMAGE_NAME):$(IMAGE_TAG)
REGISTRY_IMAGE = $(call require,IMAGE_REGISTRY)$(IMAGE_REGISTRY)/$(IMAGE)
DEPLOYED = $(or $(DEPLOY_IMAGE),$(if $(IMAGE_REGISTRY),$(REGISTRY_IMAGE),$(IMAGE)))
# The setup script of SETUP (compose, k8s or aws), with SETUP_ARGS; secrets never pass through make. TIER (2 or 3)
# is passed as --tier when set: unset, the script keeps the installed tier (Tier 2 at a first install)
SETUP_SCRIPT = $(call require,SETUP)$(IN_LINUX) sh deploy/setup/setup-$(SETUP).sh
SETUP_TIER = $(if $(TIER), --tier $(TIER))

.PHONY: help sync lint format test-unit test-functional test-env-check test-integration test-all test-live openapi image image-scan image-push image-ci service-install service-upgrade service-uninstall service-verify agent-pack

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
	@echo openapi           write openapi.json - the API description of the Tier 2 service
	@echo image             build the runtime image IMAGE_NAME:IMAGE_TAG with Docker
	@echo image-scan        scan that image with Trivy - fails on a fixable HIGH or CRITICAL vulnerability
	@echo image-push        tag the image into IMAGE_REGISTRY and push it - after docker login
	@echo image-ci          CI only: build without a Docker daemon - BuildKit - and scan, into image.tar
	@echo service-install   install the service, Tier TIER - default 2 - with deploy/setup/setup-SETUP.sh SETUP_ARGS
	@echo service-upgrade   apply a changed image, /opt/ai-review/defaults.yaml, env or secrets - or move to Tier TIER
	@echo service-uninstall remove the service - its data and /opt/ai-review/defaults.yaml are kept
	@echo service-verify    check that the service answers at its address - Tier 3: and where the agents sign in
	@echo agent-pack        Tier 3: write the pack of AGENT into the project folder PACK_PROJECT - AGENT=list: the agents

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

openapi:
	$(UV) run --locked python -m ai_review.http.app > openapi.json

# image and image-push end with the image's full name (echo runs on the host: it is in cmd and sh); make stops
# before it when a command fails
image:
	$(IN_LINUX) docker build --pull --no-cache --target runtime -t $(IMAGE) .
	@echo built $(IMAGE)

image-scan:
	$(call require,TRIVY_IMAGE)$(IN_LINUX) docker run --rm -v /var/run/docker.sock:/var/run/docker.sock $(TRIVY_IMAGE) image --quiet --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 $(IMAGE)

image-push:
	$(IN_LINUX) docker tag $(IMAGE) $(REGISTRY_IMAGE)
	$(IN_LINUX) docker push $(REGISTRY_IMAGE)
	@echo pushed $(REGISTRY_IMAGE)

# In CI's BuildKit image (no Docker daemon): image.tar and trivy-report.json
image-ci:
	$(call require,TRIVY_IMAGE)sh ci/image-ci.sh $(IMAGE) $(TRIVY_IMAGE)

# Tiers 2 and 3 (INSTALL.md "Install Tier 2", "Install Tier 3"): the image is the deployed one; the scripts ask for
# secrets or read them from the environment
service-install:
	$(SETUP_SCRIPT) --install$(SETUP_TIER) --image $(DEPLOYED) $(SETUP_ARGS)

service-upgrade:
	$(SETUP_SCRIPT) --upgrade$(SETUP_TIER) --image $(DEPLOYED) $(SETUP_ARGS)

service-uninstall:
	$(SETUP_SCRIPT) --uninstall

service-verify:
	$(SETUP_SCRIPT) --verify

# Tier 3: AGENT (agent-pack list names them), PACK_PROJECT (a Linux path), PACK_ARGS (--approval, --private-network)
agent-pack:
	$(SETUP_SCRIPT) --agent-pack $(call require,AGENT)$(AGENT)$(if $(PACK_PROJECT), --project $(PACK_PROJECT))$(if $(PACK_ARGS), $(PACK_ARGS))
