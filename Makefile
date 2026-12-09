# Developer and CI entry points: tests, the image, deployments (README "Building and deploying with make").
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
COMPOSE = $(call require,COMPOSE_DIR)$(IN_LINUX) env AI_REVIEW_IMAGE=$(DEPLOYED) $(if $(AI_REVIEW_HOST_PORT),AI_REVIEW_HOST_PORT=$(AI_REVIEW_HOST_PORT) )docker compose -f $(COMPOSE_DIR)/compose.yaml
# config init's options for the adapters that need more than a model (each one only when set)
INIT_OPTIONS = $(if $(VERIFIER_MODEL),--verifier-model $(VERIFIER_MODEL) )$(if $(MODEL_REGION),--region $(MODEL_REGION) )$(if $(MODEL_ENDPOINT_HOST),--endpoint-host $(MODEL_ENDPOINT_HOST) )$(if $(MODEL_CONTEXT_WINDOW),--context-window $(MODEL_CONTEXT_WINDOW) )
# the chart's image from IMAGE_REGISTRY, unless DEPLOY_IMAGE pins it (then the values file holds the digest)
HELM_SET_IMAGE = $(if $(DEPLOY_IMAGE),,$(if $(IMAGE_REGISTRY),--set image.repository=$(IMAGE_REGISTRY)/$(IMAGE_NAME) --set image.tag=$(IMAGE_TAG)))

.PHONY: help sync lint format test-unit test-functional test-env-check test-integration test-all test-live openapi image image-scan image-push image-ci defaults-file config-validate compose-up compose-down compose-check compose helm-deploy helm-uninstall admin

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
	@echo defaults-file     Tier 2: write the service settings file DEFAULTS_FILE for MODEL_ADAPTER and MODEL_NAME
	@echo config-validate   Tier 2: check the service settings file DEFAULTS_FILE with the image
	@echo compose-up        Tier 2: start or update the service from COMPOSE_DIR and wait until it is healthy
	@echo compose-down      Tier 2: stop the service - its data volume is kept
	@echo compose-check     Tier 2: the service checks its secrets, in its container
	@echo compose           Tier 2: any docker compose command on the service - make compose ARGS=ps
	@echo helm-deploy       Tier 2: install or upgrade the chart as HELM_RELEASE in HELM_NAMESPACE with HELM_VALUES
	@echo helm-uninstall    Tier 2: uninstall the chart - its volume is kept
	@echo admin             Tier 2: the admin CLI in the image - make admin ARGS=configuration get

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

# Tier 2: the service's defaults.yaml, the image's template plus the chosen model (there is no default model)
defaults-file:
	$(call require,DEFAULTS_FILE MODEL_ADAPTER MODEL_NAME HOST_USER)$(IN_LINUX) docker run --rm --user $(HOST_USER) -v $(dir $(DEFAULTS_FILE)):/out $(DEPLOYED) ai-review config init --adapter $(MODEL_ADAPTER) --model $(MODEL_NAME) $(INIT_OPTIONS)--output /out/$(notdir $(DEFAULTS_FILE))

config-validate:
	$(call require,DEFAULTS_FILE)$(IN_LINUX) docker run --rm -v $(DEFAULTS_FILE):/defaults.yaml:ro $(DEPLOYED) ai-review config validate /defaults.yaml

compose-up:
	$(COMPOSE) up -d --wait

compose-down:
	$(COMPOSE) down

compose-check:
	$(COMPOSE) exec ai-review ai-review secrets check

# compose.yaml needs AI_REVIEW_IMAGE for every command, not only up: this sets it
compose:
	$(call require,ARGS)$(COMPOSE) $(ARGS)

helm-deploy:
	$(call require,HELM HELM_RELEASE HELM_NAMESPACE HELM_VALUES)$(IN_LINUX) $(HELM) upgrade --install $(HELM_RELEASE) deploy/helm/ai-review --namespace $(HELM_NAMESPACE) --values $(HELM_VALUES) $(HELM_SET_IMAGE)

helm-uninstall:
	$(call require,HELM HELM_RELEASE HELM_NAMESPACE)$(IN_LINUX) $(HELM) uninstall $(HELM_RELEASE) --namespace $(HELM_NAMESPACE)

admin:
	$(call require,ARGS ADMIN_ENV_FILE ADMIN_WORK_DIR HOST_USER)$(IN_LINUX) docker run --rm --network host --env-file $(ADMIN_ENV_FILE) --user $(HOST_USER) -v $(ADMIN_WORK_DIR):/w -w /w $(DEPLOYED) ai-review admin $(ARGS)
