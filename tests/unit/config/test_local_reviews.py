"""U-T3-CFG: the settings of a Tier 3 installation (design §2.1, §9.1; plan T0).

A Tier 3 installation has ``local_reviews`` and no model; it is told apart from a Tier 1 or Tier 2 one by that
section alone. Errors name file, line and field, never a value.
"""

import copy
import io
from pathlib import Path
from typing import Any

import pytest

from ai_review import cli
from ai_review.adapters.config.env import EnvironmentInvalid, Role, load_environment
from ai_review.adapters.config.loader import (
    ConfigError,
    ConfigInvalid,
    builtin_defaults,
    builtin_local_defaults,
    parse_text,
)
from ai_review.adapters.config.schema import (
    DefaultsFile,
    LocalDefaultsFile,
    validate_installation,
    validate_project,
)
from ai_review.adapters.config.template import local_installation_file
from ai_review.adapters.secrets.registry import secret_names
from tests.unit.config.helpers import (
    DELETE,
    TEST_CLIENT_ID,
    changed,
    defaults_data,
    local_defaults_data,
    to_doc,
)

KEY = "k" * 32  # AI_REVIEW_SIGNING_KEY: at least 32 characters


def _errors(data: dict[str, Any]) -> tuple[ConfigError, ...]:
    with pytest.raises(ConfigInvalid) as caught:
        validate_installation(to_doc(data))
    return caught.value.errors


def _only(errors: tuple[ConfigError, ...]) -> ConfigError:
    assert len(errors) == 1, [str(e) for e in errors]
    return errors[0]


def _local(data: dict[str, Any]) -> LocalDefaultsFile:
    installation = validate_installation(to_doc(data))
    assert isinstance(installation, LocalDefaultsFile)
    return installation


# ── U-T3-CFG-01: a Tier 3 file loads ─────────────────────────────────────────


def test_a_tier3_file_without_a_model_loads_with_the_templates_values() -> None:
    local = _local(local_defaults_data()).local_reviews
    assert (local.min_access_level, local.lease_timeout_seconds, local.per_person_per_hour) == (30, 30, 10)
    assert (local.mcp.gitlab_client_id, local.mcp.gitlab_public_url, local.mcp.min_skill_version) == (
        TEST_CLIENT_ID,
        None,
        2,  # 2026-12-25: findings carry "secret"; older packs must update
    )
    assert local.mcp.callback_ports == (33419, 33420, 33421)


@pytest.mark.parametrize(
    "path",
    [
        ("local_reviews", "min_access_level"),
        ("local_reviews", "lease_timeout_seconds"),
        ("local_reviews", "per_person_per_hour"),
        ("local_reviews", "mcp", "min_skill_version"),
        ("local_reviews", "mcp", "callback_ports"),
    ],
)
def test_every_tier3_setting_is_required_no_value_is_in_the_code(path: tuple[str, ...]) -> None:
    """As in Tiers 1 and 2 (user decision 2026-12-21): the values are in defaults.yaml, never in the code."""
    error = _only(_errors(changed(local_defaults_data(), path, DELETE)))
    assert (error.field, error.message) == (".".join(path), "is required")


def test_callback_ports_keep_their_order_the_first_is_the_main_port() -> None:
    data = changed(local_defaults_data(), ("local_reviews", "mcp", "callback_ports"), [40001, 40000])
    assert _local(data).local_reviews.mcp.callback_ports == (40001, 40000)


def test_a_tier2_file_still_loads_as_a_tier2_installation() -> None:
    assert isinstance(validate_installation(to_doc(defaults_data())), DefaultsFile)


def test_the_builtin_tier3_template_needs_only_the_client_id() -> None:
    template = builtin_local_defaults()
    assert template.data["local_reviews"]["mcp"]["gitlab_client_id"] is None
    assert _only(_errors(template.data)).field == "local_reviews.mcp.gitlab_client_id"
    written = parse_text(local_installation_file(TEST_CLIENT_ID).encode(), "defaults.yaml")
    assert isinstance(validate_installation(written), LocalDefaultsFile)


def test_the_tier3_template_shares_the_tier2_templates_common_settings() -> None:
    """The two templates may not drift apart: what both installations read is the same."""
    tier2, tier3 = builtin_defaults().data, builtin_local_defaults().data
    for section in ("network", "projects", "ignore", "secrets"):
        assert tier3[section] == tier2[section], section
    assert tier3["review"] == {k: tier2["review"][k] for k in ("severity_threshold", "focus")}


def test_the_tier3_template_holds_only_what_tier3_reads() -> None:
    """Defect 2026-12-25: the Tier 3 template carried Tier 2's review limits and retention, which Tier 3
    never reads (the brief carries enabled_by_default, ignore, focus and severity_threshold; the service keeps
    no review records)."""
    tier3 = builtin_local_defaults().data
    assert set(tier3) == {"version", "local_reviews", "network", "projects", "review", "ignore", "secrets"}
    assert set(tier3["review"]) == {"severity_threshold", "focus"}


