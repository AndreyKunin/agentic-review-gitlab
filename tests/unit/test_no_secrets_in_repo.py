"""No credential in the repository (test plan §7, *Test credentials*): the scan of every file git would
commit, and the scan itself — each kind of credential is found, listed fakes are not, values never shown."""

import subprocess
from pathlib import Path

import pytest

from tests.support.secret_scan import (
    FAKE_VALUES,
    REPO,
    main,
    repository_files,
    scan_files,
    scan_text,
    staged_files,
)

# real-looking values, built here so this file holds none of them literally
REAL_LOOKING = {
    "Anthropic API key": "sk-ant-api03-" + "Q7x" * 12,
    "OpenAI API key": "sk-proj-" + "Zr4" * 10,
    "AWS access key id": "AKIA" + "Q2W3E4R5T6Y7U2I3",
    "AWS secret access key": "aws_secret_access_key = "
    + "wJalrXUtnFEMI/K7MDENG/"
    + "bPxRfiCYzEXAMPLEKEY"[:18],
    "Google API key": "AIza" + "Sy" + "B" * 33,
    "Google service-account key": '"private_key_id": "' + "0a1b2c3d4e" * 4 + '"',
    "private key": "-----BEGIN " + "EC PRIVATE KEY-----",
    "GitLab token": "glpat-" + "x9Y8z7W6v5U4t3S2r1Q0",
    "GitHub token": "ghp_" + "A1b2C3d4E5" * 3 + "F6g7H8",
    "GitHub fine-grained token": "github_pat_" + "11ABCDEFG0" * 2 + "ab" + "_" + "Zq3" * 19 + "Zq",
    "Slack token": "xoxb-" + "1234567890-abcdefghijk",
    "Azure OpenAI key": "AZURE_OPENAI_API_KEY=" + "0123456789abcdef" * 2,
}


def test_the_repository_holds_no_credential() -> None:
    """Every file git would commit — tracked, and untracked but not ignored."""
    found = scan_files(repository_files())
    assert found == [], "\n".join(str(f) for f in found)


def test_the_shipped_code_holds_no_credential_shape_not_even_a_listed_fake() -> None:
    """Everything under ai_review/ goes into the reviewer image, whose scan (Trivy, ``make image-scan``) knows
    no list of fakes: a docstring quoting ``glpat-ABCD…`` as an example failed it (2026-12-09)."""
    shipped = [p for p in repository_files() if p.relative_to(REPO).parts[0] == "ai_review"]
    found = [
        f
        for p in shipped
        if p.suffix == ".py"
        for f in scan_text(str(p.relative_to(REPO)), p.read_text(encoding="utf-8"), fakes=())
    ]
    assert found == [], "\n".join(str(f) for f in found)


@pytest.mark.parametrize(("kind", "value"), REAL_LOOKING.items(), ids=list(REAL_LOOKING))
def test_each_kind_of_credential_is_found_and_never_shown(kind: str, value: str) -> None:
    (finding,) = scan_text("config/x.env", f"# a line\nKEY={value}\n")
    assert (finding.path, finding.line, finding.kind) == ("config/x.env", 2, kind)
    assert value not in str(finding) and value[-8:] not in str(finding)


@pytest.mark.parametrize("fake", FAKE_VALUES)
def test_a_listed_fake_value_is_not_a_finding(fake: str) -> None:
    assert scan_text("tests/x.py", f'VALUE = "{fake}"\n') == []


def test_a_real_value_next_to_a_fake_one_is_still_found() -> None:
    text = 'fake = "AKIAIOSFODNN7EXAMPLE"; real = "' + REAL_LOOKING["AWS access key id"] + '"\n'
    assert [f.kind for f in scan_text("a.py", text)] == ["AWS access key id"]


def test_every_listed_fake_is_still_used() -> None:
    """A fake no test uses any more leaves the list, so the list cannot hide a real value by habit."""
    text = "\n".join(
        p.read_bytes().decode("utf-8", "replace")
        for p in repository_files()
        if p.suffix in (".py", ".json", ".yaml", ".yml", ".md") and p.name != "secret_scan.py"
    )
    unused = [fake for fake in FAKE_VALUES if fake not in text and "PRIVATE KEY" not in fake]
    assert unused == []


