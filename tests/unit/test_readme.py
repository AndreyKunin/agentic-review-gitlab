"""The README generator (test plan §3, *Documentation generator*; design §11): regions regenerated faithfully,
idempotent, only marked regions change, and anything without a description stops it with its name.

Whether the repository's README is up to date is F-DOC-01 (functional suite), not checked here.
"""

import argparse
import json
import re
import shutil
from pathlib import Path
from typing import Annotated, Literal

import pytest
from pydantic import AfterValidator, BaseModel, Field, StrictBool, StrictInt

from ai_review import cli, readme
from ai_review.adapters.config import schema
from ai_review.adapters.config.env import EnvVar, Kind, Tier
from ai_review.application import user_messages
from ai_review.readme import DocsError

REPO = Path(__file__).resolve().parents[2]
SHIPPED = [
    "templates/ai-review.yml",
    "deploy/helm/ai-review/values.yaml",
    "deploy/compose/compose.yaml",
    "deploy/compose/.env.example",
    "ai_review/adapters/config/defaults.yaml",
]
REGIONS = [
    "component-inputs",
    "file-component",
    "file-helm-values",
    "file-compose",
    "file-env-example",
    "adapter-hosts",
    "env-vars",
    "file-defaults",
    "settings-defaults",
    "adapter-settings",
    "settings-project",
    "messages",
    "commands",
    "api",
]


