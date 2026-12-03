"""Analyser reports read from GitLab (design §3.7, §5.3): the client's pipeline, artifact and note calls
against gitlab-emu, and ``application/analyser_reports`` — GitLab keeps the reports; the service never
stores them."""

import json
import re

import httpx
import pytest

from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.application.analyser_reports import (
    ReportsUnavailable,
    fetch_reports,
    parse_report,
)
from ai_review.domain.failures import FailureKind
from ai_review.ports.gitlab import GitLabError, GitLabErrorKind, PipelineRef, ReportTooLarge
from tests.emulators.gitlab_emu.model import DEVELOPER
from tests.emulators.gitlab_emu.state import Fault
from tests.support.gitlab_world import World, client_for

SECRET = {
    "scan": {"type": "secret_detection"},
    "vulnerabilities": [
        {
            "name": "AWS access token",
            "raw_source_code_extract": "AKIAIOSFODNN7EXAMPLE",
            "location": {"file": "app/config.py", "start_line": 3, "commit": {"sha": "abcdef1234567890"}},
        }
    ],
}
SAST = {"scan": {"type": "sast"}, "vulnerabilities": []}
CODE_QUALITY = [{"description": "complex", "check_name": "x", "location": {"path": "a.py"}}]


def _pipeline(world: World, jobs: dict[str, dict[str, object]], *, for_mr: bool = True) -> PipelineRef:
    head = world.emu.state.shas(world.mr)[2]
    contents = {
        name: {kind: json.dumps(r).encode() for kind, r in reports.items()} for name, reports in jobs.items()
    }
    created = world.emu.state.add_pipeline(world.monorepo, head, contents, world.mr if for_mr else None)
    return PipelineRef(project_id=world.monorepo.id, pipeline_id=created.id)


# ── the client ───────────────────────────────────────────────────────────────


async def test_the_jobs_of_a_pipeline_and_their_report_types(gitlab: GitLabClient, world: World) -> None:
    pipeline = _pipeline(world, {"secret_detection": {"secret_detection": SECRET}, "build": {}})
    jobs = await gitlab.list_pipeline_jobs(pipeline)
    assert [(j.name, j.report_types) for j in jobs] == [
        ("secret_detection", ("secret_detection",)),
        ("build", ()),
    ]


async def test_a_report_is_downloaded_by_its_type(gitlab: GitLabClient, world: World) -> None:
    pipeline = _pipeline(world, {"secret_detection": {"secret_detection": SECRET}})
    (job,) = await gitlab.list_pipeline_jobs(pipeline)
    content = await gitlab.download_job_report(pipeline.project_id, job.id, "secret_detection")
    assert content is not None and json.loads(content) == SECRET
    assert await gitlab.download_job_report(pipeline.project_id, job.id, "sast") is None  # not uploaded
    assert await gitlab.download_job_report(pipeline.project_id, 999, "sast") is None  # no such job


async def test_a_redirect_to_object_storage_is_followed_without_the_token(
    gitlab: GitLabClient, world: World
) -> None:
    world.emu.state.redirect_artifacts = True
    pipeline = _pipeline(world, {"secret_detection": {"secret_detection": SECRET}})
    (job,) = await gitlab.list_pipeline_jobs(pipeline)
    content = await gitlab.download_job_report(pipeline.project_id, job.id, "secret_detection")
    assert content is not None and json.loads(content) == SECRET
    assert world.emu.state.object_requests == [{"host": "object-store.emu", "private_token": False}]


async def test_a_report_over_the_limit_is_refused(gitlab: GitLabClient, world: World) -> None:
    pipeline = _pipeline(world, {"sast": {"sast": SAST}})
    (job,) = await gitlab.list_pipeline_jobs(pipeline)
    size = len(json.dumps(SAST).encode())
    assert await gitlab.download_job_report(pipeline.project_id, job.id, "sast", max_bytes=size) is not None
    with pytest.raises(ReportTooLarge):
        await gitlab.download_job_report(pipeline.project_id, job.id, "sast", max_bytes=size - 1)


