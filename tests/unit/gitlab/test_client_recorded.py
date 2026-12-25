"""U-GitLab client (test plan §3) against responses recorded from GitLab 19.6: reads, errors, limits."""

import json

import httpx
import pytest

from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.application.analyser_reports import fetch_reports
from ai_review.application.steps.prepare import found_secrets
from ai_review.domain.fingerprints import FindingId
from ai_review.domain.review_state import StateBlockMissing
from ai_review.domain.secrets import Redactor, SecretValue
from ai_review.ports.gitlab import DEVELOPER, OWNER, GitLabError, GitLabErrorKind, MrRef, PipelineRef
from tests.support.fakes import FakeClock
from tests.unit.gitlab.replay import BOT, FINDINGS, MR_IID, PROJECT, Replay, path, recorded

MR = MrRef(project_id=PROJECT, mr_iid=MR_IID)
USER = ("GET", "/api/v4/user")


def _replay(**routes: str | list[str]) -> Replay:
    table: dict[tuple[str, str], str | list[str]] = {USER: "current_user"}
    for name, value in routes.items():
        method = recorded(name)["request"]["method"]
        table[(method, path(name))] = value if value else name
    return Replay(table)


def test_the_recording_is_from_gitlab_19() -> None:
    assert FINDINGS["version"].startswith("19.")


# ── reading ──────────────────────────────────────────────────────────────────


async def test_merge_request_snapshot() -> None:
    replay = _replay(get_merge_request="")
    snapshot = await replay.client().get_merge_request(MR)
    raw = recorded("get_merge_request")["response"]["body"]
    assert snapshot.head_sha == raw["sha"]
    assert snapshot.diff_refs is not None and snapshot.diff_refs.base_sha == raw["diff_refs"]["base_sha"]
    assert (snapshot.from_fork, snapshot.target_branch) == (False, "main")
    assert replay.seen[0].headers["private-token"] == "glpat-test-token"
    assert snapshot.target_project_path == "ai-review-bot/ai-review-recordings"  # from references.full
    assert raw["description"] is None and snapshot.description == ""  # GitLab sends null: no description


