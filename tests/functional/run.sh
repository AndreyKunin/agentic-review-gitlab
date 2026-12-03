#!/bin/sh
# Run the functional suite in its Docker environment (test plan §4.1, §9). Needs Docker with Compose;
# on Windows run it in WSL:  wsl -- sh tests/functional/run.sh [pytest arguments]
# Always removes the environment's containers and volumes afterwards.
set -u
cd "$(dirname "$0")"
docker compose --profile tests --profile job build --quiet || exit 2
docker compose up -d --wait gitlab-emu llm-emu openbao moto || { docker compose down -v; exit 2; }
docker compose --profile tests run --rm tests python -m pytest tests/functional -p no:cacheprovider "$@"
status=$?
docker compose --profile tests --profile job down -v --remove-orphans
exit $status
