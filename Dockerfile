# The ai-review image (design §8.1, first version: plan step 11).
#
#   runtime  the product: Python, git and the app only; no uv, no compilers, no package caches; non-root.
#            No ENTRYPOINT: GitLab's docker executor runs the job script through the image's shell.
#   dev      emulators and the functional test runner (test plan §4.1): development dependencies, the tests,
#            and the Docker CLI to start job containers. Never shipped.

FROM python:3.15-slim AS base
RUN apt-get update -qq \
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
COPY docs/review-plugin.md docs/review-plugin.md
RUN uv sync --locked --no-dev --no-install-project
COPY ai_review ai_review
RUN uv sync --locked --no-dev --no-editable

FROM base AS runtime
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
 && apt-get install -y -qq --no-install-recommends docker-cli \
 && rm -rf /var/lib/apt/lists/*
RUN uv sync --locked --no-install-project
COPY tests tests
COPY Makefile ./
RUN uv sync --locked
ENV PATH=/app/.venv/bin:$PATH
CMD ["python", "-m", "pytest", "tests/functional"]
