"""U-T3-PACK-13 to 20: the packs of the other supported agents (tier-3 §11.2, §11.3; plan T11). The formats
were checked on 2026-12-22 in each agent's documentation and, for the open-source ones, in their code; the
files are checked here as the agents read them."""

import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from ai_review.agent_packs import (
    Installation,
    PackError,
    codex_callback_id,
    load_manifest,
    redirect_uris,
    render,
)
from tests.unit.agent_packs import test_agent_packs
from tests.unit.agent_packs.test_agent_packs import SERVICE, run
from tests.unit.config.helpers import TEST_CLIENT_ID

defaults = test_agent_packs.defaults  # the fixture: a Tier 3 defaults.yaml
PORTS = (33419, 33420, 33421)
MANIFEST = load_manifest()
SUPPORTED = [a.id for a in MANIFEST.agents if a.status == "supported"]
MCP_URL = SERVICE + "/mcp"


def pack(agent_id: str, *options: str) -> dict[str, str]:
    agent = MANIFEST.agent(agent_id)
    files = render(MANIFEST, agent, Installation(SERVICE, TEST_CLIENT_ID, PORTS), options)
    return {path: content.decode() for path, content in files.items()}


def front_matter(text: str) -> dict[str, Any]:
    assert text.startswith("---\n"), text[:40]
    found: dict[str, Any] = yaml.safe_load(text.split("---\n", 2)[1])
    return found


def instruction_file(agent_id: str) -> str:
    agent = MANIFEST.agent(agent_id)
    path = agent.files[0].path
    return pack(agent_id)[path]


# ── U-T3-PACK-13: every pack renders and parses in its agent's format ────────


def test_u_t3_pack_13_twelve_packs_every_supported_agent_has_one() -> None:
    assert len(SUPPORTED) == 12 and all(MANIFEST.agent(a).has_pack for a in SUPPORTED)


@pytest.mark.parametrize("agent_id", SUPPORTED)
def test_u_t3_pack_13_every_file_parses(agent_id: str) -> None:
    options = sorted(MANIFEST.agent(agent_id).offered_options)
    for files in (pack(agent_id), pack(agent_id, *options)):
        for path, text in files.items():
            if path.endswith(".json"):
                json.loads(text)
            elif path.endswith(".toml"):
                tomllib.loads(text)
            elif path.endswith(".yaml"):
                yaml.safe_load(text)
            elif text.startswith("---\n"):
                front_matter(text)
            assert "{{" not in text.replace("{{args}}", ""), path  # Gemini's own placeholder only
            assert "\r" not in text


@pytest.mark.parametrize("agent_id", SUPPORTED)
def test_every_pack_carries_the_instructions_and_the_installations_values(agent_id: str) -> None:
    files = pack(agent_id)
    assert "Get the brief" in instruction_file(agent_id)
    config = "".join(text for path, text in files.items() if not path.endswith(".md"))
    assert MCP_URL in config and TEST_CLIENT_ID in config


def test_no_dollar_word_in_the_instructions_a_command_would_take_for_an_argument() -> None:
    """Junie takes every ``$word`` of a command for a named argument the user must give; Devin, OpenCode and
    Kilo Code put arguments in for ``$1`` … ``$9``."""
    for agent_id in SUPPORTED:
        if agent_id == "openai-codex":  # starts with "$ai-review" and puts nothing in for "$" words
            continue
        text = instruction_file(agent_id)
        expected = {"junie": ["$prompt"], "devin": ["$ARGUMENTS"], "opencode": ["$ARGUMENTS"]}
        expected |= {"kilo-code": ["$ARGUMENTS"], "goose": ["$ARGUMENTS"], "claude-code": ["$ARGUMENTS"]}
        assert re.findall(r"\$[A-Za-z_0-9]+", text) == expected.get(agent_id, []), agent_id


# ── U-T3-PACK-14: only the developer starts it, wherever the agent allows ────


def test_u_t3_pack_14_only_the_developer_starts_it() -> None:
    for agent_id in ("copilot", "cursor"):
        assert front_matter(instruction_file(agent_id))["disable-model-invocation"] is True
    assert front_matter(instruction_file("devin"))["triggers"] == ["user"]
    codex = yaml.safe_load(pack("openai-codex")[".agents/skills/ai-review/agents/openai.yaml"])
    assert codex["policy"]["allow_implicit_invocation"] is False
    assert front_matter(instruction_file("kiro")) == {"inclusion": "manual"}  # a manual steering file
    commands = {  # custom commands and workflows: only typed by the developer
        "gemini-cli": ".gemini/commands/ai-review.toml",
        "junie": ".junie/commands/ai-review.md",
        "opencode": ".opencode/commands/ai-review.md",
        "kilo-code": ".kilo/commands/ai-review.md",
        "cline": ".cline/workflows/ai-review.md",
    }
    for agent_id, path in commands.items():
        assert path in pack(agent_id), agent_id
    goose = front_matter(
        instruction_file("goose")
    )  # Goose may start a skill itself: its description says not to
    assert "Runs only when the developer types /ai-review" in goose["description"]


