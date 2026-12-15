#!/bin/sh
# Check the test machine for the integration suite (test plan §7, `make test-env-check`). Read-only: changes
# nothing, prints what it found and ends with a verdict. Run inside the WSL distro:
#
#   sh tests/integration/check.sh
#
# Exit 0: setup.sh can run. Exit 1: something setup.sh needs is missing (lines marked MISSING). Resources below
# what the suite passed on are warnings only: they are estimates, and a smaller machine may still pass.
set -u
. "$(dirname "$0")/lib.sh"

# What M5 passed on (2026-12-06): 8 CPUs and 11.7 GiB in the WSL VM, the small profile (test plan §5.1).
MIN_CPUS=8
MIN_MEMORY_GB=11
MIN_DISK_GB=20  # the two images, the k3s images and the build cache (estimate)

missing=0
ok() { printf '  ok       %s\n' "$*"; }
warn() { printf '  warning  %s\n' "$*"; }
bad() { printf '  MISSING  %s\n' "$*"; missing=$((missing + 1)); }

say "the test machine (test plan §7)"

for tool in curl awk ss ip; do
    command -v "$tool" >/dev/null 2>&1 && ok "$tool" || bad "$tool (needed by the integration scripts)"
done

if docker info >/dev/null 2>&1; then
    ok "Docker $(docker version --format '{{.Server.Version}}' 2>/dev/null), cgroup v$(docker info --format '{{.CgroupVersion}}' 2>/dev/null)"
    root="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null)"
    free_gb="$(df -Pk "${root:-/}" 2>/dev/null | awk 'NR == 2 {printf "%d", $4 / 1048576}')"
    if [ "${free_gb:-0}" -ge "$MIN_DISK_GB" ]; then
        ok "disk: ${free_gb} GB free for Docker"
    else
        warn "disk: ${free_gb:-?} GB free for Docker (estimate needed: $MIN_DISK_GB GB)"
    fi
else
    bad "Docker in this distro, usable without sudo (the user in the docker group)"
fi

cpus="$(nproc 2>/dev/null || echo 0)"
memory_gb="$(awk '/^MemTotal:/ {printf "%d", $2 / 1048576}' /proc/meminfo 2>/dev/null)"
[ "$cpus" -ge "$MIN_CPUS" ] && ok "CPUs: $cpus" || warn "CPUs: $cpus (the suite passed on $MIN_CPUS)"
if [ "${memory_gb:-0}" -ge "$MIN_MEMORY_GB" ]; then
    ok "memory: ${memory_gb} GB"
else
    warn "memory: ${memory_gb:-?} GB (the suite passed on $MIN_MEMORY_GB GB)"
fi

if [ -r "$CREDENTIALS/gitlab-root-token" ]; then
    ok "admin token: $CREDENTIALS/gitlab-root-token"
else
    bad "the local GitLab's admin token at $CREDENTIALS/gitlab-root-token (test plan §7.3)"
fi

HOST="$(host_address)"
if [ -z "$HOST" ]; then
    bad "an IPv4 address on eth0 (where pods reach GitLab and the cluster's ingress)"
else
    ok "WSL VM address: $HOST"
    code="$(curl -s -o /dev/null -w '%{http_code}' "http://$HOST/api/v4/version" || true)"
    if [ "$code" = 401 ] || [ "$code" = 200 ]; then
        version=""
        if [ -r "$CREDENTIALS/gitlab-root-token" ]; then
            # the token goes to curl on stdin (printf is built in): never in a process's arguments
            version="$(printf 'header = "PRIVATE-TOKEN: %s"\n' "$(cat "$CREDENTIALS/gitlab-root-token")" |
                curl -s -K - "http://$HOST/api/v4/version" | sed -n 's/.*"version":"\([^"]*\)".*/\1/p')"
        fi
        ok "GitLab answers at http://$HOST${version:+ (version $version)}"
    else
        bad "the local GitLab at http://$HOST (HTTP $code) — start it"
    fi
fi

if ss -ltnH 2>/dev/null | awk '{print $4}' | grep -q ":$SERVICE_PORT\$"; then
    if cluster_exists; then
        ok "port $SERVICE_PORT: the integration cluster's ingress"
    else
        bad "port $SERVICE_PORT free (the cluster's ingress needs it)"
    fi
else
    ok "port $SERVICE_PORT free"
fi

if [ "$missing" -eq 0 ]; then
    say "ready: sh tests/integration/setup.sh (or make test-integration)"
    exit 0
fi
say "not ready: $missing missing"
exit 1
