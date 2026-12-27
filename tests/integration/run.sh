#!/bin/sh
# Run the integration suite against the environment setup.sh built (test plan §5): pytest in a container of
# the dev image on the cluster's network. The working tree's tests are mounted, so a changed test runs without
# a rebuild; a changed product needs setup.sh again. The host's paths (IT_HOST_*) are for containers the tests
# start through the Docker socket (helm, I-FAIL-07).
#
#   sh tests/integration/run.sh [pytest arguments]
#
# Without a test path among the arguments the whole suite runs; with one (tests/...), only what it names.
set -u
. "$(dirname "$0")/lib.sh"
cluster_exists || fail "no cluster — run tests/integration/setup.sh first"
[ -f "$STATE/state.json" ] || fail "no GitLab state — run tests/integration/setup.sh first"
case " $* " in *" tests/"*) ;; *) set -- tests/integration "$@" ;; esac
docker run --rm -i --network "$NETWORK" --add-host "$LOCAL_SERVICE_HOST:$(host_address)" \
    -v "$STATE:/state:ro" -v /var/run/docker.sock:/var/run/docker.sock -v "$REPO/tests:/app/tests:ro" \
    -e IT_STATE=/state -e IT_HOST="$(host_address)" -e IT_GROUP="$GROUP" -e IT_SERVER="$SERVER" \
    -e IT_SERVICE_PORT="$SERVICE_PORT" -e IT_PRODUCT_IMAGE="$PRODUCT_IMAGE" \
    -e IT_NETWORK="$NETWORK" -e IT_HELM_IMAGE="$HELM_IMAGE" -e IT_HOST_REPO="$REPO" -e IT_HOST_STATE="$STATE" \
    "$DEV_IMAGE" python -m pytest -p no:cacheprovider "$@"
