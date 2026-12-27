"""U-T3-PACK-01 to 12: the Claude Code pack and the ``ai-review agent-pack`` commands (design §4.14; T6)."""

import io
import json
from pathlib import Path

import pytest
import yaml

from ai_review import agent_packs, cli
from ai_review.agent_packs import Installation, PackError, load_manifest, render
from tests.unit.config.helpers import TEST_CLIENT_ID, local_defaults_data

SERVICE = "https://ai-review.example.com"
PORTS = (33419, 33420, 33421)
SKILL = ".claude/skills/ai-review/SKILL.md"
README = ".claude/skills/ai-review/README.md"
SETTINGS = ".claude/settings.json"
PERMISSIONS = (  # design §4.14, in the decided words; compared with the file's whitespace collapsed
    "This skill explicitly allows read-only git and calls to the AI Review Service. It does not limit your "
    "other tools: what else you may use — reading files, searching, shell commands, anything — follows the "
    "developer's own settings for you. Whatever you use, two rules always hold: the merge request's code "
    "never runs, and nothing is written to the repository."
)


@pytest.fixture
def defaults(tmp_path: Path) -> Path:
    path = tmp_path / "defaults.yaml"
    path.write_bytes(yaml.safe_dump(local_defaults_data()).encode())
    return path


def run(*args: str, environ: dict[str, str] | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["agent-pack", *args], environ=environ or {}, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def write(project: Path, defaults: Path, *extra: str) -> tuple[int, str, str]:
    return run(
        "write", "--agent", "claude-code", "--output", str(project), "--service-url", SERVICE,
        "--defaults", str(defaults), *extra,
    )  # fmt: skip


def files() -> dict[str, bytes]:
    manifest = load_manifest()
    agent = manifest.agent("claude-code")
    return render(manifest, agent, Installation(SERVICE, TEST_CLIENT_ID, PORTS), ["approval"])


def front_matter(text: str) -> dict[str, object]:
    assert text.startswith("---\n")
    found: dict[str, object] = yaml.safe_load(text.split("---\n", 2)[1])
    return found


# ── U-T3-PACK-01 and 02: list and write ──────────────────────────────────────


def test_u_t3_pack_01_list_names_every_agent_of_the_support_table_with_its_status() -> None:
    code, out, _ = run("list")
    lines = [line.split("\t") for line in out.splitlines()]
    assert code == 0 and len(lines) == 17  # design §4.14: 12 supported (Copilot is one pack), 5 not
    status = {line[0]: line[2] for line in lines}
    assert sum(s == "supported" for s in status.values()) == 12
    assert status["aider"] == status["continue"] == "not supported"
    claude = next(line for line in lines if line[0] == "claude-code")
    assert claude[3].startswith("writes .claude/skills/ai-review/SKILL.md")
    assert next(line for line in lines if line[0] == "openai-codex")[3].startswith("writes .agents/skills/")
    assert "(printed)" in next(line for line in lines if line[0] == "cline")[3]


def test_u_t3_pack_02_write_writes_the_pack_and_prints_what_it_wrote(tmp_path: Path, defaults: Path) -> None:
    code, out, err = write(tmp_path, defaults, "--approval")
    assert (code, err) == (0, "")
    assert out.splitlines() == [f"written: {p}" for p in (SKILL, README, ".mcp.json", SETTINGS)]
    for path, content in files().items():
        assert (tmp_path / path).read_bytes() == content
    record = json.loads((tmp_path / agent_packs.RECORD_PATH).read_bytes())
    assert set(record["files"]) == {SKILL, README, ".mcp.json", SETTINGS}


def test_u_t3_pack_02_the_approval_is_written_only_when_asked_for(tmp_path: Path, defaults: Path) -> None:
    assert write(tmp_path, defaults)[0] == 0
    assert not (tmp_path / SETTINGS).exists()


# ── U-T3-PACK-03 to 06: the files ────────────────────────────────────────────


def test_u_t3_pack_03_only_the_developer_starts_the_skill() -> None:
    header = front_matter(files()[SKILL].decode())
    assert header["name"] == "ai-review"
    assert header["disable-model-invocation"] is True
    description = str(header["description"])
    assert "only when the developer types /ai-review" in description
    assert "never for a general code review" in description
    assert files()[SKILL].decode().rstrip().endswith("$ARGUMENTS")


def test_u_t3_pack_04_the_mcp_file_names_the_service_and_holds_no_secret() -> None:
    data = json.loads(files()[".mcp.json"])
    assert data == {
        "mcpServers": {
            "ai-review": {
                "type": "http",
                "url": f"{SERVICE}/mcp",
                # Claude Code documents scopes as one space-separated string (code.claude.com/docs/en/mcp)
                "oauth": {"clientId": TEST_CLIENT_ID, "callbackPort": PORTS[0], "scopes": "read_user"},
            }
        }
    }


def test_u_t3_pack_05_the_approval_is_for_the_brief_only() -> None:
    allowed = json.loads(files()[SETTINGS])["permissions"]["allow"]
    assert allowed == ["mcp__ai-review__ai_review_brief"]
    assert not any("submit" in rule for rule in allowed)


def test_u_t3_pack_06_the_instruction_text() -> None:
    text = files()[SKILL].decode()
    assert PERMISSIONS in " ".join(text.split())
    assert "refuse and explain why" in text  # the developer does not steer the review
    assert "Secrets are a step of their own" in text and '"secret": true' in text
    assert "never by its name, a keyword or its shape alone" in text
    assert "Check the callback port first" in text and "port 33419" in text and "33420, 33421" in text
    assert "claude mcp add-json --scope local ai-review" in text
    assert (
        '-c core.hooksPath="<no-hooks folder>"' in text
        and "HUSKY=0" in text
        and "core.fsmonitor=false" in text
    )
    assert "GIT_LFS_SKIP_SMUDGE=1" in text and "--no-ext-diff --no-textconv" in text
    for status in ("401", "403", "404", "409", "426", "429", "503"):
        assert f"| `{status}`" in text, status
    assert "skill_version: 2" in text
    assert (
        "ai-review-rules.yaml" in text and "merge-base --is-ancestor" in text
    )  # the agent's, not the service's
    assert "{{" not in text


def test_t9_the_instructions_publish_by_default_and_answer_each_submit_status() -> None:
    text = files()[SKILL].decode()
    assert "**Publish by default.**" in text and "Do not ask the developer which output to use." in text
    assert (
        "Call `ai_review_submit` once" in text
        and "`fingerprint_hmac` (the brief's `fingerprint_signature`)" in text
    )
    for name in ("version-conflict", "head-moved", "mr-closed", "partly-applied"):
        assert f"(`{name}`)" in text, name
    for status in ("422", "502"):
        assert f"| `{status}`" in text, status
    assert "`publish: false`" in text and "local_reviews.publish: false" in text  # the file cases
    readme = files()[README].decode()
    assert "published to the merge request" in readme and "ai_review_submit" in readme


def test_u_t3_pack_06_every_pack_carries_the_same_instruction_text() -> None:
    """The text is written once (instructions.md); a pack only fills in its agent's values."""
    source = agent_packs._read("instructions.md")
    assert files()[SKILL].decode().count("## ") >= source.count("## ")
    for heading in [line for line in source.splitlines() if line.startswith("## ")]:
        assert heading in files()[SKILL].decode()


# ── U-T3-PACK-07 and 08: overwriting, several packs ──────────────────────────


def test_u_t3_pack_07_a_file_it_did_not_write_is_not_overwritten(tmp_path: Path, defaults: Path) -> None:
    (tmp_path / ".mcp.json").write_bytes(b'{"mcpServers": {"other": {}}}')
    code, out, err = write(tmp_path, defaults)
    assert (code, out) == (2, "")
    assert ".mcp.json: exists and it was not written by ai-review agent-pack" in err
    assert (tmp_path / ".mcp.json").read_bytes() == b'{"mcpServers": {"other": {}}}'
    assert not (tmp_path / SKILL).exists() and not (tmp_path / agent_packs.RECORD_PATH).exists()


def test_u_t3_pack_07_a_file_it_wrote_is_updated(tmp_path: Path, defaults: Path) -> None:
    assert write(tmp_path, defaults)[0] == 0
    code, out, _ = run(
        "write", "--agent", "claude-code", "--output", str(tmp_path), "--service-url", "https://other.example",
        "--defaults", str(defaults),
    )  # fmt: skip
    assert code == 0
    # the URL is in .mcp.json and the README, not in the skill
    assert out.splitlines() == [f"unchanged: {SKILL}", f"updated: {README}", "updated: .mcp.json"]
    assert "https://other.example/mcp" in (tmp_path / ".mcp.json").read_text()


def test_u_t3_pack_07_writing_the_same_again_changes_nothing(tmp_path: Path, defaults: Path) -> None:
    assert write(tmp_path, defaults)[0] == 0
    assert write(tmp_path, defaults)[1].splitlines() == [
        f"unchanged: {p}" for p in (SKILL, README, ".mcp.json")
    ]


def test_u_t3_pack_07_a_file_changed_since_is_not_overwritten(tmp_path: Path, defaults: Path) -> None:
    assert write(tmp_path, defaults)[0] == 0
    (tmp_path / ".mcp.json").write_bytes(b"{}")
    code, _, err = write(tmp_path, defaults)
    assert code == 2 and ".mcp.json: exists and it was changed since" in err
    assert (tmp_path / ".mcp.json").read_bytes() == b"{}"


def test_u_t3_pack_08_a_project_may_hold_several_packs(tmp_path: Path, defaults: Path) -> None:
    """A second pack adds its own files to the record; there is no warning (only one pack exists yet)."""
    (tmp_path / "AGENTS.md").write_bytes(b"other agent's files")
    code, _, err = write(tmp_path, defaults)
    assert (code, err) == (0, "")


# ── U-T3-PACK-09 and 10: callback addresses, the README ──────────────────────


def test_u_t3_pack_09_redirect_uris_for_claude_code(defaults: Path) -> None:
    code, out, _ = run("redirect-uris", "--agent", "claude-code", "--defaults", str(defaults))
    assert code == 0
    assert out.splitlines() == [
        *(f"http://localhost:{p}/callback" for p in PORTS),
        *(f"http://127.0.0.1:{p}/callback" for p in PORTS),
    ]


def test_u_t3_pack_09_redirect_uris_refuse_an_unsupported_agent(defaults: Path) -> None:
    code, _, err = run("redirect-uris", "--agent", "aider", "--defaults", str(defaults))
    assert code == 2 and "Aider is not supported: it has no MCP client" in err


def test_u_t3_pack_10_the_readme() -> None:
    text = files()[README].decode()
    assert "`%TEMP%\\claude\\`" in text and "/tmp/claude-<uid>/" in text  # the scratch folder
    assert "`/mcp`" in text and "claude mcp login ai-review" in text  # the sign-in
    assert "claude mcp add-json --scope local ai-review" in text and '"callbackPort":<spare port>' in text
    assert "33420, 33421" in text
    assert "The browser cannot reach GitLab" in text  # the network notes
    assert "/ai-review MR 123" in text


# ── U-T3-PACK-11 and 12: deterministic, and refusals ─────────────────────────


def test_u_t3_pack_11_rendering_is_deterministic_with_lf_line_endings() -> None:
    first, second = files(), files()
    assert first == second
    assert all(b"\r" not in content for content in first.values())
    assert all(content.endswith(b"\n") for content in first.values())


def test_the_rendered_files_parse_in_their_formats() -> None:
    for path, content in files().items():
        if path.endswith(".json"):
            json.loads(content)
        elif path.endswith(".md") and content.startswith(b"---\n"):
            front_matter(content.decode())


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--service-url", "http://ai-review.example.com"], "https:// address"),
        (["--service-url", "https://ai-review.example.com/mcp"], "the pack adds /mcp itself"),
        (["--service-url", "https://ai-review.example.com/?x=1"], "without a query"),
        (["--service-url", 'https://a.example/"x'], "without a query or quotes"),
    ],
)
def test_u_t3_pack_12_a_wrong_service_url_is_refused_and_nothing_is_written(
    tmp_path: Path, defaults: Path, args: list[str], message: str
) -> None:
    project = tmp_path / "project"
    code, _, err = run(
        "write", "--agent", "claude-code", "--output", str(project), "--defaults", str(defaults), *args
    )
    assert code == 2 and message in err
    assert not project.exists()


