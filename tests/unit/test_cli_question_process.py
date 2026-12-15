"""``ai-review question-process`` (plan step 15): the internal command the supervisor starts — hidden from
the help, and refusing to start without its environment or its question spec."""

import io
import json
import sys
from pathlib import Path

import pytest
import yaml

from ai_review.cli import EXIT_ENVIRONMENT, build_parser, question_process_main
from tests.unit.config.helpers import defaults_data

ENV = {"GITLAB_URL": "http://gitlab.example", "GITLAB_API_TOKEN": "glpat-x", "ANTHROPIC_API_KEY": "k"}


@pytest.fixture(autouse=True)
def _installation_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The service passes its own AI_REVIEW_DEFAULTS_FILE on to the child (the built-in file has no model)."""
    path = tmp_path / "installation.yaml"
    path.write_bytes(yaml.safe_dump(defaults_data()).encode())
    monkeypatch.setitem(ENV, "AI_REVIEW_DEFAULTS_FILE", str(path))


@pytest.fixture(autouse=True)
def _restore_stdout() -> object:
    saved = sys.stdout  # the command points sys.stdout at stderr: protocol only on the real stdout
    yield
    sys.stdout = saved


@pytest.mark.parametrize("command", ["question-process", "review-process"])
def test_the_internal_commands_are_not_listed_in_the_help(command: str) -> None:
    shown = build_parser().format_help()
    assert command not in shown and "SUPPRESS" not in shown
    assert build_parser().parse_args([command]).command == command  # but they run


def test_without_a_spec_it_does_not_start(capsys: pytest.CaptureFixture[str]) -> None:
    out = io.BytesIO()
    assert question_process_main(ENV, io.BytesIO(b""), out) == EXIT_ENVIRONMENT
    assert out.getvalue() == b"" and "no question spec on standard input" in capsys.readouterr().err


SPEC = (
    b'{"question_id": "q_1", "project_id": 1, "mr_iid": 1, "discussion_id": "d", "note_id": 1, '
    b'"config": {}, "max_workspace_bytes": 1'
)


def _spec(secrets: dict[str, str] | None = None) -> io.BytesIO:
    extra = b"" if secrets is None else b', "secrets": ' + json.dumps(secrets).encode()
    return io.BytesIO(SPEC + extra + b"}\n")


def test_an_invalid_spec_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    out = io.BytesIO()
    assert question_process_main(ENV, io.BytesIO(b"{}\n"), out) == EXIT_ENVIRONMENT
    assert out.getvalue() == b"" and "the question spec is not valid" in capsys.readouterr().err


def test_without_gitlab_settings_it_does_not_start(capsys: pytest.CaptureFixture[str]) -> None:
    out = io.BytesIO()
    assert question_process_main({}, _spec(), out) == EXIT_ENVIRONMENT
    assert out.getvalue() == b"" and "GITLAB_URL" in capsys.readouterr().err


def test_without_model_credentials_it_does_not_start(capsys: pytest.CaptureFixture[str]) -> None:
    env = {k: v for k, v in ENV.items() if k != "ANTHROPIC_API_KEY"}
    assert question_process_main(env, _spec(), io.BytesIO()) == EXIT_ENVIRONMENT
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_its_secrets_come_with_the_spec_not_from_the_environment(capsys: pytest.CaptureFixture[str]) -> None:
    """Started by the supervisor, a child's environment has no secret: the spec carries them (design §8.8)."""
    env = {"GITLAB_URL": "http://gitlab.example", "AI_REVIEW_DEFAULTS_FILE": ENV["AI_REVIEW_DEFAULTS_FILE"]}
    secrets = {"GITLAB_API_TOKEN": "from-the-spec"}  # the model key is not given: it stops there
    assert question_process_main(env, _spec(secrets), io.BytesIO()) == EXIT_ENVIRONMENT
    err = capsys.readouterr().err
    assert "ANTHROPIC_API_KEY" in err and "GITLAB_API_TOKEN" not in err  # the token came from the spec
    assert "from-the-spec" not in err


@pytest.mark.parametrize("main", ["review", "question"])
def test_a_spec_never_shows_its_secrets(main: str) -> None:
    from ai_review.application.question_handler import QuestionSpec
    from ai_review.application.review_process import JobSpec

    spec_class = QuestionSpec if main == "question" else JobSpec
    fields: dict[str, object] = (
        {"question_id": "q", "project_id": 1, "mr_iid": 1, "discussion_id": "d", "note_id": 1, "config": {}}
        if main == "question"
        else {"review_id": "r", "attempt_no": 1, "project_id": 1, "mr_iid": 1, "head_sha": "a" * 40,
              "effective_config": {}}
    )  # fmt: skip
    spec = spec_class.model_validate({**fields, "max_workspace_bytes": 1, "secrets": {"K": "hidden-value"}})
    assert "hidden-value" not in repr(spec) and "hidden-value" not in spec.model_dump_json()