# ── which files: what git would commit ───────────────────────────────────────


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_bytes(b".env.local\n")
    return tmp_path


def test_untracked_files_count_and_ignored_ones_do_not(repo: Path) -> None:
    (repo / "notes.txt").write_bytes(REAL_LOOKING["Anthropic API key"].encode())
    (repo / ".env.local").write_bytes(REAL_LOOKING["GitLab token"].encode())  # ignored: may hold secrets
    found = scan_files(repository_files(repo), root=repo)
    assert [(f.path, f.kind) for f in found] == [("notes.txt", "Anthropic API key")]


def test_a_tracked_file_deleted_on_disk_is_not_listed(repo: Path) -> None:
    """A red test found the scan reading a file deleted but not yet committed (plan R6 removed modules)."""
    (repo / "gone.py").write_bytes(b"x = 1\n")
    (repo / "kept.py").write_bytes(b"y = 2\n")
    _git(repo, "add", "gone.py", "kept.py")
    (repo / "gone.py").unlink()
    assert sorted(p.name for p in repository_files(repo)) == [".gitignore", "kept.py"]


def test_the_hook_scans_the_files_of_the_commit(repo: Path) -> None:
    (repo / "staged.py").write_bytes(f'KEY = "{REAL_LOOKING["OpenAI API key"]}"\n'.encode())
    (repo / "unstaged.py").write_bytes(f'KEY = "{REAL_LOOKING["Google API key"]}"\n'.encode())
    _git(repo, "add", "staged.py")
    found = scan_files(staged_files(repo), root=repo)
    assert [(f.path, f.kind) for f in found] == [("staged.py", "OpenAI API key")]


def test_binary_and_unreadable_files_are_skipped(repo: Path) -> None:
    (repo / "image.png").write_bytes(REAL_LOOKING["GitLab token"].encode())
    (repo / "data.bin").write_bytes(b"\xff\xfe" + REAL_LOOKING["GitLab token"].encode())
    assert scan_files(repository_files(repo), root=repo) == []


def test_the_command_fails_and_says_what_to_do(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.support import secret_scan

    monkeypatch.setattr(secret_scan, "repository_files", lambda: [REPO / "pyproject.toml"])
    assert main([]) == 0
    monkeypatch.setattr(
        secret_scan, "scan_files", lambda files: [secret_scan.Finding("x.env", 3, "GitLab token")]
    )
    assert main(["--staged"]) == 1
    err = capsys.readouterr().err
    assert "x.env:3: looks like a GitLab token" in err and "outside the repository" in err


# ── the safety net: secret-shaped files are ignored, by git and by docker build ──

SECRET_FILES = [
    ".env",
    ".env.local",
    ".env.live",
    "tests/live/.env.bedrock",
    "keys/server.pem",
    "deploy/tls.key",
    "certs/client.p12",
    "gcp/my-project-service-account.json",
    "gcp/ci_service_account_key.json",
    "application_default_credentials.json",
    "nested/credentials.json",
    ".aws/credentials",
    ".gcloud/legacy_credentials/x/adc.json",
    ".secrets/anthropic.txt",
]


@pytest.mark.parametrize("path", SECRET_FILES)
def test_secret_shaped_files_are_ignored_by_git(path: str) -> None:
    ignored = subprocess.run(["git", "check-ignore", "--no-index", "-q", path], cwd=REPO)
    assert ignored.returncode == 0, f"{path} would be committed"


def test_an_example_env_file_may_be_committed() -> None:
    kept = subprocess.run(["git", "check-ignore", "--no-index", "-q", ".env.example"], cwd=REPO)
    assert kept.returncode == 1


def test_docker_build_leaves_out_the_same_files() -> None:
    """The image must not take in what git leaves out: .dockerignore has the same secret patterns."""

    def secret_block(name: str) -> list[str]:
        text = (REPO / name).read_bytes().decode()
        block = text[text.index("# Secrets") :].split("\n\n")[0]
        return [line for line in block.splitlines() if line and not line.startswith("#")]

    assert secret_block(".gitignore") == secret_block(".dockerignore")
