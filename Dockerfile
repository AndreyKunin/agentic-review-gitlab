# The ai-review image (design §8.1, first version: plan step 11).
#
#   runtime  the product: Python, git and the app only; no uv, no compilers, no package caches; non-root.
#            No ENTRYPOINT: GitLab's docker executor runs the job script through the image's shell.
#   dev      emulators and the functional test runner (test plan §4.1): development dependencies, the tests,
#            and the Docker CLI to start job containers. Never shipped.

FROM python:3.15-slim AS base
# Debian's security updates at build time: the base image can lag behind them (plan step 18's image scan)
RUN apt-get update -qq \
 && apt-get upgrade -y -qq \
 && apt-get install -y -qq --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

FROM base AS build
RUN pip install --quiet --no-cache-dir --root-user-action=ignore "uv==0.13.10"
ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY README.md README.md
RUN uv sync --locked --no-dev --no-install-project
COPY ai_review ai_review
COPY deploy/setup deploy/setup
COPY deploy/compose deploy/compose
COPY deploy/helm/ai-review deploy/helm/ai-review
RUN uv sync --locked --no-dev --no-editable

FROM base AS runtime
# no package manager (design §8.1): pip goes, and so do the wheels CPython bundles for ensurepip and its own
# tests — the product never installs anything, and their vendored copies (urllib3, msgpack, setuptools) only
# add vulnerabilities (plan step 18's image scan). The build fails if any is left.
RUN python -m pip uninstall -y -q pip \
 && lib="$(python -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')" \
 && rm -rf "$lib/ensurepip" "$lib/test/wheeldata" \
 && ! find /usr/local -name 'pip' -o -name '*.whl' | grep -q .
# its own user and group 10001, no login shell; no setuid/setgid file left in the image (design §8.1)
RUN groupadd --gid 10001 ai-review \
 && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin ai-review \
 && mkdir /work /data \
 && chown 10001:10001 /work /data \
 && find / -xdev -perm /6000 -type f -exec chmod a-s {} +
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    AI_REVIEW_WORK_DIR=/work \
    AI_REVIEW_DATA_DIR=/data
USER 10001:10001
WORKDIR /home/ai-review
CMD ["ai-review", "--help"]

FROM build AS dev
RUN apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends docker-cli docker-compose \
 && rm -rf /var/lib/apt/lists/*
RUN uv sync --locked --no-install-project
COPY tests tests
COPY deploy deploy
COPY Makefile openapi.json .env.example ./
RUN uv sync --locked
ENV PATH=/app/.venv/bin:$PATH
CMD ["python", "-m", "pytest", "tests/functional"]
