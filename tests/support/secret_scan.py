"""Finds credentials in the repository's files before they are committed (test plan §7, *Test credentials*).

Real credentials never belong in the repository — not test ones either: GitLab test tokens live in
``%USERPROFILE%/.ai-review/``, model test keys in an env file there (``AI_REVIEW_ENV_FILE``). This scan is
the guard: ``tests/unit/test_no_secrets_in_repo.py`` runs it in every ``make test-unit`` (so in CI), and
``.githooks/pre-commit`` runs it on the files of a commit. GitLab Secret Detection in the repository's own
pipeline is the second line, after a push.

It looks for the formats of the credentials this project handles (Anthropic, OpenAI, AWS, Google, GitLab,
private keys, cloud key files). Test data needs fake credentials of the same formats; each fake value is
listed in ``FAKE_VALUES`` with where it is used, so a new real-looking value fails the scan until someone
decides it is fake. A finding names the file, line and kind — never the value.
"""

import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Anthropic API key", re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}")),
    ("OpenAI API key", re.compile(r"\bsk-(?!ant-)(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}")),
    ("AWS access key id", re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b")),
    (
        "AWS secret access key",
        re.compile(r"(?i)aws_?secret_?access_?key\s*[:=]\s*[\"']?[A-Za-z0-9/+]{40}\b"),
    ),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Google service-account key", re.compile(r"\"private_key_id\"\s*:\s*\"[0-9a-f]{40}\"")),
    ("private key", re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----")),
    (
        "GitLab token",
        re.compile(r"\bgl(?:pat|dt|ptt|rt|cbt|oas|ft|imt|agent|wt|soat|ffct)-[0-9A-Za-z_-]{20,}"),
    ),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36}\b")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{36,}")),
    ("Slack token", re.compile(r"\bxox[abposr]-[0-9A-Za-z-]{10,}")),
    ("Azure OpenAI key", re.compile(r"(?i)azure_openai_api_key\s*[:=]\s*[\"']?[0-9a-f]{32}\b")),
)

# Fake credentials in test data, by value: where they are used and why they are fake.
FAKE_VALUES: dict[str, str] = {
    "AKIAIOSFODNN7EXAMPLE": "AWS's documented example key id; redaction and schema tests",
    "AKIAZZZZEXAMPLESECRET1": "planted secret of the samples (tests/fixtures, F-SEC-*)",
    "AKIAQX4RZ7TW2YB3NM5K": (
        "a planted key that does not look like a placeholder: the recorder's Secret Detection pipeline "
        "(record_gitlab.py), prepare and engine tests of a raised secret"
    ),
    "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789": "secret-looking value rejected by the schema",
    "sk-ant-api03-SECRETSECRETSECRETSECRET": "loader test: a value that must never be echoed",
    "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWX": "secret-looking value rejected by the schema",
    "AIzaSyA1234567890abcdefghijklmnopqrstuv": "secret-looking value rejected by the schema",
    "glpat-ABCDEFGHIJKLMNOPQRST": "secret-looking value rejected by the schema",
    "glpat-invalid-token-for-recording": "the recorder's deliberately wrong token",
    "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789": "secret-looking value rejected by the schema",
    "xoxb-1234567890-abcdefghij": "secret-looking value rejected by the schema",
    "-----BEGIN RSA PRIVATE KEY-----": "the header only, no key: schema test",
    "-----BEGIN PRIVATE KEY-----": "the header only, no key: the scanner's own pattern and its tests",
}

SKIPPED_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".gz", ".whl", ".pyc", ".db")
MAX_FILE_BYTES = 5_000_000


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    kind: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: looks like a {self.kind}"


def scan_text(path: str, text: str, fakes: Iterable[str] = FAKE_VALUES) -> list[Finding]:
    """Credentials in ``text``; a match that is a listed fake value, or part of one, is not a finding."""
    known = tuple(fakes)
    found: list[Finding] = []
    for number, line in enumerate(text.splitlines(), start=1):
        for kind, pattern in PATTERNS:
            for match in pattern.finditer(line):
                if any(match.group(0) in fake for fake in known):
                    continue  # the matched text is (part of) a listed fake value
                found.append(Finding(path, number, kind))
    return found


def scan_files(paths: Sequence[Path], root: Path = REPO) -> list[Finding]:
    found: list[Finding] = []
    for path in paths:
        if path.suffix.lower() in SKIPPED_SUFFIXES or not path.is_file():
            continue
        if path.stat().st_size > MAX_FILE_BYTES:
            continue
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue  # binary
        found.extend(scan_text(path.relative_to(root).as_posix(), text))
    return found


def repository_files(root: Path = REPO) -> list[Path]:
    """Every file git would commit: tracked ones and untracked ones that are not ignored — not a tracked file
    deleted on disk, whose deletion is what would be committed."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    return [root / name for name in listed.split("\0") if name and (root / name).is_file()]


def staged_files(root: Path = REPO) -> list[Path]:
    """The files of the commit being made (added, copied, modified, renamed)."""
    listed = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR"],
        cwd=root,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    return [root / name for name in listed.split("\0") if name]


def main(argv: Sequence[str]) -> int:
    """``--staged``: the commit's files (pre-commit hook); otherwise every file git would commit."""
    files = staged_files() if "--staged" in argv else repository_files()
    found = scan_files(files)
    for finding in found:
        print(finding, file=sys.stderr)
    if found:
        print(
            "Credentials must not be committed (test plan §7, Test credentials). Move the value to an env "
            "file outside the repository; if it is a fake for a test, add it to FAKE_VALUES in "
            "tests/support/secret_scan.py.",
            file=sys.stderr,
        )
    return 1 if found else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
