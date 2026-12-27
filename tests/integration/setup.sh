#!/bin/sh
# Build the integration environment (test plan §5.3, as changed 2026-12-03). Idempotent: run it again to bring
# a half-built environment up to date. Run inside the WSL distro:
#
#   sh tests/integration/setup.sh
#
# Steps: prerequisites → images → k3d cluster → namespaces and llm-emu → GitLab (provision.py) → secrets →
# the ai-review chart, as Tier 2 and as Tier 3 → the runner chart → webhooks → /readyz. teardown.sh removes all
# of it.
set -eu
. "$(dirname "$0")/lib.sh"

HOST="$(host_address)"
GITLAB="http://$HOST"

say "prerequisites"
docker info >/dev/null 2>&1 || fail "Docker is not running in this distro"
[ -r "$CREDENTIALS/gitlab-root-token" ] || fail "no admin token at $CREDENTIALS/gitlab-root-token (test plan §7.3)"
tries=0
while :; do  # a GitLab that is still starting answers 502 for a few minutes
    code="$(curl -s -o /dev/null -w '%{http_code}' "$GITLAB/api/v4/version" || true)"
    [ "$code" = 502 ] && [ $tries -lt 60 ] || break
    tries=$((tries + 1)); sleep 5
done
[ "$code" = 401 ] || [ "$code" = 200 ] || fail "the local GitLab does not answer at $GITLAB (HTTP $code) — start it"
if ss -ltnH | awk '{print $4}' | grep -q ":$SERVICE_PORT\$" && ! cluster_exists; then
    fail "port $SERVICE_PORT is taken; the cluster's ingress needs it"
fi
mkdir -p "$STATE"

say "images"
docker build -q --target runtime -t "$PRODUCT_IMAGE" "$REPO" >/dev/null
docker build -q --target dev -t "$DEV_IMAGE" "$REPO" >/dev/null

if cluster_exists && ! docker ps --format '{{.Names}}' | grep -qx "$SERVER"; then
    # Docker restarts the node after the distro restarts (WSL ends an idle distro), though on cgroup v1 the
    # first attempts can fail (runc writing devices.allow — seen 2026-12-05). One that stays down: rebuild.
    say "the cluster's node is not running: recreating the cluster"
    k3d cluster delete "$CLUSTER" >/dev/null
fi
if ! cluster_exists; then
    say "k3d cluster $CLUSTER"
    k3d cluster create "$CLUSTER" --servers 1 --agents 0 --wait --timeout 300s \
        -p "$SERVICE_PORT:80@loadbalancer" \
        --k3s-arg "--kubelet-arg=fail-cgroupv1=false@server:*" \
        --kubeconfig-update-default=false --kubeconfig-switch-context=false >/dev/null
fi
# helm reaches the API server by the node's name on the cluster's network
kubectl config view --raw | sed "s#https://127.0.0.1:6443#https://$SERVER:6443#" >"$STATE/kubeconfig"
chmod 600 "$STATE/kubeconfig"
until kubectl get nodes 2>/dev/null | grep -q ' Ready '; do sleep 2; done

say "images into the cluster"
k3d image import -c "$CLUSTER" "$PRODUCT_IMAGE" "$DEV_IMAGE" >/dev/null

say "namespaces, llm-emu, ingress"
kubectl apply -f - <"$REPO/tests/integration/cluster.yaml" >/dev/null
kubectl -n ai-review-test rollout restart deployment/llm-emu >/dev/null   # a rebuilt image is picked up
kubectl -n ai-review-test rollout status deployment/llm-emu --timeout=180s >/dev/null

if [ -z "$GROUP" ]; then
    GROUP="ai-review-it-$(date +%Y%m%d%H%M%S)"
    mkdir -p "$STATE" && printf '%s' "$GROUP" >"$STATE/group"
fi
say "GitLab: group $GROUP, users, projects, runner, variables"
docker run --rm -i --network "$NETWORK" \
    -v "$STATE:/state" -v "$CREDENTIALS/gitlab-root-token:/secrets/gitlab-root-token:ro" \
    -e IT_STATE=/state -e IT_HOST="$HOST" -e IT_GROUP="$GROUP" -e IT_SERVICE_PORT="$SERVICE_PORT" \
    -e IT_PRODUCT_IMAGE="$PRODUCT_IMAGE" \
    "$DEV_IMAGE" python -m tests.integration.provision create

say "secrets"
kubectl -n ai-review create secret generic ai-review-secrets --from-env-file=/dev/stdin \
    --dry-run=client -o yaml <"$STATE/service.env" | kubectl apply -f - >/dev/null
{ printf 'runner-registration-token=\nrunner-token='; cat "$STATE/runner-token"; printf '\n'; } |
    kubectl -n gitlab-runner create secret generic gitlab-runner-token --from-env-file=/dev/stdin \
        --dry-run=client -o yaml | kubectl apply -f - >/dev/null

say "the ai-review chart"
helm upgrade --install ai-review /charts/ai-review -n ai-review -f /it/service-values.yaml \
    --set gitlabUrl="$GITLAB" --set "networkPolicy.egress.gitlab.cidrs[0]=$HOST/32" \
    --set-file defaults=/state/defaults.yaml --wait --timeout 5m >/dev/null
kubectl -n ai-review rollout restart deployment/ai-review >/dev/null    # a rebuilt image is picked up
kubectl -n ai-review rollout status deployment/ai-review --timeout=300s >/dev/null

say "the ai-review chart as a Tier 3 service"
kubectl -n ai-review-local create secret generic ai-review-local-secrets --from-env-file=/dev/stdin \
    --dry-run=client -o yaml <"$STATE/service-local.env" | kubectl apply -f - >/dev/null
helm upgrade --install ai-review-local /charts/ai-review -n ai-review-local -f /it/tier3-values.yaml \
    --set gitlabUrl="$GITLAB" --set "networkPolicy.egress.gitlab.cidrs[0]=$HOST/32" \
    --set-file defaults=/state/local-defaults.yaml --wait --timeout 5m >/dev/null
kubectl -n ai-review-local rollout restart deployment/ai-review-local >/dev/null
kubectl -n ai-review-local rollout status deployment/ai-review-local --timeout=300s >/dev/null

say "the runner chart"
helm upgrade --install gitlab-runner gitlab-runner --repo https://charts.gitlab.io \
    --version "$RUNNER_CHART_VERSION" -n gitlab-runner -f /it/runner-values.yaml \
    --set gitlabUrl="$GITLAB/" --wait --timeout 5m >/dev/null

say "service readiness through the ingress"
tries=0
until [ "$(curl -s -o /dev/null -w '%{http_code}' "http://$HOST:$SERVICE_PORT/readyz")" = 200 ]; do
    tries=$((tries + 1)); [ $tries -lt 60 ] || fail "/readyz is not 200 at http://$HOST:$SERVICE_PORT"
    sleep 2
done

tries=0
until [ "$(curl -s -o /dev/null -w '%{http_code}' -H "Host: $LOCAL_SERVICE_HOST" "http://$HOST:$SERVICE_PORT/readyz")" = 200 ]; do
    tries=$((tries + 1)); [ $tries -lt 60 ] || fail "the Tier 3 service's /readyz is not 200 at $LOCAL_SERVICE_HOST"
    sleep 2
done

say "webhooks (deploy/setup/webhooks.py, as the setup scripts make them)"
dev python -m tests.integration.provision webhooks

say "ready: GitLab $GITLAB group $GROUP, service http://$HOST:$SERVICE_PORT, Tier 3 http://$LOCAL_SERVICE_HOST:$SERVICE_PORT"