async def test_artifacts_need_developer_access(http: httpx.AsyncClient, world: World) -> None:
    pipeline = _pipeline(world, {"secret_detection": {"secret_detection": SECRET}})
    reporter = client_for(http, "reporter")
    (job,) = await reporter.list_pipeline_jobs(pipeline)  # listing jobs: Reporter is enough
    with pytest.raises(GitLabError) as raised:  # artifacts:access: developer
        await reporter.download_job_report(pipeline.project_id, job.id, "secret_detection")
    assert raised.value.kind is GitLabErrorKind.FORBIDDEN


async def test_a_read_only_client_reads_its_project_and_the_pipeline_project_only(
    gitlab: GitLabClient, world: World
) -> None:
    pipeline = _pipeline(world, {"secret_detection": {"secret_detection": SECRET}})
    with pytest.raises(GitLabError) as raised:
        await gitlab.read_only(12345).list_pipeline_jobs(pipeline)
    assert raised.value.kind is GitLabErrorKind.NOT_ALLOWED
    assert await gitlab.read_only(12345, pipeline.project_id).list_pipeline_jobs(pipeline)


async def test_the_head_pipeline_of_the_mr(gitlab: GitLabClient, world: World) -> None:
    assert (await gitlab.get_merge_request(world.ref)).head_pipeline is None
    pipeline = _pipeline(world, {"build": {}})
    assert (await gitlab.get_merge_request(world.ref)).head_pipeline == pipeline
    world.emu.state.pipelines[pipeline.pipeline_id].sha = "0" * 40  # ran for an older commit
    assert (await gitlab.get_merge_request(world.ref)).head_pipeline is None


async def test_one_note_as_gitlab_holds_it(gitlab: GitLabClient, world: World) -> None:
    dev = next(u for u in world.emu.state.users.values() if u.username == "dev")
    _, note = world.emu.state.add_note(world.mr, "/ai-review full", dev, individual=True)
    found = await gitlab.get_note(world.ref, note.id)
    assert found is not None and (found.body, found.author_id, found.author_username, found.system) == (
        "/ai-review full",
        dev.id,
        "dev",
        False,
    )
    assert await gitlab.get_note(world.ref, 99999) is None  # deleted


# ── fetch_reports ────────────────────────────────────────────────────────────


async def test_no_pipeline_no_reports(gitlab: GitLabClient) -> None:
    fetched = await fetch_reports(gitlab, None)
    assert fetched.reports == () and fetched.secret_report is None


async def test_every_known_report_type_is_read_and_the_secret_report_is_kept_apart(
    gitlab: GitLabClient, world: World
) -> None:
    pipeline = _pipeline(
        world,
        {
            "secret_detection": {"secret_detection": SECRET},
            "semgrep-sast": {"sast": SAST},
            "code_quality": {"codequality": CODE_QUALITY},
            "junit": {"junit": {"tests": 1}},  # not an analyser report
        },
    )
    fetched = await fetch_reports(gitlab, pipeline)
    assert [(r.kind, r.format) for r in fetched.reports] == [
        ("secret_detection", "gitlab-secret-detection"),
        ("sast", "gitlab-sast"),
        ("code_quality", "gitlab-code-quality"),
    ]
    assert fetched.secret_report is not None and fetched.secret_report.content == SECRET


async def test_a_retried_job_counts_once_the_latest_wins(gitlab: GitLabClient, world: World) -> None:
    newer = {**SECRET, "vulnerabilities": []}
    head = world.emu.state.shas(world.mr)[2]
    created = world.emu.state.add_pipeline(
        world.monorepo,
        head,
        {"secret_detection": {"secret_detection": json.dumps(SECRET).encode()}},
        world.mr,
    )
    from tests.emulators.gitlab_emu.model import Job

    created.jobs.append(
        Job(id=world.emu.state.ids.next("job"), name="secret_detection",
            reports={"secret_detection": json.dumps(newer).encode()})
    )  # fmt: skip
    fetched = await fetch_reports(gitlab, PipelineRef(world.monorepo.id, created.id))
    assert fetched.secret_report is not None and fetched.secret_report.content == newer
    assert len(fetched.reports) == 1


