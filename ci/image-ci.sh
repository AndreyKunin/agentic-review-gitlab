#!/bin/sh
# The product image, built and scanned in CI without a Docker daemon (make image-ci).
#
#   sh ci/image-ci.sh IMAGE TRIVY_IMAGE      e.g. ai-review:1a2b3c4d aquasec/trivy:0.77.0
#
# Runs in the moby/buildkit image (BuildKit, no daemon). Writes image.tar (the image, Docker format) and
# trivy-report.json; fails on any HIGH or CRITICAL vulnerability that has a fix, after printing them.
# - A Docker daemon started in a job on a host-network runner manages the host's own interfaces (it removed
#   docker0 when tried, 2026-12-03); BuildKit with --oci-worker-net=host (BUILDKITD_FLAGS) creates none.
# - Trivy comes from its pinned image, copied out by BuildKit itself: no download script.
set -eu

if [ $# -ne 2 ]; then
    echo "usage: sh ci/image-ci.sh IMAGE TRIVY_IMAGE" >&2
    exit 2
fi
image=$1
trivy_image=$2

mkdir -p .tools
printf 'FROM scratch\nCOPY --from=%s /usr/local/bin/trivy /trivy\n' "$trivy_image" > .tools/Dockerfile
buildctl-daemonless.sh build --frontend dockerfile.v0 --local context=.tools --local dockerfile=.tools \
    --output type=local,dest=.tools
buildctl-daemonless.sh build --frontend dockerfile.v0 --local context=. --local dockerfile=. \
    --opt target=runtime --output "type=docker,name=$image,dest=image.tar"
.tools/trivy image --quiet --cache-dir .trivy --input image.tar --severity HIGH,CRITICAL --ignore-unfixed \
    --exit-code 1 --format json --output trivy-report.json \
|| { .tools/trivy convert --format table trivy-report.json; exit 1; }
