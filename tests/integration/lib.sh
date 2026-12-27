# Shared by setup.sh, teardown.sh and run.sh (test plan §5.1, as changed 2026-12-03): a k3d cluster inside
# the Docker of the WSL distro, and the developer's local GitLab. Nothing is installed: k3d, kubectl (inside
# the k3s node) and helm run as containers.
#
# Sourced, not run. Needs: Docker (the user in the docker group), and the admin token of the local GitLab in
# $CREDENTIALS/gitlab-root-token — outside the repository, never printed (test plan §7.3).
#
# WSL2's Docker runs on cgroup v1, which the kubelet of Kubernetes 1.35 refuses unless told otherwise:
# setup.sh passes fail-cgroupv1=false (checked 2026-12-05: without it the k3s node never becomes ready).

CLUSTER=ai-review-it
NETWORK="k3d-$CLUSTER"
SERVER="k3d-$CLUSTER-server-0"
K3D_IMAGE=ghcr.io/k3d-io/k3d:5.9.0
HELM_IMAGE=alpine/helm:3.22.1
RUNNER_CHART_VERSION=0.95.2         # GitLab Runner 19.6.2, the local GitLab's version
SERVICE_PORT=8088                   # host port of the cluster's ingress (Traefik): webhooks, Tier 2 jobs, tests
LOCAL_SERVICE_HOST=ai-review-local.it   # the Tier 3 service on that ingress, by host name (provision.py)
PRODUCT_IMAGE=ai-review:it          # the runtime image: service and CI jobs
DEV_IMAGE=ai-review:it-dev          # llm-emu, provisioning, the test runner

REPO="$(cd "$(dirname "$0")/../.." && pwd)"

# Test credentials and the state of a run live with the other test credentials, outside the repository.
if [ -z "${CREDENTIALS:-}" ]; then
    profile="$(cmd.exe /c 'echo %USERPROFILE%' 2>/dev/null | tr -d '\r')"
    CREDENTIALS="$(wslpath "$profile")/.ai-review"
fi
STATE="$CREDENTIALS/it"

# Everything the suite creates in GitLab lives under one top group, named by setup.sh for each environment and
# kept in the state until teardown.sh. A name of its own each time: GitLab never issues ID tokens again for
# the path of a deleted project (the job fails with "id_token_burned_project_path", seen on 19.6.2), so the
# paths of an earlier environment cannot be used again.
GROUP="$(cat "$STATE/group" 2>/dev/null || true)"

say() { printf '%s %s\n' "$(date +%H:%M:%S)" "$*"; }
fail() { say "FAILED: $*" >&2; exit 1; }

# The WSL VM's address: where pods and containers reach the local GitLab and the cluster's ingress. It changes
# at every WSL start, so it is read each time.
host_address() { ip -4 -o addr show eth0 | awk '{print $4}' | cut -d/ -f1; }

k3d() { docker run --rm -v /var/run/docker.sock:/var/run/docker.sock "$K3D_IMAGE" "$@"; }
kubectl() { docker exec -i "$SERVER" kubectl "$@"; }
helm() {
    docker run --rm -i --network "$NETWORK" \
        -v "$STATE/kubeconfig:/kube/config:ro" -e KUBECONFIG=/kube/config \
        -v "$REPO/deploy/helm:/charts:ro" -v "$REPO/tests/integration:/it:ro" -v "$STATE:/state:ro" \
        -e HELM_CACHE_HOME=/tmp/helm -e HELM_CONFIG_HOME=/tmp/helm -e HELM_DATA_HOME=/tmp/helm \
        "$HELM_IMAGE" "$@"
}

# A container of the dev image on the cluster's network, with the run's state (tokens) and the Docker socket
# (kubectl through the k3s node). Used for provisioning and for the test runner.
dev() {
    docker run --rm -i --network "$NETWORK" --add-host "$LOCAL_SERVICE_HOST:$(host_address)" \
        -v "$STATE:/state" -v /var/run/docker.sock:/var/run/docker.sock \
        -e IT_STATE=/state -e IT_HOST="$(host_address)" -e IT_GROUP="$GROUP" -e IT_SERVER="$SERVER" \
        -e IT_SERVICE_PORT="$SERVICE_PORT" -e IT_PRODUCT_IMAGE="$PRODUCT_IMAGE" \
        "$DEV_IMAGE" "$@"
}

cluster_exists() { docker ps -a --format '{{.Names}}' | grep -qx "$SERVER"; }