@pytest.mark.parametrize(
    ("agent_id", "arguments"),
    [
        ("gemini-cli", "{{args}}"),
        ("junie", "$prompt"),
        ("opencode", "$ARGUMENTS"),
        ("kilo-code", "$ARGUMENTS"),
        ("devin", "$ARGUMENTS"),
        ("goose", "$ARGUMENTS"),
    ],
)
def test_the_developers_words_reach_the_instructions(agent_id: str, arguments: str) -> None:
    assert f"The developer asked for: {arguments}" in instruction_file(agent_id)


def test_cline_appends_the_developers_words_after_the_workflow() -> None:
    assert instruction_file("cline").endswith("The developer asked for:")  # "/ai-review MR 123" → … " MR 123"


def test_gemini_command_is_toml_with_a_literal_prompt() -> None:
    command = tomllib.loads(pack("gemini-cli")[".gemini/commands/ai-review.toml"])
    assert set(command) == {"description", "prompt"}
    assert command["prompt"].rstrip().endswith("The developer asked for: {{args}}")


def test_junie_takes_free_text() -> None:
    assert front_matter(instruction_file("junie"))["allowPromptArgument"] is True


def test_codex_is_started_with_a_dollar() -> None:
    assert "`$ai-review MR 123`" in instruction_file("openai-codex")


# ── U-T3-PACK-15: callback settings ──────────────────────────────────────────


def _server(agent_id: str, path: str) -> dict[str, Any]:
    server: dict[str, Any] = json.loads(pack(agent_id)[path])["mcpServers"]["ai-review"]
    return server


def test_u_t3_pack_15_callback_settings() -> None:
    gemini = _server("gemini-cli", ".gemini/settings.json")["oauth"]
    assert gemini["redirectUri"] == "http://127.0.0.1:${AI_REVIEW_OAUTH_PORT:-33419}/oauth/callback"
    assert gemini["enabled"] is True  # Gemini signs in by itself only then
    kiro = _server("kiro", ".kiro/settings/mcp.json")
    assert kiro["oauth"]["redirectUri"] == "http://127.0.0.1:33419/oauth/callback"
    junie = _server("junie", ".junie/mcp/mcp.json")
    assert junie == {"url": MCP_URL, "oauth": {"clientId": TEST_CLIENT_ID}}  # no callbackPort: its own range
    codex = tomllib.loads(pack("openai-codex")[".codex/config.toml"])["mcp_servers"]["ai-review"]
    assert codex == {"url": MCP_URL, "scopes": ["read_user"], "oauth": {"client_id": TEST_CLIENT_ID}}


# ── U-T3-PACK-16: Cline and Goose ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("agent_id", "settings", "written"),
    [
        ("cline", "~/.cline/data/settings/cline_mcp_settings.json", ".cline/workflows/ai-review.md"),
        ("goose", "~/.config/goose/config.yaml", ".goose/skills/ai-review/SKILL.md"),
    ],
)
def test_u_t3_pack_16_the_server_goes_into_the_developers_own_settings(
    tmp_path: Path, defaults: Path, agent_id: str, settings: str, written: str
) -> None:
    code, out, _ = run(
        "write", "--agent", agent_id, "--output", str(tmp_path), "--service-url", SERVICE, "--defaults",
        str(defaults),
    )  # fmt: skip
    assert code == 0
    assert (tmp_path / written).exists()
    assert not any(p.name in ("cline_mcp_settings.json", "config.yaml") for p in tmp_path.rglob("*"))
    assert f"add to {settings} (your own settings, not the project):" in out
    assert TEST_CLIENT_ID in out and MCP_URL in out


def test_cline_and_goose_entries() -> None:
    cline = _server("cline", "~/.cline/data/settings/cline_mcp_settings.json")
    assert cline == {"type": "streamableHttp", "url": MCP_URL, "oauthClient": {"clientId": TEST_CLIENT_ID}}
    goose = yaml.safe_load(pack("goose")["~/.config/goose/config.yaml"])["extensions"]["ai-review"]
    assert (goose["type"], goose["uri"], goose["client_id"], goose["scopes"]) == (
        "streamable_http", MCP_URL, TEST_CLIENT_ID, ["read_user"]
    )  # fmt: skip