async def test_merge_request_description_is_read() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = dict(recorded("get_merge_request")["response"]["body"])
        body["description"] = "Adds CSV exports.\n\nCloses #12."
        return httpx.Response(200, json=body)

    client = GitLabClient(
        base_url="http://localhost",
        token=SecretValue("t"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=FakeClock(),
    )
    assert (await client.get_merge_request(MR)).description == "Adds CSV exports.\n\nCloses #12."


@pytest.mark.parametrize(
    ("references", "path"),
    [(None, ""), ({}, ""), ({"full": "no-iid-marker"}, ""), ({"full": "a/b/c!7"}, "a/b/c")],
)
async def test_target_project_path_when_references_are_missing_or_odd(references: object, path: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = dict(recorded("get_merge_request")["response"]["body"])
        body["references"] = references
        return httpx.Response(200, json=body)

    client = GitLabClient(
        base_url="http://localhost",
        token=SecretValue("t"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=FakeClock(),
    )
    assert (await client.get_merge_request(MR)).target_project_path == path


async def test_diff_refs_are_none_until_gitlab_fills_them() -> None:
    # Right after creation GitLab returns diff_refs empty; it fills them in asynchronously.
    def handler(request: httpx.Request) -> httpx.Response:
        body = dict(recorded("get_merge_request")["response"]["body"])
        body["diff_refs"] = None
        return httpx.Response(200, json=body)

    client = GitLabClient(
        base_url="http://localhost",
        token=SecretValue("t"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=FakeClock(),
    )
    assert (await client.get_merge_request(MR)).diff_refs is None


async def test_diff_refs_are_none_while_gitlab_still_prepares_the_diff() -> None:
    # Seen on GitLab 19.6 (2026-12-23, plan T12): a new MR has diff_refs while detailed_merge_status is still
    # "preparing" ("Merge request diff is being created"), and a position on them is refused ("line_code can't
    # be blank"). The diff_refs are usable once GitLab has left "preparing".
    def handler(request: httpx.Request) -> httpx.Response:
        body = dict(recorded("get_merge_request")["response"]["body"])
        assert body["diff_refs"]
        body["detailed_merge_status"] = "preparing"
        return httpx.Response(200, json=body)

    client = GitLabClient(
        base_url="http://localhost",
        token=SecretValue("t"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=FakeClock(),
    )
    assert (await client.get_merge_request(MR)).diff_refs is None


async def test_file_on_a_branch_and_a_missing_file() -> None:
    client = _replay(file_raw_on_source="", file_raw_missing="").client()
    content = await client.read_repository_file(PROJECT, "services/pipeline/routes/exports.py", "review")
    assert content == b"# exports\nVALUE = 1\n"
    assert await client.read_repository_file(PROJECT, "ai-review-rules.yaml", "main") is None


async def test_file_path_is_url_encoded_as_one_segment() -> None:
    replay = _replay(file_raw_on_source="")
    await replay.client().read_repository_file(PROJECT, "services/pipeline/routes/exports.py", "review")
    assert replay.seen[0].url.raw_path.startswith(
        b"/api/v4/projects/2/repository/files/services%2Fpipeline%2Froutes%2Fexports.py/raw"
    )
    assert replay.seen[0].url.params["ref"] == "review"


async def test_repository_tree_limited_to_a_depth() -> None:
    client = _replay(tree_recursive="").client()
    everything = {e.path: e.kind for e in await client.get_repository_tree(PROJECT, "review", depth=10)}
    assert everything["services"] == "tree"
    assert everything["services/pipeline/routes/exports.py"] == "blob"
    shallow = {e.path for e in await client.get_repository_tree(PROJECT, "review", depth=2)}
    assert "services/pipeline" in shallow and "services/pipeline/routes" not in shallow


async def test_member_access_levels() -> None:
    developer_path = path("member_access_developer")
    replay = Replay(
        {
            ("GET", path("member_access_self")): "member_access_self",
            ("GET", path("member_access_unknown")): "member_access_unknown",
        }
    )
    client = replay.client()
    assert await client.get_member_access_level(PROJECT, 3) == OWNER  # the project's creator
    assert await client.get_member_access_level(PROJECT, 999999999) == 0  # recorded: 404 for a non-member
    dev_body = recorded("member_access_developer")["response"]["body"]
    assert dev_body["access_level"] == DEVELOPER and "members/all" in developer_path


async def test_current_user() -> None:
    user = await _replay().client().get_user(SecretValue("glpat-other"))
    assert user.username == BOT and user.id == recorded("current_user")["response"]["body"]["id"]


async def test_summary_note_is_found_by_bot_author_and_marker() -> None:
    note = await _replay(notes_list="").client().find_summary_note(MR)
    assert note is not None
    assert "AI review (updated)" in note.body
    assert note.state == StateBlockMissing()  # the recorded note had no state block


async def test_bot_threads_after_the_first_publish() -> None:
    threads = await _replay(discussions_after_first_publish="").client().list_bot_threads(MR)
    by_id = {t.finding_id: t for t in threads}
    assert set(by_id) == {FindingId("F-aaaaaaaa"), FindingId("F-bbbbbbbb")}
    assert by_id[FindingId("F-aaaaaaaa")].has_position and not by_id[FindingId("F-bbbbbbbb")].has_position
    assert not any(t.resolved for t in threads)


async def test_a_thread_resolved_by_reply_and_resolve_in_one_draft() -> None:
    # recorded: one draft with in_reply_to_discussion_id + resolve_discussion does resolve the thread
    assert FINDINGS["reply_and_resolve_in_one_draft_resolves"] is True
    discussion = recorded("discussion_after_reply_and_resolve")["response"]["body"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/user":
            return httpx.Response(200, json=recorded("current_user")["response"]["body"])
        return httpx.Response(200, json=[discussion])

    client = GitLabClient(
        base_url="http://localhost",
        token=SecretValue("t"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=FakeClock(),
    )
    (thread,) = await client.list_bot_threads(MR)
    assert (thread.resolved, thread.resolved_by) == (True, BOT)


async def test_a_persons_note_with_a_pasted_marker_is_not_the_bots() -> None:
    discussions = json.loads(json.dumps(recorded("discussions_after_first_publish")["response"]["body"]))
    for discussion in discussions:
        discussion["notes"][0]["author"]["username"] = "someone-else"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/user":
            return httpx.Response(200, json=recorded("current_user")["response"]["body"])
        return httpx.Response(200, json=discussions)

    client = GitLabClient(
        base_url="http://localhost",
        token=SecretValue("t"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=FakeClock(),
    )
    assert await client.list_bot_threads(MR) == []


async def test_pagination_follows_x_next_page() -> None:
    headers = recorded("discussions_page_size_1")["response"]["headers"]
    assert headers["x-next-page"] == "2"  # recorded with per_page=1: GitLab pages as documented
    pages = {
        "1": ("2", [{"id": "a", "notes": []}]),
        "2": ("3", [{"id": "b", "notes": []}]),
        "3": ("", [{"id": "c", "notes": []}]),
    }
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params["page"]
        asked.append(page)
        following, items = pages[page]
        return httpx.Response(200, json=items, headers={"x-next-page": following})

    client = GitLabClient(
        base_url="http://localhost",
        token=SecretValue("t"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=FakeClock(),
    )
    assert len(await client._pages("/projects/2/merge_requests/1/discussions")) == 3
    assert asked == ["1", "2", "3"]


# ── errors ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "kind"), [("bad_token", GitLabErrorKind.AUTH), ("mr_missing", GitLabErrorKind.NOT_FOUND)]
)
async def test_recorded_errors(name: str, kind: GitLabErrorKind) -> None:
    table = {("GET", path(name)): name}
    with pytest.raises(GitLabError) as caught:
        await (
            Replay(table)
            .client()
            .get_merge_request(MrRef(project_id=PROJECT, mr_iid=int(path(name).rsplit("/", 1)[1])))
        )
    assert (caught.value.kind, caught.value.status) == (kind, recorded(name)["response"]["status"])
    assert "glpat" not in str(caught.value)


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (400, GitLabErrorKind.INVALID),
        (403, GitLabErrorKind.FORBIDDEN),
        (409, GitLabErrorKind.INVALID),
        (422, GitLabErrorKind.INVALID),
    ],
)
async def test_status_mapping(status: int, kind: GitLabErrorKind) -> None:
    client = GitLabClient(
        base_url="http://localhost",
        token=SecretValue("t"),
        http=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(status, json={"message": "x"}))
        ),
        clock=FakeClock(),
    )
    with pytest.raises(GitLabError) as caught:
        await client.get_merge_request(MR)
    assert caught.value.kind is kind


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_transient_errors_are_retried_then_reported(status: int) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(status, headers={"retry-after": "2"} if status == 429 else {})

    clock = FakeClock()
    client = GitLabClient(
        base_url="http://localhost",
        token=SecretValue("t"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=clock,
    )
    with pytest.raises(GitLabError) as caught:
        await client.get_merge_request(MR)
    assert len(calls) == 3
    assert caught.value.kind in {GitLabErrorKind.RATE_LIMITED, GitLabErrorKind.UNAVAILABLE}
    if status == 429:
        assert clock.sleeps == [2.0, 2.0] and caught.value.retry_after_ms == 2000


async def test_a_transient_error_then_success() -> None:
    answers = [httpx.Response(503), httpx.Response(200, json=recorded("current_user")["response"]["body"])]
    client = GitLabClient(
        base_url="http://localhost",
        token=SecretValue("t"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: answers.pop(0))),
        clock=FakeClock(),
    )
    assert (await client.get_user(SecretValue("t"))).username == BOT


async def test_network_errors_become_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    client = GitLabClient(
        base_url="http://localhost",
        token=SecretValue("t"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=FakeClock(),
    )
    with pytest.raises(GitLabError) as caught:
        await client.get_user(SecretValue("t"))
    assert caught.value.kind is GitLabErrorKind.UNAVAILABLE


async def test_file_errors_other_than_404_are_raised() -> None:
    client = GitLabClient(
        base_url="http://localhost",
        token=SecretValue("t"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403))),
        clock=FakeClock(),
    )
    with pytest.raises(GitLabError):
        await client.read_repository_file(PROJECT, "a.py", "main")
    with pytest.raises(GitLabError):
        await client.get_member_access_level(PROJECT, 3)


# ── restricted (review process) mode ─────────────────────────────────────────


async def test_read_only_client_reads_its_own_project() -> None:
    client = _replay(get_merge_request="").client().read_only(PROJECT)
    assert (await client.get_merge_request(MR)).ref == MR


@pytest.mark.parametrize("project", [PROJECT + 1, 99])
async def test_read_only_client_refuses_other_projects(project: int) -> None:
    client = Replay({}).client().read_only(PROJECT)
    for call in (
        client.get_merge_request(MrRef(project_id=project, mr_iid=1)),
        client.read_repository_file(project, "a.py", "main"),
        client.get_repository_tree(project, "main", 3),
        client.get_member_access_level(project, 1),
    ):
        with pytest.raises(GitLabError) as caught:
            await call
        assert caught.value.kind is GitLabErrorKind.NOT_ALLOWED


async def test_read_only_client_refuses_every_write() -> None:
    from ai_review.domain.review_state import ReviewState
    from ai_review.ports.gitlab import DiffRefs

    client = Replay({}).client().read_only(PROJECT)
    refs = DiffRefs(base_sha="a" * 40, start_sha="a" * 40, head_sha="b" * 40)
    for call in (
        client.upsert_summary_note(MR, "x", ReviewState.empty()),
        client.publish_review(MR, refs, []),
        client.reply_in_discussion(MR, "d", "x"),
        client.create_note(MR, "x"),
    ):
        with pytest.raises(GitLabError) as caught:
            await call
        assert caught.value.kind is GitLabErrorKind.NOT_ALLOWED


# ── comments and pipelines (GitLab is the reliable store, design §4.8; I-CMP-12) ─


async def test_one_comment_is_read_back() -> None:
    raw = recorded("note_get")["response"]["body"]
    note = await _replay(note_get="").client().get_note(MR, raw["id"])
    assert note is not None
    assert (note.note_id, note.body, note.system) == (raw["id"], raw["body"], False)
    assert note.author_username == BOT


async def test_a_deleted_comment_is_none() -> None:
    assert await _replay(note_get_missing="").client().get_note(MR, 999999999) is None


PIPELINE_MR = MrRef(project_id=PROJECT, mr_iid=FINDINGS["pipeline_mr_iid"])
PIPELINE = PipelineRef(project_id=PROJECT, pipeline_id=FINDINGS["pipeline_id"])


def test_the_recorded_pipeline_ran_secret_detection() -> None:
    assert FINDINGS["pipeline_status"] == "success"
    assert FINDINGS["secret_detection_report_found_key"] is True


async def test_the_mr_names_its_head_pipeline() -> None:
    snapshot = await _replay(pipeline_mr="").client().get_merge_request(PIPELINE_MR)
    assert snapshot.head_pipeline == PIPELINE


async def test_pipeline_jobs_name_their_report_artifacts() -> None:
    replay = _replay(pipeline_jobs="")
    jobs = await replay.client().list_pipeline_jobs(PIPELINE)
    assert [job.report_types for job in jobs] == [("archive", "metadata", "secret_detection")]
    assert replay.seen[-1].url.params["include_retried"] == "true"


async def test_a_pipeline_gitlab_does_not_know_is_not_found() -> None:
    client = _replay(pipeline_jobs_missing="").client()
    with pytest.raises(GitLabError) as caught:
        await client.list_pipeline_jobs(PipelineRef(project_id=PROJECT, pipeline_id=999999999))
    assert caught.value.kind is GitLabErrorKind.NOT_FOUND


def _job_id() -> int:
    return int(path("job_report_secret_detection").split("/")[-2])


async def test_the_secret_detection_report_is_downloaded_by_file_type() -> None:
    replay = _replay(job_report_secret_detection="")
    content = await replay.client().download_job_report(PROJECT, _job_id(), "secret_detection")
    assert content is not None
    assert replay.seen[-1].url.params["file_type"] == "secret_detection"
    assert json.loads(content) == recorded("job_report_secret_detection")["response"]["body"]


async def test_a_report_type_the_job_did_not_upload_is_none() -> None:
    client = _replay(job_report_sast_missing="").client()
    assert await client.download_job_report(PROJECT, _job_id(), "sast") is None


async def test_a_real_report_is_fetched_parsed_and_redacts_the_planted_key() -> None:
    """End to end on GitLab's own answers: the MR's pipeline → its jobs → the report → the redactor (§3.7)."""
    replay = _replay(pipeline_jobs="", job_report_secret_detection="")
    reports = await fetch_reports(replay.client(), PIPELINE)
    assert reports.secret_report is not None and reports.secret_report.kind == "secret_detection"
    secrets = found_secrets(reports.secret_report)
    key = FINDINGS["planted_key"]
    assert [(s.file, s.line, s.value.reveal()) for s in secrets] == [("settings.py", 1, key)]
    assert key not in Redactor(secrets)(f'AWS_KEY = "{key}"\n')


async def test_discussions_come_with_all_their_notes_plain_comments_included() -> None:
    raw = recorded("discussions_after_first_publish")["response"]["body"]
    discussions = await _replay(discussions_after_first_publish="").client().list_discussions(MR)
    assert [d.discussion_id for d in discussions] == [d["id"] for d in raw]
    assert [d.individual for d in discussions] == [d["individual_note"] for d in raw]
    assert [[n.note_id for n in d.notes] for d in discussions] == [[n["id"] for n in d["notes"]] for d in raw]
    first = discussions[1].notes[0]  # the bot's first finding thread (the first is a system note)
    assert first.author_username == BOT and not first.system
    assert first.created_at is not None and first.created_at.tzinfo is not None


async def test_a_note_says_when_it_was_written() -> None:
    raw = recorded("note_get")["response"]["body"]
    note = await _replay(note_get="").client().get_note(MR, raw["id"])
    assert note is not None and note.created_at is not None
    assert note.created_at.isoformat().startswith(raw["created_at"][:19])


@pytest.mark.parametrize("value", [None, "", "yesterday", 12])
def test_an_unreadable_time_is_none(value: object) -> None:
    from ai_review.adapters.gitlab.client import _time

    assert _time(value) is None


async def test_the_bot_is_the_tokens_owner() -> None:
    assert (await _replay().client().bot()).username == BOT


async def test_a_note_of_its_own_is_posted_on_the_mr() -> None:
    """The reviewer's answer to a comment outside its own threads (user decision 2026-12-20)."""
    replay = _replay(note_create_summary="")
    posted = await replay.client().create_note(MR, "Answer")
    raw = recorded("note_create_summary")["response"]["body"]
    assert posted.note_id == raw["id"]
    request = replay.seen[-1]
    assert request.method == "POST" and request.url.raw_path.decode() == path("note_create_summary")
    assert json.loads(request.content) == {"body": "Answer"}


async def test_a_thread_is_resolved_by_setting_its_state() -> None:
    replay = _replay(discussion_resolve="")
    discussion = path("discussion_resolve").rsplit("/", 1)[-1]
    await replay.client().resolve_discussion(MR, discussion)
    assert replay.seen[-1].method == "PUT" and replay.seen[-1].url.params["resolved"] == "true"


async def test_a_read_only_client_cannot_resolve() -> None:
    client = Replay({}).client().read_only(PROJECT)
    with pytest.raises(GitLabError) as caught:
        await client.resolve_discussion(MR, "d")
    assert caught.value.kind is GitLabErrorKind.NOT_ALLOWED