def _skeleton(regions: list[str] = REGIONS, between: str = "Hand-written {name}.\n") -> str:
    parts = ["# Title\n\nIntro text — kept as it is.\n\n"]
    for name in regions:
        parts.append(
            f"## {name}\n\n{between.format(name=name)}\n<!-- generated:{name} start -->\nOLD\n"
            f"<!-- generated:{name} end -->\n\n"
        )
    return "".join(parts) + "Closing text.\n"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A repository checkout with the shipped files and a README skeleton."""
    for name in SHIPPED:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / name, tmp_path / name)
    (tmp_path / "README.md").write_bytes(_skeleton().encode())
    return tmp_path


def _render(root: Path, text: str | None = None) -> str:
    source = text if text is not None else (root / "README.md").read_bytes().decode()
    return readme.render(source, root, cli.build_parser())


def _hand_written(text: str) -> str:
    return re.sub(
        r"(<!-- generated:([a-z0-9-]+) start -->).*?(<!-- generated:\2 end -->)", r"\1\3", text, flags=re.S
    )


# ── regions ──────────────────────────────────────────────────────────────────


def test_every_region_is_filled_and_the_text_outside_is_kept(root: Path) -> None:
    source = (root / "README.md").read_bytes().decode()
    rendered = _render(root)
    assert "OLD" not in rendered
    assert _hand_written(rendered) == _hand_written(source)  # byte for byte outside the regions
    for name in REGIONS:
        body = rendered.split(f"<!-- generated:{name} start -->\n")[1].split(
            f"<!-- generated:{name} end -->"
        )[0]
        assert body.strip(), name


def test_rendering_twice_gives_the_same_file(root: Path) -> None:
    once = _render(root)
    assert _render(root, once) == once


def test_included_files_are_copied_verbatim(root: Path) -> None:
    rendered = _render(root)
    for name, (relative, language) in readme.INCLUDED.items():
        body = (root / relative).read_bytes().decode().rstrip()
        assert (
            f"<!-- generated:{name} start -->\n```{language}\n{body}\n```\n<!-- generated:{name} end -->"
            in rendered
        )


def test_a_changed_included_file_changes_only_its_region(root: Path) -> None:
    before = _render(root)
    values = root / "deploy/helm/ai-review/values.yaml"
    values.write_bytes(values.read_bytes() + b"# a new line\n")
    after = _render(root, before)
    assert "# a new line" in after
    assert after.replace("# a new line\n", "") == before


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (_skeleton(REGIONS[1:]), "missing region(s) component-inputs"),
        (
            _skeleton() + "<!-- generated:api start -->\n<!-- generated:api end -->\n",
            "region api appears twice",
        ),
        (
            _skeleton() + "<!-- generated:nonsense start -->\n<!-- generated:nonsense end -->\n",
            "unknown region nonsense",
        ),
        (_skeleton() + "<!-- generated:api start -->\n", "a region marker has no partner"),
        (
            _skeleton() + "<!-- generated:api start -->\n<!-- generated:messages end -->\n",
            "region api is not closed by its own end marker",
        ),
    ],
    ids=["missing", "twice", "unknown", "unclosed", "mismatched"],
)
def test_a_broken_readme_is_refused_with_the_reason(root: Path, text: str, message: str) -> None:
    with pytest.raises(DocsError, match=re.escape(message)):
        _render(root, text)


def test_a_missing_included_file_is_named(root: Path) -> None:
    (root / "deploy/compose/compose.yaml").unlink()
    with pytest.raises(DocsError, match=re.escape("deploy/compose/compose.yaml not found")):
        _render(root)


# ── nothing without a description ────────────────────────────────────────────


class _Section(BaseModel):
    described: StrictInt = Field(description="Has one.")
    bare: StrictInt


def test_a_setting_without_a_description_is_named() -> None:
    class File(BaseModel):
        section: _Section = Field(description="A section.")

    with pytest.raises(DocsError, match=r"defaults.yaml: the setting section.bare has no description"):
        list(readme.settings(File, where="defaults.yaml"))


def test_the_real_settings_all_have_descriptions() -> None:
    paths = [s.path for s in readme.settings(schema.DefaultsFile, where="defaults.yaml")]
    assert "review.questions.max_note_chars" in paths and "secrets.vault.token_file" in paths
    project = [s.path for s in readme.settings(schema.ProjectFile, where="ai-review-rules.yaml")]
    assert "components[].depends_on" in project


def test_an_environment_variable_without_a_description_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(readme, "ENV_VARS", (EnvVar("NEW_VARIABLE", " ", Tier.BOTH, Kind.TEXT),))
    with pytest.raises(DocsError, match="environment variable NEW_VARIABLE has no description"):
        readme.env_vars()


def _parser(
    *, option_help: str | None = "Helps.", epilog: str | None = "Exit codes: 0 fine."
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai-review", description="The tool.")
    commands = parser.add_subparsers(dest="command")
    sub = commands.add_parser("thing", help="A thing.", description="Does a thing.", epilog=epilog)
    sub.add_argument("--flag", action="store_true", help=option_help)
    return parser


def test_a_command_option_without_help_is_named() -> None:
    with pytest.raises(DocsError, match="command `ai-review thing`: the option --flag has no help"):
        readme.commands(_parser(option_help=None))


def test_a_command_without_its_exit_codes_is_named() -> None:
    with pytest.raises(DocsError, match="command `ai-review thing` does not list its exit codes"):
        readme.commands(_parser(epilog=None))


def test_a_command_without_a_description_is_named() -> None:
    parser = _parser()
    readme._subcommands(parser)["thing"].description = None
    with pytest.raises(DocsError, match="command `ai-review thing` has no description"):
        readme.commands(parser)


def test_every_real_command_is_documented_and_internal_ones_are_not_listed() -> None:
    text = readme.commands(cli.build_parser())
    for command in ("config validate", "run", "submit", "admin configuration set", "admin webhooks sync",
                    "serve", "secrets check", "docs readme"):  # fmt: skip
        assert f"#### `ai-review {command}`" in text
    assert "review-process" not in text and "question-process" not in text
    assert text.count("Exit codes:") == len(readme._subcommands(cli.build_parser()))


def test_a_message_without_an_explanation_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(user_messages.CATALOGUE, "failure.brand_new", "Something new.")
    with pytest.raises(DocsError, match=r"message failure.brand_new has no explanation"):
        readme.messages()


def test_an_explanation_of_a_message_that_does_not_exist_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(user_messages.MESSAGE_HELP, "failure.gone", ("Was.", "Nothing."))
    with pytest.raises(DocsError, match=r"MESSAGE_HELP explains messages that do not exist: failure.gone"):
        readme.messages()


def _document(operation: dict[str, object]) -> dict[str, object]:
    return {"paths": {"/v1/thing": {"get": operation}}}


@pytest.mark.parametrize(
    ("operation", "message"),
    [
        ({"x-authentication": "A token."}, "API GET /v1/thing has no description"),
        ({"description": "Gets a thing."}, "API GET /v1/thing does not say how it is authenticated"),
    ],
    ids=["no-description", "no-authentication"],
)
def test_an_endpoint_without_a_description_or_its_authentication_is_named(
    operation: dict[str, object], message: str
) -> None:
    with pytest.raises(DocsError, match=re.escape(message)):
        readme.api(_document(operation))


def test_every_real_endpoint_says_how_it_is_authenticated() -> None:
    table = readme.api(readme.openapi_document())
    rows = [line for line in table.splitlines()[2:]]
    assert len(rows) == 13
    assert all(row.rstrip(" |").split(" | ")[-1].strip() for row in rows)


def test_a_component_input_without_a_description_is_named(root: Path) -> None:
    component = root / "templates/ai-review.yml"
    text = component.read_bytes().decode()
    component.write_bytes(text.replace("      description: Pipeline stage of the jobs.\n", "").encode())
    with pytest.raises(DocsError, match="component input stage has no description"):
        readme.component_inputs(root)


# ── how values are written ──────────────────────────────────────────────────


def _text(value: str) -> str:
    return value


@pytest.mark.parametrize(
    ("annotation", "wording"),
    [
        (StrictBool, "`true` or `false`"),
        (Literal["a", "b"], 'one of `"a"`, `"b"`'),
        (Annotated[StrictInt, Field(gt=0)], "whole number > 0"),
        (Annotated[StrictInt, Field(ge=0)], "whole number ≥ 0"),
        (Annotated[StrictInt, Field(gt=0, le=10)] | None, "whole number > 0, ≤ 10"),
        (tuple[schema.Hostname, ...], "list of host name"),
        (schema.DiffTokens, "`auto` or a whole number > 0"),
        (schema.EnvName | None, "environment variable name"),
    ],
)
def test_value_types_are_worded_for_people(annotation: object, wording: str) -> None:
    assert readme._type(annotation) == wording


def test_a_value_type_without_wording_is_named() -> None:
    with pytest.raises(DocsError, match="no README wording for the value type checked by _text"):
        readme._type(Annotated[str, AfterValidator(_text)])


def test_table_cells_escape_html_and_column_breaks_but_not_code() -> None:
    assert readme._cell("a | b <x> `<y> | z`") == "a \\| b &lt;x&gt; `<y> \\| z`"
    assert readme._cell("two\nlines") == "two lines"


# ── the command and its outputs ─────────────────────────────────────────────


def _docs(root: Path, *flags: str) -> tuple[int, str, str]:
    import io

    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["docs", "readme", "--root", str(root), *flags], environ={}, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_check_reports_stale_files_and_writes_nothing(root: Path) -> None:
    before = (root / "README.md").read_bytes()
    code, _, err = _docs(root, "--check")
    assert code == 1
    assert "README.md is out of date" in err and "openapi.json is out of date" in err
    assert (root / "README.md").read_bytes() == before and not (root / "openapi.json").exists()


def test_writing_then_checking_finds_everything_up_to_date(root: Path) -> None:
    code, out, _ = _docs(root)
    assert code == 0 and "README.md written" in out and "openapi.json written" in out
    assert json.loads((root / "openapi.json").read_bytes())["paths"]
    assert _docs(root, "--check")[:2] == (0, "docs: up to date\n")
    assert _docs(root)[:2] == (0, "docs: up to date\n")  # nothing rewritten


def test_a_problem_exits_2_with_its_name(root: Path) -> None:
    (root / "README.md").write_bytes(b"no regions at all\n")
    code, _, err = _docs(root, "--check")
    assert code == 2 and "docs: README: missing region(s) env-vars" in err


def test_the_output_does_not_depend_on_the_environment(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plain = _render(root)
    environment = {
        "COLUMNS": "20",
        "FORCE_COLOR": "1",
        "TERM": "xterm-256color",
        "GITLAB_API_TOKEN": "sentinel-value-of-the-environment",
        "AI_REVIEW_PROJECT_FILE": "x.yaml",
    }
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    assert _render(root) == plain
    assert "sentinel" not in plain


def test_files_are_written_with_lf_endings(root: Path) -> None:
    _docs(root)
    assert b"\r" not in (root / "README.md").read_bytes() + (root / "openapi.json").read_bytes()


# ── the repository's own documentation ──────────────────────────────────────

_REFERENCE = re.compile(r"§|\b[Dd]esign §|plan step|plan R\d|decision Q\d|\bdocs/review")
USER_DOCS = [
    "README.md",
    "CHANGELOG.md",
    "deploy/helm/ai-review/README.md",
    "deploy/helm/ai-review/templates/NOTES.txt",
    "deploy/compose/README.md",
    "deploy/compose/Caddyfile.example",
    "deploy/aws/README.md",
    *SHIPPED,
]


def test_user_facing_text_never_points_at_the_internal_design_documents() -> None:
    """The design documents are not published: user text — the README as the code renders it, the OpenAPI
    document, the shipped files and their guides — never refers to them."""
    rendered = readme.render((REPO / "README.md").read_bytes().decode(), REPO, cli.build_parser())
    found = {
        "README.md (rendered)": _REFERENCE.findall(rendered),
        "openapi.json": _REFERENCE.findall(readme.openapi_text()),
    }
    found |= {name: _REFERENCE.findall((REPO / name).read_bytes().decode()) for name in USER_DOCS}
    assert {name: hits for name, hits in found.items() if hits} == {}


def _slug(heading: str) -> str:
    """GitLab's anchor of a heading: lower case, punctuation dropped, spaces to hyphens."""
    text = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return text.replace(" ", "-")


def test_links_to_readme_sections_lead_to_a_heading() -> None:
    text = (REPO / "README.md").read_bytes().decode()
    anchors = {_slug(line.lstrip("#")) for line in text.splitlines() if line.startswith("#")}
    links = [("README.md", a) for a in re.findall(r"\]\(#([^)]+)\)", text)]
    for guide in ("deploy/helm/ai-review/README.md", "deploy/compose/README.md", "deploy/aws/README.md"):
        links += [
            (guide, a) for a in re.findall(r"README\.md#([^)]+)\)", (REPO / guide).read_bytes().decode())
        ]
    assert links and [(where, a) for where, a in links if a not in anchors] == []