# ── U-T3-PACK-17: fields particular to one agent ─────────────────────────────


def test_u_t3_pack_17_agent_specific_fields() -> None:
    kiro = _server("kiro", ".kiro/settings/mcp.json")
    assert kiro["oauthScopes"] == ["read_user"] and "oauthScopes" not in kiro["oauth"]  # in one place only
    opencode = json.loads(pack("opencode")["opencode.json"])["mcp"]["servers"]["ai-review"]
    assert opencode["codemode"] is False and opencode["oauth"] == {
        "client_id": TEST_CLIENT_ID,
        "scope": "read_user",
    }
    plain = _server("gemini-cli", ".gemini/settings.json")["oauth"]
    private = json.loads(pack("gemini-cli", "private-network")[".gemini/settings.json"])
    assert "allowPrivateNetwork" not in plain
    assert private["mcpServers"]["ai-review"]["oauth"]["allowPrivateNetwork"] is True
    devin = _server("devin", ".devin/mcp_config.json")
    assert (devin["transport"], devin["oauthClientId"], devin["oauthScopes"]) == (
        "http",
        TEST_CLIENT_ID,
        ["read_user"],
    )
    copilot = _server("copilot", ".mcp.json")
    assert copilot == {"type": "http", "url": MCP_URL, "tools": ["*"], "oauthClientId": TEST_CLIENT_ID}
    cursor = _server("cursor", ".cursor/mcp.json")
    assert cursor["auth"] == {"CLIENT_ID": TEST_CLIENT_ID, "scopes": ["read_user"]}


def test_the_approval_where_the_agent_has_one_is_for_the_brief_only() -> None:
    codex = tomllib.loads(pack("openai-codex", "approval")[".codex/config.toml"])["mcp_servers"]["ai-review"]
    assert codex["tools"] == {"ai_review_brief": {"approval_mode": "approve"}}
    assert (
        "tools" not in tomllib.loads(pack("openai-codex")[".codex/config.toml"])["mcp_servers"]["ai-review"]
    )
    assert _server_with("kiro", ".kiro/settings/mcp.json")["autoApprove"] == ["ai_review_brief"]
    kilo = json.loads(pack("kilo-code", "approval")["kilo.json"])
    assert kilo["permission"] == {"ai-review_ai_review_brief": "allow"}
    assert "permission" not in json.loads(pack("kilo-code")["kilo.json"])
    assert json.loads(pack("cursor", "approval")[".cursor/permissions.json"]) == {
        "mcpAllowlist": ["ai-review:ai_review_brief"]
    }
    assert ".cursor/permissions.json" not in pack("cursor")
    devin = json.loads(pack("devin", "approval")[".devin/config.json"])
    assert devin == {"permissions": {"allow": ["mcp__ai-review__ai_review_brief"]}}
    for agent_id in SUPPORTED:  # ai_review_submit is never approved in advance (tier-3 §11.1)
        files = pack(agent_id, *sorted(MANIFEST.agent(agent_id).offered_options))
        instructions = MANIFEST.agent(agent_id).files[0].path
        config = [
            t for p, t in files.items() if p.endswith((".json", ".toml", ".yaml")) and p != instructions
        ]
        assert not any("ai_review_submit" in t for t in config), agent_id


def _server_with(agent_id: str, path: str) -> dict[str, Any]:
    server: dict[str, Any] = json.loads(pack(agent_id, "approval")[path])["mcpServers"]["ai-review"]
    return server


@pytest.mark.parametrize(("agent_id", "option"), [("junie", "approval"), ("claude-code", "private-network")])
def test_an_option_the_agent_does_not_offer_is_refused(agent_id: str, option: str) -> None:
    with pytest.raises(PackError, match=f"has no --{option}"):
        pack(agent_id, option)


# ── U-T3-PACK-18: redirect-uris for all agents ───────────────────────────────


def test_codex_callback_id_matches_codexs_own_test_vector() -> None:
    assert codex_callback_id("https://example.com/mcp") == "w9gKTtkB7gWy"
    assert codex_callback_id("HTTPS://Example.COM:443/mcp") == "w9gKTtkB7gWy"  # normalised as Codex does