async def test_a_pipeline_without_secret_detection_runs_unscanned(gitlab: GitLabClient, world: World) -> None:
    fetched = await fetch_reports(gitlab, _pipeline(world, {"semgrep-sast": {"sast": SAST}}))
    assert fetched.secret_report is None and [r.kind for r in fetched.reports] == ["sast"]


@pytest.mark.parametrize(
    ("problem", "detail"),
    [
        ("expired", "is no longer available in GitLab"),
        ("not_json", "is not valid JSON"),
        ("too_large", "is larger than"),
    ],
)
async def test_a_secret_report_that_cannot_be_read_stops_the_review(
    gitlab: GitLabClient, world: World, monkeypatch: pytest.MonkeyPatch, problem: str, detail: str
) -> None:
    pipeline = _pipeline(world, {"secret_detection": {"secret_detection": SECRET}})
    job = world.emu.state.pipelines[pipeline.pipeline_id].jobs[0]
    if problem == "expired":
        job.reports.clear()  # GitLab still lists the job, the artifact is gone
        world.emu.state.pipelines[pipeline.pipeline_id].jobs[0] = job

        async def listed(_: PipelineRef) -> list:  # type: ignore[type-arg]
            from ai_review.ports.gitlab import PipelineJob

            return [PipelineJob(id=job.id, name=job.name, report_types=("secret_detection",))]

        monkeypatch.setattr(gitlab, "list_pipeline_jobs", listed)
    elif problem == "not_json":
        job.reports["secret_detection"] = b"{not json"
    else:
        job.reports["secret_detection"] = b" " * (5 * 1024 * 1024 + 1)
    with pytest.raises(ReportsUnavailable) as raised:
        await fetch_reports(gitlab, pipeline)
    assert raised.value.failure.kind is FailureKind.ANALYSER_REPORTS_UNAVAILABLE
    assert detail in str(raised.value) and "AKIA" not in str(raised.value)


async def test_an_advisory_report_that_cannot_be_read_is_left_out(gitlab: GitLabClient, world: World) -> None:
    pipeline = _pipeline(
        world, {"secret_detection": {"secret_detection": SECRET}, "semgrep-sast": {"sast": SAST}}
    )
    world.emu.state.pipelines[pipeline.pipeline_id].jobs[1].reports["sast"] = b"{broken"
    fetched = await fetch_reports(gitlab, pipeline)
    assert [r.kind for r in fetched.reports] == ["secret_detection"]


async def test_gitlab_not_answering_fails_like_any_outage(gitlab: GitLabClient, world: World) -> None:
    pipeline = _pipeline(world, {"secret_detection": {"secret_detection": SECRET}})
    world.emu.state.faults.append(Fault(method="GET", path=re.compile(r".*/jobs$"), status=503, remaining=9))
    with pytest.raises(GitLabError) as raised:
        await fetch_reports(gitlab, pipeline)
    assert raised.value.kind is GitLabErrorKind.UNAVAILABLE


@pytest.mark.parametrize("pipeline_id", [424242])
async def test_a_pipeline_the_bot_cannot_see_is_like_no_report(
    gitlab: GitLabClient, world: World, pipeline_id: int
) -> None:
    fetched = await fetch_reports(gitlab, PipelineRef(project_id=world.monorepo.id, pipeline_id=pipeline_id))
    assert fetched.reports == () and fetched.secret_report is None  # the summary note then warns


def test_reports_are_recognised_by_their_content() -> None:
    assert parse_report(json.dumps(SECRET).encode(), "x").kind == "secret_detection"
    assert parse_report(json.dumps(CODE_QUALITY).encode(), "x").format == "gitlab-code-quality"
    assert (
        parse_report(b'{"vulnerabilities": []}', "dependency_scanning").format == "gitlab-dependency-scanning"
    )
    with pytest.raises(ValueError):
        parse_report(b"\xff\xfe", "sast")
    _ = DEVELOPER
