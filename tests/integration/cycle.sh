#!/bin/sh
# The whole integration level (test plan §9, `make test-integration`): setup.sh, the suite (run.sh), then
# teardown.sh — always, also when setup or a test failed. Run inside the WSL distro:
#
#   sh tests/integration/cycle.sh [pytest arguments]
#
# Exit 0 only when setup, every test and the teardown passed. Otherwise the first failure's exit code: setup's,
# the suite's, or 1 for a teardown that left something behind. While developing, run the three scripts by hand
# instead and keep the environment between runs.
set -u
here="$(dirname "$0")"

sh "$here/setup.sh"
status=$?
if [ $status -eq 0 ]; then
    sh "$here/run.sh" "$@"
    status=$?
fi
sh "$here/teardown.sh" || { [ $status -ne 0 ] || status=1; }
exit $status
