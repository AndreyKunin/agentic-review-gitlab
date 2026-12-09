"""``ai-review config show --project P --mr N``: the MR's settings, read from GitLab (gitlab-emu)."""

import io
from pathlib import Path

import httpx
import pytest
import yaml

from ai_review.cli import EXIT_ENVIRONMENT, EXIT_INVALID, EXIT_OK, main
from tests.support.gitlab_world import BASE, TOKENS, World
from tests.unit.config.helpers import defaults_data

ENV = {"GITLAB_URL": BASE, "GITLAB_API_TOKEN": TOKENS["bot"]}
INSTALLATION: dict[
    str, str
] = {}  # AI_REVIEW_DEFAULTS_FILE, set for every test (the built-in file has no model)


@pytest.fixture(autouse=True)
def _installation_file(tmp_path: Path) -> None:
    path = tmp_path / "installation.yaml"
    path.write_bytes(yaml.safe_dump(defaults_data()).encode())
    INSTALLATION["AI_REVIEW_DEFAULTS_FILE"] = str(path)


def _run(
    world: World, argv: list[str], environ: dict[str, str] | None = None, *, installation: bool = True
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=world.emu.api), base_url=BASE)
    chosen = {**(ENV if environ is None else environ), **(INSTALLATION if installation else {})}
    code = main(["config", "show", *argv], environ=chosen, out=out, err=err, http=http)
    return code, out.getvalue(), err.getvalue()


def _mr(world: World, branch: str, labels: list[str] | None = None) -> int:
    dev = next(u for u in world.emu.state.users.values() if u.username == "dev")
    return world.emu.state.add_merge_request(
        world.monorepo, source_branch=branch, target_branch="main", author=dev, labels=labels
    ).iid


def test_settings_of_an_mr_come_from_its_target_branch_and_labels(world: World) -> None:
    iid = _mr(world, "planted", ["ai-review::skip"])
    code, out, err = _run(world, ["--project", world.monorepo.path, "--mr", str(iid)])
    assert (code, err) == (EXIT_OK, "")
    shown = yaml.safe_load(out)
    assert shown["enabled"] is True  # from main's ai-review-rules.yaml
    assert [c["name"] for c in shown["components"]] == ["data-pipeline", "shared-schemas", "frontend"]
    assert shown["skip"] is True  # the MR's label


def test_an_mr_that_edits_its_own_rules_does_not_change_them(world: World) -> None:
    iid = _mr(world, "self-rules")  # the branch says enabled: false
    _, out, _ = _run(world, ["--project", str(world.monorepo.id), "--mr", str(iid)])
    assert yaml.safe_load(out)["enabled"] is True


def test_labels_given_on_the_command_line_are_added(world: World) -> None:
    _, out, _ = _run(
        world,
        ["--project", world.monorepo.path, "--mr", str(world.mr.iid), "--label", "ai-review::skip", "--full"],
    )
    shown = yaml.safe_load(out)
    assert (shown["skip"], shown["full"]) == (True, True)


def test_a_project_without_a_rules_file_gets_the_defaults(world: World) -> None:
    _, out, _ = _run(
        world,
        ["--project", world.monorepo.path, "--mr", str(world.mr.iid)],
        {**ENV, "AI_REVIEW_PROJECT_FILE": "absent.yaml"},
    )
    assert yaml.safe_load(out)["enabled"] is False  # the built-in default


def test_an_invalid_rules_file_on_the_target_branch_exits_1(world: World) -> None:
    code, _, err = _run(
        world,
        ["--project", world.monorepo.path, "--mr", str(world.mr.iid)],
        {**ENV, "AI_REVIEW_PROJECT_FILE": "README.md"},
    )
    assert code == EXIT_INVALID
    assert "README.md@main" in err


@pytest.mark.parametrize(
    ("argv", "environ", "message"),
    [
        (["--project", "grp/sample-monorepo", "--mr", "99"], ENV, "not_found"),
        (["--project", "grp/none", "--mr", "1"], ENV, "not_found"),
        (["--project", "grp/sample-monorepo", "--mr", "1"], {**ENV, "GITLAB_API_TOKEN": "wrong"}, "auth"),
        (["--project", "grp/sample-monorepo", "--mr", "1"], {"GITLAB_URL": BASE}, "GITLAB_API_TOKEN"),
    ],
)
def test_gitlab_and_environment_problems_exit_2(
    world: World, argv: list[str], environ: dict[str, str], message: str
) -> None:
    code, out, err = _run(world, argv, environ)
    assert (code, out) == (EXIT_ENVIRONMENT, "")
    assert message in err


@pytest.mark.parametrize(
    "argv",
    [["--project", "g/p"], ["--mr", "1"], ["--project", "g/p", "--mr", "1", "--project-file", "x.yaml"]],
)
def test_project_and_mr_go_together_and_exclude_a_local_file(world: World, argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        _run(world, argv)
    assert caught.value.code == 2


def test_reading_an_mr_needs_the_installation_settings(world: World) -> None:
    code, out, err = _run(world, ["--project", "grp/sample-monorepo", "--mr", "1"], installation=False)
    assert (code, out) == (EXIT_INVALID, "")
    assert "needs the installation's settings: give --defaults FILE or set AI_REVIEW_DEFAULTS_FILE" in err
