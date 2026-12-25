#!/bin/sh
# Remove the integration environment (test plan §5.7, as changed 2026-12-03). Run at the end of every run, also
# when tests fail:
#
#   sh tests/integration/teardown.sh
#
# 1. artifacts (pod logs, descriptions) into tests/integration/out/<timestamp>/  2. what provision.py made in
# GitLab (group, users, runner) and GitLab's local-requests setting back  3. the k3d cluster  4. the images.
# Afterwards no k3d container is left. Each step runs even if an earlier one failed.
set -u
. "$(dirname "$0")/lib.sh"
status=0

if cluster_exists && docker ps --format '{{.Names}}' | grep -qx "$SERVER"; then
    out="$REPO/tests/integration/out/$(date +%Y%m%d-%H%M%S)"
    say "artifacts into $out"
    mkdir -p "$out"
    for ns in ai-review ai-review-local ai-review-test gitlab-runner; do
        kubectl -n "$ns" describe pods >"$out/describe-$ns.txt" 2>&1
        for pod in $(kubectl -n "$ns" get pods -o name 2>/dev/null); do
            kubectl -n "$ns" logs --all-containers "$pod" >"$out/logs-$ns-${pod#pod/}.txt" 2>&1
        done
    done
fi

if [ -f "$STATE/state.json" ]; then
    # an earlier teardown whose GitLab part failed has removed the images: the clean-up needs the dev image
    # (seen 2026-12-23: GitLab answered 500 right after a restart, and the next teardown skipped GitLab)
    docker image inspect "$DEV_IMAGE" >/dev/null 2>&1 \
        || docker build -q --target dev -t "$DEV_IMAGE" "$REPO" >/dev/null || status=1
    say "GitLab: removing group $GROUP, its users and runner"
    docker run --rm -i \
        -v "$STATE:/state" -v "$CREDENTIALS/gitlab-root-token:/secrets/gitlab-root-token:ro" \
        -e IT_STATE=/state -e IT_HOST="$(host_address)" -e IT_GROUP="$GROUP" -e IT_SERVICE_PORT="$SERVICE_PORT" \
        -e IT_PRODUCT_IMAGE="$PRODUCT_IMAGE" \
        "$DEV_IMAGE" python -m tests.integration.provision remove && rm -f "$STATE/group" || status=1
fi

if cluster_exists; then
    say "deleting the k3d cluster"
    k3d cluster delete "$CLUSTER" >/dev/null || status=1
fi
rm -f "$STATE/kubeconfig"

say "removing the images"
docker image rm -f "$PRODUCT_IMAGE" "$DEV_IMAGE" >/dev/null 2>&1 || true

if docker ps -a --format '{{.Names}}' | grep -q "^k3d-$CLUSTER"; then
    say "FAILED: k3d containers are left"; status=1
fi
exit $status