def test_u_t3_pack_18_redirect_uris_for_all_agents() -> None:
    found = redirect_uris(MANIFEST, [], PORTS, SERVICE)
    junie = [f"http://localhost:{p}/callback" for p in range(62345, 62365)]
    expected = [
        *(f"http://localhost:{p}/callback" for p in PORTS),
        *(f"http://127.0.0.1:{p}/callback" for p in PORTS),
        f"http://127.0.0.1/callback/{codex_callback_id(MCP_URL)}",
        "http://127.0.0.1/callback",
        "http://127.0.0.1/",
        "https://vscode.dev/redirect",
        "https://insiders.vscode.dev/redirect",
        "http://localhost:8787/callback",
        "http://127.0.0.1/oauth/callback",
        "http://localhost:8765/callback",
        *junie,
        "http://127.0.0.1/mcp/oauth/callback",
        "http://127.0.0.1/oauth_callback",
    ]
    assert found == expected
    assert len(junie) == 20 and len(found) == len(set(found))


def test_codexs_address_needs_the_service_url(defaults: Path) -> None:
    with pytest.raises(PackError, match="give --service-url"):
        redirect_uris(MANIFEST, ["openai-codex"], PORTS)
    code, _, err = run("redirect-uris", "--defaults", str(defaults))
    assert code == 2 and "give --service-url" in err
    code, out, _ = run(
        "redirect-uris", "--agent", "openai-codex", "--defaults", str(defaults), "--service-url", SERVICE
    )
    assert code == 0 and out.splitlines()[0] == f"http://127.0.0.1/callback/{codex_callback_id(MCP_URL)}"


# ── U-T3-PACK-19 and 20 ──────────────────────────────────────────────────────


@pytest.mark.parametrize("agent_id", [a.id for a in MANIFEST.agents if a.status != "supported"])
def test_u_t3_pack_19_not_supported_agents_are_refused_with_the_reason(
    tmp_path: Path, defaults: Path, agent_id: str
) -> None:
    code, _, err = run(
        "write", "--agent", agent_id, "--output", str(tmp_path), "--service-url", SERVICE, "--defaults",
        str(defaults),
    )  # fmt: skip
    assert code == 2 and "is not supported:" in err and MANIFEST.agent(agent_id).note in err


@pytest.mark.parametrize("agent_id", SUPPORTED)
def test_u_t3_pack_20_every_readme_names_the_start_the_sign_in_and_the_scratch_folder(agent_id: str) -> None:
    agent = MANIFEST.agent(agent_id)
    readme = pack(agent_id)[agent.values["readme"]]
    assert f"{agent.values['start']} MR 123" in readme
    if agent_id != "claude-code":  # its README is its own (plan T6, U-T3-PACK-10)
        assert agent.values["sign_in"] in readme and agent.values["scratch"] in readme
    assert f"`{agent.values['readme']}`" in instruction_file(agent_id)


# ── several packs in one project ─────────────────────────────────────────────


def test_two_packs_that_need_other_content_in_one_file_are_refused(tmp_path: Path, defaults: Path) -> None:
    common = ["--output", str(tmp_path), "--service-url", SERVICE, "--defaults", str(defaults)]
    assert run("write", "--agent", "claude-code", *common)[0] == 0
    claude_mcp = (tmp_path / ".mcp.json").read_bytes()
    code, _, err = run("write", "--agent", "copilot", *common)
    assert code == 2 and ".mcp.json: the claude-code pack needs other content in the same file" in err
    assert (tmp_path / ".mcp.json").read_bytes() == claude_mcp and not (tmp_path / ".github").exists()


def test_packs_with_distinct_files_live_side_by_side(tmp_path: Path, defaults: Path) -> None:
    common = ["--output", str(tmp_path), "--service-url", SERVICE, "--defaults", str(defaults)]
    for agent_id in ("claude-code", "openai-codex", "opencode", "kilo-code", "gemini-cli", "junie", "goose"):
        assert run("write", "--agent", agent_id, *common)[0] == 0, agent_id
    record = json.loads((tmp_path / ".ai-review/agent-packs.json").read_bytes())
    assert record["agents"]["opencode.json"] == "opencode" and record["agents"][".mcp.json"] == "claude-code"


def test_a_record_written_before_agents_were_kept_still_reads(tmp_path: Path, defaults: Path) -> None:
    common = ["--output", str(tmp_path), "--service-url", SERVICE, "--defaults", str(defaults)]
    assert run("write", "--agent", "claude-code", *common)[0] == 0
    path = tmp_path / ".ai-review/agent-packs.json"
    record = json.loads(path.read_bytes())
    del record["agents"]
    path.write_bytes(json.dumps(record).encode())
    code, out, _ = run("write", "--agent", "claude-code", *common)
    assert code == 0 and "unchanged: .mcp.json" in out