def test_u_t3_pack_12_without_a_service_url_it_is_a_usage_error(tmp_path: Path, defaults: Path) -> None:
    with pytest.raises(SystemExit) as stopped:
        run("write", "--agent", "claude-code", "--output", str(tmp_path), "--defaults", str(defaults))
    assert stopped.value.code == 2


def test_u_t3_pack_12_without_a_client_id_nothing_is_written(tmp_path: Path) -> None:
    data = local_defaults_data()
    data["local_reviews"]["mcp"]["gitlab_client_id"] = None
    path = tmp_path / "defaults.yaml"
    path.write_bytes(yaml.safe_dump(data).encode())
    code, _, err = write(tmp_path / "project", path)
    assert code == 1 and "gitlab_client_id" in err
    assert not (tmp_path / "project").exists()


def test_u_t3_pack_12_without_a_defaults_file_it_says_what_to_give(tmp_path: Path) -> None:
    code, _, err = run("write", "--agent", "claude-code", "--output", str(tmp_path), "--service-url", SERVICE)
    assert code == 2 and "give --defaults, or set AI_REVIEW_DEFAULTS_FILE" in err


def test_the_defaults_file_may_come_from_the_environment(tmp_path: Path, defaults: Path) -> None:
    code, _, _ = run(
        "write", "--agent", "claude-code", "--output", str(tmp_path / "p"), "--service-url", SERVICE,
        environ={"AI_REVIEW_DEFAULTS_FILE": str(defaults)},
    )  # fmt: skip
    assert code == 0


