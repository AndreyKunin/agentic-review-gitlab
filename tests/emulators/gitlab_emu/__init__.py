"""gitlab-emu: a GitLab emulator for functional tests (test plan §2.3).

The REST subset the reviewer's GitLab client uses, with response shapes taken from GitLab 19.6 recordings;
git over HTTP through ``git http-backend``; CI ID tokens signed with RS256 and a JWKS; a webhook sender; and
test-only APIs to set up data, inspect state and inject faults. Like GitLab, a bulk publish leaves a draft it
cannot place on a diff line behind and still answers 204.
"""