TIER2_REVIEW_KEYS = ("max_inline_comments", "max_turns", "max_file_diff_lines", "max_review_diff_tokens",
                     "investigations", "verify", "scope", "questions")  # fmt: skip


@pytest.mark.parametrize("key", TIER2_REVIEW_KEYS)
def test_a_tier2_review_setting_in_a_tier3_file_is_refused_by_name(key: str) -> None:
    data = changed(local_defaults_data(), ("review", key), copy.deepcopy(defaults_data()["review"][key]))
    error = _only(_errors(data))
    assert (error.field, error.message) == (
        f"review.{key}",
        "does not apply to a Tier 3 installation (local_reviews)",
    )


def test_a_tier2_only_section_in_a_tier3_file_is_refused() -> None:
    for section in (
        "budget",
        "concurrency",
        "review_process",
        "triggers",
        "gate",
        "retention",
    ):  # design §3.5
        data = {**local_defaults_data(), section: copy.deepcopy(defaults_data()[section])}
        error = _only(_errors(data))
        assert error.field == section
        assert error.message == "does not apply to a Tier 3 installation (local_reviews)"


# ── U-T3-CFG-02 and 03: one of model and local_reviews ───────────────────────


def test_model_and_local_reviews_together_are_refused() -> None:
    data = {**local_defaults_data(), "model": defaults_data()["model"]}
    error = next(e for e in _errors(data) if e.field == "model")
    assert "local_reviews" in error.message and "model" in error.field
    assert error.line is not None


def test_neither_model_nor_local_reviews_is_refused_naming_both() -> None:
    error = _only(_errors(changed(defaults_data(), ("model",), DELETE)))
    assert error.field == "model"
    assert "is required" in error.message and "local_reviews" in error.message


# ── U-T3-CFG-04: the variables follow the tier ───────────────────────────────

TIER3_ENVIRON = {
    "GITLAB_URL": "https://gitlab.example",
    "GITLAB_API_TOKEN": "t",
    "AI_REVIEW_SIGNING_KEY": KEY,
    "AI_REVIEW_DEFAULTS_FILE": "/opt/ai-review/defaults.yaml",
}


def test_a_tier3_service_needs_the_signing_key_and_not_the_webhook_secret_or_a_model() -> None:
    env = load_environment(TIER3_ENVIRON, Role.LOCAL_SERVE)
    assert env.secret("AI_REVIEW_SIGNING_KEY") is not None and env.secret("GITLAB_WEBHOOK_SECRET") is None


def test_a_tier3_service_without_its_signing_key_names_it() -> None:
    environ = {k: v for k, v in TIER3_ENVIRON.items() if k != "AI_REVIEW_SIGNING_KEY"}
    with pytest.raises(EnvironmentInvalid) as caught:
        load_environment(environ, Role.LOCAL_SERVE)
    assert [str(e) for e in caught.value.errors] == ["AI_REVIEW_SIGNING_KEY is not set"]


def test_a_short_signing_key_is_refused_without_its_value() -> None:
    with pytest.raises(EnvironmentInvalid) as caught:
        load_environment({**TIER3_ENVIRON, "AI_REVIEW_SIGNING_KEY": "short-key"}, Role.LOCAL_SERVE)
    (error,) = caught.value.errors
    assert str(error) == "AI_REVIEW_SIGNING_KEY must be at least 32 characters"


def test_a_tier2_service_does_not_need_the_signing_key() -> None:
    environ = {**TIER3_ENVIRON, "GITLAB_WEBHOOK_SECRET": "hook"}
    del environ["AI_REVIEW_SIGNING_KEY"]
    assert load_environment(environ, Role.SERVE).secret("AI_REVIEW_SIGNING_KEY") is None


def test_the_tier3_services_secrets_are_the_bot_token_and_the_signing_key() -> None:
    assert secret_names(_local(local_defaults_data())) == (("GITLAB_API_TOKEN", "AI_REVIEW_SIGNING_KEY"), ())


# ── U-T3-CFG-05: the client id ───────────────────────────────────────────────


def test_the_client_id_is_required() -> None:
    for value in (DELETE, None, ""):
        error = _only(
            _errors(changed(local_defaults_data(), ("local_reviews", "mcp", "gitlab_client_id"), value))
        )
        assert error.field == "local_reviews.mcp.gitlab_client_id"


def test_the_client_id_is_public_and_not_taken_for_a_secret() -> None:
    """GitLab's client ids are 64 hexadecimal characters, which the secret check would otherwise refuse."""
    assert _local(local_defaults_data()).local_reviews.mcp.gitlab_client_id == TEST_CLIENT_ID


def test_a_secret_looking_value_elsewhere_in_a_tier3_file_is_still_refused_without_its_value() -> None:
    data = changed(local_defaults_data(), ("local_reviews", "mcp", "gitlab_public_url"), TEST_CLIENT_ID)
    messages = [e.message for e in _errors(data)]
    assert any("looks like a secret" in m for m in messages)
    assert all(TEST_CLIENT_ID not in m for m in messages)


# ── U-T3-CFG-06 and 07: callback ports and the public URL ────────────────────