def test_a_tier2_defaults_file_is_refused(tmp_path: Path) -> None:
    from tests.unit.config.helpers import defaults_data

    path = tmp_path / "defaults.yaml"
    path.write_bytes(yaml.safe_dump(defaults_data()).encode())
    code, _, err = write(tmp_path / "project", path)
    assert code == 2 and "is not a Tier 3 installation" in err


def test_plain_http_is_accepted_only_with_the_test_switch(tmp_path: Path, defaults: Path) -> None:
    args = ["write", "--agent", "claude-code", "--output", str(tmp_path), "--defaults", str(defaults)]
    plain = ["--service-url", "http://ai-review-service:8080"]
    assert run(*args, *plain)[0] == 2
    assert run(*args, *plain, environ={"AI_REVIEW_ALLOW_PLAIN_HTTP": "1"})[0] == 0


@pytest.mark.parametrize(
    ("agent", "message"),
    [("aider", "is not supported"), ("nobody", "there is no agent")],
)
def test_an_agent_without_a_pack_is_refused(tmp_path: Path, defaults: Path, agent: str, message: str) -> None:
    code, _, err = run(
        "write",
        "--agent",
        agent,
        "--output",
        str(tmp_path),
        "--service-url",
        SERVICE,
        "--defaults",
        str(defaults),
    )
    assert code == 2 and message in err


def test_a_placeholder_without_a_value_is_an_error() -> None:
    with pytest.raises(PackError, match="no value for nothing_here"):
        agent_packs._fill("{{nothing_here}}", {}, "test")