@pytest.mark.parametrize(
    ("ports", "message"),
    [
        ([], "must have at least 1 port"),
        ([70000], "must be a port from 1024 to 65535"),
        ([80], "must be a port from 1024 to 65535"),
        ([33419, 33419], "must not repeat a port"),
        ("33419", "must be a list"),
    ],
)
def test_callback_ports_are_checked(ports: object, message: str) -> None:
    error = _only(_errors(changed(local_defaults_data(), ("local_reviews", "mcp", "callback_ports"), ports)))
    assert error.field.startswith("local_reviews.mcp.callback_ports") and message in error.message


@pytest.mark.parametrize("url", ["gitlab.example", "ftp://gitlab.example", "https://gitlab.example/gitlab"])
def test_the_public_url_must_be_an_http_address_without_a_path(url: str) -> None:
    error = _only(_errors(changed(local_defaults_data(), ("local_reviews", "mcp", "gitlab_public_url"), url)))
    assert error.field == "local_reviews.mcp.gitlab_public_url"


def test_the_public_url_may_be_given() -> None:
    data = changed(
        local_defaults_data(), ("local_reviews", "mcp", "gitlab_public_url"), "https://gitlab.example"
    )
    assert _local(data).local_reviews.mcp.gitlab_public_url == "https://gitlab.example"


@pytest.mark.parametrize(
    ("key", "value"),
    [("min_access_level", 20), ("lease_timeout_seconds", 0), ("per_person_per_hour", 0), ("unknown", 1)],
)
def test_wrong_local_review_settings_are_refused(key: str, value: object) -> None:
    error = _only(_errors(changed(local_defaults_data(), ("local_reviews", key), value)))
    assert error.field == f"local_reviews.{key}"


# ── U-T3-CFG-08 and 09: the project's settings ───────────────────────────────


def _project(local_reviews: object, **more: object) -> dict[str, Any]:
    return {"version": 1, "local_reviews": local_reviews, **more}


def test_the_projects_publish_switch_has_no_value_in_the_code() -> None:
    """The agent reads it in its checkout; the service never does (design §1.2)."""
    project = validate_project(to_doc(_project({}), "ai-review-rules.yaml"))
    assert project.local_reviews is not None and project.local_reviews.publish is None


def test_the_project_may_switch_publishing_off() -> None:
    """Read by the agent in its checkout, never by the service (design §1.2)."""
    data = _project({"publish": False})
    project = validate_project(to_doc(data, "ai-review-rules.yaml"))
    assert project.local_reviews is not None and project.local_reviews.publish is False


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("forks", "on", "is not a setting: Tier 3 never reviews fork MRs"),
        ("unknown", 1, "is not a known setting"),
        ("gate_job", "ai-review", "is not a known setting"),  # Tier 3 has no gate job (design §3.5)
        ("publish", "yes", "must be true or false"),
    ],
)
def test_wrong_project_local_reviews_are_refused(key: str, value: object, message: str) -> None:
    with pytest.raises(ConfigInvalid) as caught:
        validate_project(to_doc(_project({key: value}), "ai-review-rules.yaml"))
    (error,) = caught.value.errors
    assert (error.field, error.message) == (f"local_reviews.{key}", message)


def test_max_inline_comments_is_still_accepted_in_a_project_file() -> None:
    """Tier 3 ignores it (design §3.6); a project file shared with Tier 2 stays valid."""
    data = _project({}, review={"max_inline_comments": 5})
    assert validate_project(to_doc(data, "ai-review-rules.yaml")).review is not None


# ── the commands that read the file ──────────────────────────────────────────


def test_config_validate_accepts_a_tier3_file(tmp_path: Path) -> None:
    path = tmp_path / "defaults.yaml"
    path.write_text(local_installation_file(TEST_CLIENT_ID), encoding="utf-8")
    out, err = io.StringIO(), io.StringIO()
    assert cli.main(["config", "validate", str(path)], environ={}, out=out, err=err) == cli.EXIT_OK, (
        err.getvalue()
    )
    assert "valid defaults file" in out.getvalue()


def test_config_init_writes_a_tier3_file_from_the_client_id(tmp_path: Path) -> None:
    path = tmp_path / "defaults.yaml"
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["config", "init", "--gitlab-client-id", TEST_CLIENT_ID, "--output", str(path)],
                    environ={}, out=out, err=err)  # fmt: skip
    assert code == cli.EXIT_OK, err.getvalue()
    assert isinstance(validate_installation(parse_text(path.read_bytes(), "d")), LocalDefaultsFile)
    assert "AI_REVIEW_SIGNING_KEY" in out.getvalue()


@pytest.mark.parametrize(
    "args",
    [
        ["--gitlab-client-id", TEST_CLIENT_ID, "--adapter", "anthropic", "--model", "m"],
        [],
        ["--adapter", "anthropic"],
    ],
)
def test_config_init_needs_either_a_model_or_a_client_id(
    args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as caught:  # a usage error, as for a missing --adapter before Tier 3
        cli.main(["config", "init", *args], environ={}, out=io.StringIO(), err=io.StringIO())
    assert caught.value.code == 2 and "config init:" in capsys.readouterr().err
