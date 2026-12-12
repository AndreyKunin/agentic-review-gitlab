"""U-HTTP layer (test plan §3) and the REST behaviour of F-API-01…08, F-SEC-06/09/10/12, F-CMD-01…03/06…09
(plan step 14; design §5.1-§5.3), in process against the real service, store and gitlab-emu."""

import asyncio
import time
from typing import Any

import httpx
import pytest

from ai_review.domain.review_state import GateDecision, GateOutcome, GateState
from ai_review.ports.state import ReviewKind, ReviewStatus, Trigger
from tests.emulators.gitlab_emu.webhooks import note_payload
from tests.fixtures.samples import MONOREPO_RULES
from tests.support import git_commits
from tests.unit.http.conftest import ADMIN, WEBHOOK_SECRET, Api, blocker


def problem_ok(response: httpx.Response, status: int, name: str) -> dict[str, Any]:
    """An error answer is problem details: media type, fields, and nothing internal (F-API-05)."""
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    body: dict[str, Any] = response.json()
    assert body["type"] == f"/v1/problems/{name}" and body["status"] == status and body["detail"]
    for leak in ("Traceback", "SELECT ", "sqlite", "\\ai_review\\", "/ai_review/", "bot-token", "eyJ"):
        assert leak not in response.text, leak
    return body


# ── gate checks (design §5.3) ────────────────────────────────────────────────


async def test_f_api_01_a_first_gate_check_queues_a_review_and_long_poll_returns_when_ready(api: Api) -> None:
    created = await api.gate_check()
    assert created.status_code == 202, created.text
    body = created.json()
    assert created.headers["location"] == f"/v1/gate-checks/{body['id']}"
    assert (body["decision"], body["status"], body["outcome"]) == ("full_review", "waiting", None)
    assert body["review"]["href"].startswith("/v1/reviews/rev_") and api.notified == [1]

    async def finish_later() -> None:
        await asyncio.sleep(0.5)
        await api.finish_running(GateOutcome.BLOCK, GateState.BLOCKED)

    started = time.monotonic()
    finisher = asyncio.create_task(finish_later())
    polled = await api.client.get(created.headers["location"] + "?wait=10", headers=api.ci())
    await finisher
    assert polled.status_code == 200 and time.monotonic() - started < 3  # as soon as ready, not after 10 s
    final = polled.json()
    assert (final["status"], final["outcome"], final["message"]) == ("finished", "block", "verdict blocked")
    assert final["gate"]["state"] == "blocked" and final["gate"]["mode"] == "blocking"


async def test_a_long_poll_without_a_result_answers_after_its_wait(api: Api) -> None:
    created = (await api.gate_check()).json()
    started = time.monotonic()
    polled = await api.client.get(f"/v1/gate-checks/{created['id']}?wait=1", headers=api.ci())
    assert polled.json()["status"] == "waiting" and 0.9 < time.monotonic() - started < 3
    problem_ok(
        await api.client.get(f"/v1/gate-checks/{created['id']}?wait=61", headers=api.ci()),
        400,
        "invalid-request",
    )


async def test_a_long_poll_ends_at_once_when_the_service_drains(api: Api) -> None:
    """defect (2026-12-11): a restart in place or a shutdown waited for every open long poll to time out
    (F-CFG-01 took 33 s); a draining service answers them at once with the resource as it is."""
    created = (await api.gate_check()).json()
    api.draining[0] = True
    started = time.monotonic()
    polled = await api.client.get(f"/v1/gate-checks/{created['id']}?wait=30", headers=api.ci())
    assert polled.json()["status"] == "waiting" and time.monotonic() - started < 2


async def test_f_gate_03_a_clear_gate_reviews_the_new_commits(api: Api) -> None:
    await api.gate_check()
    await api.finish_running(GateOutcome.PASS, GateState.CLEAR, verdict="passed")
    git_commits.commit(api.world.monorepo.repo, "planted", {"later.txt": "x\n"})
    api.world.emu.state.refresh_head(api.world.mr)
    again = await api.gate_check(job=2)
    assert again.status_code == 202 and again.json()["decision"] == "re_review", again.text


async def test_f_gate_03_until_clear_passes_a_clear_gate_at_once_with_its_message(api: Api) -> None:
    await api.gate_check()
    await api.finish_running(GateOutcome.PASS, GateState.CLEAR, verdict="passed")
    until_clear = MONOREPO_RULES + "triggers:\n  pipeline: until_clear\n"
    git_commits.commit(api.world.monorepo.repo, "main", {"ai-review-rules.yaml": until_clear})
    git_commits.commit(api.world.monorepo.repo, "planted", {"later.txt": "x\n"})
    api.world.emu.state.refresh_head(api.world.mr)  # GitLab's MR head follows the push
    again = await api.gate_check(job=2)
    assert again.status_code == 201
    body = again.json()
    assert (body["decision"], body["outcome"]) == ("not_needed", "pass")
    assert body["message"] == "AI review already passed for this MR; later commits are reviewed on request."
    assert again.headers["location"] == f"/v1/gate-checks/{body['id']}"


async def test_f_gate_12_the_same_commit_reuses_the_outcome(api: Api) -> None:
    await api.gate_check()
    await api.finish_running(GateOutcome.BLOCK, GateState.BLOCKED)
    retry = (await api.gate_check(job=2)).json()
    assert (retry["decision"], retry["outcome"]) == ("reused", "block")
    assert retry["message"] == "This commit was already checked by AI review: blocked."


async def test_a_check_waits_for_the_running_review_and_is_decided_after_it(api: Api) -> None:
    first = (await api.gate_check(job=1)).json()
    retry = await api.gate_check(job=2)  # the job's Retry while the review runs
    assert retry.status_code == 202 and retry.json()["decision"] is None
    await api.finish_running(GateOutcome.PASS, GateState.CLEAR, verdict="passed")
    decider = await api.service.decider_for(api.mr)
    assert decider is not None
    await api.store.decide_waiting_check(api.mr, decider)
    decided = (await api.client.get(f"/v1/gate-checks/{retry.json()['id']}", headers=api.ci())).json()
    assert (decided["decision"], decided["outcome"]) == ("reused", "pass") and first["id"] != decided["id"]


@pytest.mark.parametrize(
    ("labels", "draft", "decision", "outcome", "message"),
    [
        (
            ["ai-review::skip"],
            False,
            "skipped",
            "pass",
            "AI review skipped: this MR has the label ai-review::skip.",
        ),
        ([], True, "draft", "block", "This MR is a draft"),
    ],
)
async def test_skip_label_and_draft(
    api: Api, labels: list[str], draft: bool, decision: str, outcome: str, message: str
) -> None:
    mr = api.new_mr(labels=labels, draft=draft)
    from ai_review.ports.gitlab import MrRef

    response = await api.gate_check(mr=MrRef(api.world.monorepo.id, mr.iid))
    body = response.json()
    assert response.status_code == 201 and (body["decision"], body["outcome"]) == (decision, outcome)
    assert body["message"].startswith(message) and body["review"] is None
    assert (await api.service.mr_gate(MrRef(api.world.monorepo.id, mr.iid))).state is GateState.NONE


async def test_f_proj_a_disabled_project_passes(api: Api) -> None:
    git_commits.commit(
        api.world.monorepo.repo, "main", {"ai-review-rules.yaml": "version: 1\nenabled: false\n"}
    )
    body = (await api.gate_check()).json()
    assert (body["decision"], body["outcome"], body["message"]) == (
        "disabled",
        "pass",
        "AI review is not enabled for this project.",
    )


async def test_an_older_pipeline_is_superseded(api: Api) -> None:
    response = await api.gate_check(head="0" * 40)
    body = response.json()
    assert response.status_code == 201 and (body["decision"], body["outcome"]) == ("superseded", "pass")


async def test_f_fail_08_an_invalid_project_file_is_an_error_that_keeps_the_gate(api: Api) -> None:
    git_commits.commit(
        api.world.monorepo.repo, "main", {"ai-review-rules.yaml": "version: 1\ngate:\n  mode: strict\n"}
    )
    body = (await api.gate_check()).json()
    assert (body["outcome"], body["failure"]["kind"]) == ("error", "invalid_project_file")
    assert body["message"].startswith("⚠️ AI review not run: ai-review-rules.yaml line 3: 'gate.mode'")
    assert "fix ai-review-rules.yaml" in body["failure"]["retry"]["how"]
    note = await api.service.gitlab.find_summary_note(api.mr)
    assert note is not None and "AI review not run" in note.body
    assert (await api.service.mr_gate(api.mr)).state is GateState.NONE and api.notified == []


async def test_f_api_08_report_contents_are_not_accepted_and_a_large_body_is_413(api: Api) -> None:
    """The reports stay in GitLab (design §3.7, §5.3): a request that carries them is invalid."""
    response = await api.gate_check(
        analyser_reports=[{"kind": "sast", "format": "gitlab-sast", "content": {"vulnerabilities": []}}]
    )
    body = problem_ok(response, 400, "invalid-request")
    assert {e["pointer"] for e in body["errors"]} == {"/analyser_reports"}
    problem_ok(await api.gate_check(note="x" * (64 * 1024)), 413, "request-too-large")
    assert await api.store.list_reviews() == [] and api.notified == []


async def test_the_review_of_a_gate_check_keeps_only_its_pipeline(api: Api) -> None:
    body = (await api.gate_check(job=3)).json()
    review = await api.store.get_review(body["review"]["id"])
    assert review is not None and review.pipeline is not None
    assert (review.pipeline.project_id, review.pipeline.pipeline_id) == (api.world.monorepo.id, 103)
    assert set(review.effective_config) == {"review", "gate"}  # no reports, so no secret values stored
    assert review.effective_config["review"]["full"] is True  # a full review: the gate was none


async def test_an_invalid_body_lists_its_errors(api: Api) -> None:
    response = await api.client.post(
        f"/v1/projects/{api.mr.project_id}/merge-requests/{api.mr.mr_iid}/gate-checks",
        json={"head_sha": "nothex", "pipeline_id": 0},
        headers=api.ci(),
    )
    body = problem_ok(response, 400, "invalid-request")
    pointers = {e["pointer"] for e in body["errors"]}
    assert {"/head_sha", "/pipeline_id", "/job_id"} <= pointers


async def test_unknown_resources_are_404_problems(api: Api) -> None:
    problem_ok(await api.client.get("/v1/gate-checks/gc_none", headers=api.admin()), 404, "not-found")
    problem_ok(await api.client.get("/v1/reviews/rev_none", headers=api.admin()), 404, "not-found")
    problem_ok(await api.client.get("/v1/nothing", headers=api.admin()), 404, "not-found")
    problem_ok(await api.client.delete("/v1/reviews", headers=api.admin()), 405, "method-not-allowed")


async def test_the_mr_gate(api: Api) -> None:
    check = (await api.gate_check()).json()
    review_id = await api.finish_running(GateOutcome.BLOCK, GateState.BLOCKED)
    gate = (
        await api.client.get(
            f"/v1/projects/{api.mr.project_id}/merge-requests/{api.mr.mr_iid}/gate", headers=api.ci()
        )
    ).json()
    assert (gate["state"], gate["decided_by"], gate["last_review"]) == ("blocked", check["id"], review_id)
    blocker_id, _ = blocker()  # the finding the blocked gate was set by (conftest)
    assert gate["since"] is not None and gate["blocking_findings"] == [blocker_id]


async def test_the_gate_survives_losing_the_database(api: Api, tmp_path: Any) -> None:
    """The gate is the summary note's: a service with an empty database decides from GitLab alone."""
    from ai_review.adapters.state.sqlite import SqliteStateStore
    from ai_review.application.service import ReviewService
    from ai_review.ports.state import NewConfigRevision

    await api.gate_check()
    await api.finish_running(GateOutcome.BLOCK, GateState.BLOCKED)
    async with SqliteStateStore(tmp_path / "empty.db") as empty:
        await empty.add_config_revision(NewConfigRevision(content_sha256="0" * 64, submitted_by="seed"))
        await empty.activate_config_revision(1)
        fresh = ReviewService(store=empty, gitlab=api.service.gitlab, mr_state=api.service.mr_state,
                              settings=api.service.settings)  # fmt: skip
        gate = await fresh.mr_gate(api.mr)
        assert (gate.state, gate.gate_sha) == (GateState.BLOCKED, api.head)
        from ai_review.application.service import GateCheckRequest

        check = await fresh.create_gate_check(
            GateCheckRequest(mr=api.mr, head_sha=api.head, pipeline_id=200, job_id=9,
                             pipeline_project_id=api.mr.project_id)
        )  # fmt: skip
        assert (check.decision, check.outcome) == (GateDecision.REUSED, GateOutcome.BLOCK)


# ── authentication (F-API-02, F-API-07, F-SEC-12) ────────────────────────────


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 401),
        ({"Authorization": "Basic abc"}, 401),
        ({"Authorization": "Bearer eyJ.not.ajwt"}, 401),
    ],
    ids=["missing", "not-bearer", "garbage"],
)
async def test_missing_or_malformed_credentials_are_401(
    api: Api, headers: dict[str, str], status: int
) -> None:
    problem_ok(await api.gate_check(headers=headers), status, "unauthorized")


@pytest.mark.parametrize(
    ("options", "detail"),
    [
        ({"audience": "someone-else"}, "audience"),
        ({"now": time.time() - 3600}, "expired"),
        ({"signing": "none"}, "RS256"),
        ({"signing": "stranger"}, "The ID token is not valid."),  # same key id, another key: bad signature
    ],
    ids=["wrong-audience", "expired", "unsigned", "foreign-key"],
)
async def test_f_api_02_bad_id_tokens_are_401(api: Api, options: dict[str, object], detail: str) -> None:
    body = problem_ok(await api.gate_check(headers=api.ci(**options)), 401, "unauthorized")
    assert detail in str(body["detail"])


async def test_f_api_02_a_token_for_another_project_is_403(api: Api) -> None:
    other = api.world.emu.state.add_project("grp/other", api.world.monorepo.repo)
    problem_ok(await api.gate_check(headers=api.ci(project_id=other.id)), 403, "forbidden")
    assert await api.store.list_reviews() == []


async def test_f_sec_09_and_12_fork_tokens(api: Api) -> None:
    from ai_review.ports.gitlab import MrRef

    mr = api.new_mr(fork=True)
    ref = MrRef(api.world.monorepo.id, mr.iid)
    fork_id = mr.source_project_id
    head = api.world.emu.state.shas(mr)[2]
    passed = await api.gate_check(mr=ref, head=head, headers=api.ci(project_id=fork_id, sha=head))
    body = passed.json()
    assert passed.status_code == 201 and (body["decision"], body["outcome"]) == ("fork", "pass")
    assert body["message"].startswith("MRs from forks are reviewed on request")  # on_request: no review
    stale = await api.gate_check(mr=ref, head=head, headers=api.ci(project_id=fork_id, sha="1" * 40))
    problem_ok(stale, 403, "forbidden")  # the fork's token for another commit
    stranger = api.world.emu.state.add_project("x/unrelated", api.world.monorepo.repo)
    problem_ok(
        await api.gate_check(mr=ref, head=head, headers=api.ci(project_id=stranger.id, sha=head)),
        403,
        "forbidden",
    )


async def test_f_api_07_admin_endpoints_need_an_admin(api: Api) -> None:
    problem_ok(await api.client.get("/v1/reviews", headers=api.admin("dev")), 403, "forbidden")
    problem_ok(await api.client.get("/v1/reviews", headers=api.ci()), 403, "forbidden")
    problem_ok(
        await api.client.get("/v1/reviews", headers={"Authorization": "Bearer wrong-token"}),
        401,
        "unauthorized",
    )
    assert (await api.client.get("/v1/reviews", headers=api.admin())).status_code == 200


# ── idempotency (F-API-03) ───────────────────────────────────────────────────


async def test_f_api_03_idempotency_keys(api: Api) -> None:
    headers = {**api.ci(), "Idempotency-Key": "job-5521873"}
    first = await api.gate_check(headers=headers)
    again = await api.gate_check(headers=headers)
    assert (again.status_code, again.json()["id"]) == (first.status_code, first.json()["id"])
    assert len(await api.store.list_reviews()) == 1
    problem_ok(await api.gate_check(headers=headers, job=2), 422, "idempotency-key-reused")
    other_caller = {**api.admin(), "Idempotency-Key": "job-5521873"}
    review = await api.client.post(
        "/v1/reviews",
        json={"project_id": api.mr.project_id, "merge_request_iid": api.mr.mr_iid},
        headers=other_caller,
    )
    assert review.status_code == 200  # a different caller: its own key space (the MR's active review)


# ── reviews (design §5.3) ────────────────────────────────────────────────────


async def test_on_demand_reviews(api: Api) -> None:
    body = {"project_id": api.mr.project_id, "merge_request_iid": api.mr.mr_iid, "head_sha": api.head}
    created = await api.client.post("/v1/reviews", json=body, headers=api.ci())
    assert created.status_code == 202 and created.headers["location"] == f"/v1/reviews/{created.json()['id']}"
    view = created.json()
    assert (view["kind"], view["status"], view["requested_by"]) == (
        "on_demand",
        "queued",
        f"project:{api.mr.project_id}",
    )
    again = await api.client.post("/v1/reviews", json={**body, "full": True}, headers=api.admin())
    assert again.status_code == 200 and again.json()["id"] == view["id"]  # F-SEC-06: the active one
    problem_ok(
        await api.client.post("/v1/reviews", json={**body, "head_sha": "2" * 40}, headers=api.ci()),
        409,
        "conflict",
    )


async def test_an_on_demand_review_of_a_forbidden_project_is_422(api: Api) -> None:
    git_commits.commit(
        api.world.monorepo.repo,
        "main",
        {"ai-review-rules.yaml": "version: 1\nexternal_processing: forbidden\n"},
    )
    response = await api.client.post(
        "/v1/reviews",
        json={"project_id": api.mr.project_id, "merge_request_iid": api.mr.mr_iid},
        headers=api.ci(),
    )
    body = problem_ok(response, 422, "review-not-allowed")
    assert body["detail"] == "AI review is not allowed for this project."


async def test_a_review_resource_shows_steps_usage_and_failure(api: Api) -> None:
    from ai_review.ports.state import AttemptOutcome, ReviewOutcome, StepRecord, StepStatus

    created = (
        await api.client.post(
            "/v1/reviews",
            json={"project_id": api.mr.project_id, "merge_request_iid": api.mr.mr_iid},
            headers=api.admin(),
        )
    ).json()
    attempt = await api.store.start_next_attempt(5, "2026-11-29", None)
    assert attempt is not None
    await api.store.save_step(
        created["id"],
        StepRecord(
            step="triage", part_no=0, attempt_no=1, status=StepStatus.SUCCEEDED, input_digest="d", output={}
        ),
    )
    await api.store.finish_attempt(
        created["id"],
        ReviewOutcome(
            attempt=AttemptOutcome.FAILED,
            verdict="error",
            failure={
                "kind": "provider_unavailable",
                "step": "review",
                "batch": None,
                "provider": "anthropic",
                "detail": None,
            },
        ),
    )
    view = (await api.client.get(f"/v1/reviews/{created['id']}?wait=1", headers=api.ci())).json()
    assert view["status"] == "failed" and view["steps"] == [{"name": "triage", "status": "succeeded"}]
    assert view["failure"]["message"].startswith(
        "⚠️ AI review could not finish: the model provider (anthropic)"
    )
    assert view["failure"]["retry"]["how"] == "comment /ai-review retry, or retry the CI job"
    assert view["usage"] == {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
    retried = await api.client.post(f"/v1/reviews/{created['id']}/attempts", headers=api.admin())
    assert retried.status_code == 202 and retried.json()["status"] == "queued"
    problem_ok(
        await api.client.post(f"/v1/reviews/{created['id']}/attempts", headers=api.admin()), 409, "conflict"
    )
    problem_ok(await api.client.post("/v1/reviews/rev_none/attempts", headers=api.admin()), 404, "not-found")


async def test_f_api_04_reviews_are_listed_page_by_page(api: Api) -> None:
    from ai_review.ports.gitlab import MrRef

    for _ in range(5):
        mr = api.new_mr()
        await api.client.post(
            "/v1/reviews",
            json={"project_id": api.mr.project_id, "merge_request_iid": mr.iid},
            headers=api.admin(),
        )
    seen: list[str] = []
    cursor = None
    while True:
        params = {"limit": "2", "project_id": str(api.mr.project_id)} | ({"cursor": cursor} if cursor else {})
        page = (await api.client.get("/v1/reviews", params=params, headers=api.admin())).json()
        seen += [r["id"] for r in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == len(set(seen)) == 5
    problem_ok(await api.client.get("/v1/reviews?limit=101", headers=api.admin()), 400, "invalid-request")
    queued = (await api.client.get("/v1/reviews?status=queued&limit=100", headers=api.admin())).json()
    assert len(queued["items"]) == 5 and queued["next_cursor"] is None
    _ = MrRef


# ── GitLab events (F-CMD-01…03, 06…09; F-SEC-10) ─────────────────────────────


async def test_f_cmd_01_and_02_comments_start_on_demand_reviews(api: Api) -> None:
    assert (await api.comment("/ai-review")).status_code == 202
    (review,) = await api.store.list_reviews()
    assert (review.kind, review.requested_by) == (ReviewKind.ON_DEMAND, "dev")
    assert (await api.service.mr_gate(api.mr)).state is GateState.NONE  # never changes the gate
    await api.comment("/ai-review full", uuid="00000000-0000-0000-0000-000000000002")
    assert api.replies() == ["An AI review of this MR is already running; its result will appear here."]


async def test_a_full_review_comment(api: Api) -> None:
    await api.comment("/ai-review full")
    (review,) = await api.store.list_reviews()
    assert review.kind is ReviewKind.ON_DEMAND_FULL


async def test_f_cmd_06_a_reporter_is_refused_politely(api: Api) -> None:
    await api.comment("/ai-review", who="reporter")
    assert await api.store.list_reviews() == []
    assert api.replies() == [
        "Only members of this project with the Developer role or higher can use the `ai-review` commands."
    ]


async def test_f_cmd_07_an_unknown_command_gets_help(api: Api) -> None:
    await api.comment("/ai-review please")
    assert (
        api.replies()[0].startswith("Unknown `ai-review` command.") and await api.store.list_reviews() == []
    )


def _open_threads(api: Api) -> list[str]:
    """Discussions that can be resolved and are not: they hold a merge back where all threads must be."""
    return [d.id for d in api.world.mr.discussions if not d.individual and any(
        n.resolvable and not n.resolved for n in d.notes)]  # fmt: skip


@pytest.mark.parametrize("body", ["/ai-review please", "/ai-review retry"])
async def test_a_reply_to_a_plain_comment_does_not_leave_an_open_thread(api: Api, body: str) -> None:
    """GitLab turns a plain comment into an unresolved thread when someone replies (checked on 19.6.2): the
    bot's reply must not hold the merge back, so it resolves the thread it made (design §5.3)."""
    await api.comment(body)
    assert len(api.replies()) == 1
    assert _open_threads(api) == []


async def test_a_reply_inside_a_persons_thread_leaves_it_as_it_was(api: Api) -> None:
    state = api.world.emu.state
    person = next(u for u in state.users.values() if u.username == "dev")
    from tests.emulators.gitlab_emu.model import Note

    thread, _ = state.add_note(api.world.mr, "Is this right?", person, individual=False)
    command = Note(id=state.ids.next("note"), body="/ai-review please", author=person)
    state.reply(thread, command)
    payload = note_payload(state, api.world.monorepo, api.world.mr, thread, command, person)
    await api.deliver(payload)
    assert len(api.replies()) == 1 and _open_threads(api) == [thread.id]


async def test_f_cmd_08_the_same_delivery_is_processed_once(api: Api) -> None:
    await api.comment("/ai-review", uuid="00000000-0000-0000-0000-00000000000a")
    await api.comment("/ai-review", uuid="00000000-0000-0000-0000-00000000000a")
    assert len(await api.store.list_reviews()) == 1 and api.replies() == []  # the second did nothing at all


def _fault(api: Api, method: str, path: str, status: int = 503, times: int = 99) -> None:
    import re

    from tests.emulators.gitlab_emu.state import Fault

    api.world.emu.state.faults.append(
        Fault(method=method, path=re.compile(path), status=status, remaining=times)
    )


async def test_a_comment_gitlab_cannot_give_back_stays_pending_and_is_handled_later(api: Api) -> None:
    """GitLab keeps the comment; the service only points at it until it is handled (design §5.3)."""
    _fault(api, "GET", r".*/notes/\d+$", times=3)  # the client tries 3 times: one round fails
    assert (await api.comment("/ai-review")).status_code == 202
    assert await api.store.list_reviews() == []
    (pending,) = await api.store.pending_events(10)
    assert (pending.mr, pending.note_id) == (api.mr, api.world.mr.discussions[-1].notes[0].id)
    assert await api.service.handle_pending() == 1  # GitLab answers again
    (review,) = await api.store.list_reviews()
    assert review.requested_by == "dev" and await api.store.pending_events(10) == []


async def test_a_comment_left_pending_by_a_restart_is_handled_by_the_next_service(
    api: Api, tmp_path: Any
) -> None:
    from ai_review.application.service import NoteEvent, ReviewService

    state = api.world.emu.state
    dev = next(u for u in state.users.values() if u.username == "dev")
    discussion, note = state.add_note(api.world.mr, "/ai-review full", dev, individual=True)
    event = NoteEvent(
        mr=api.mr, discussion_id=discussion.id, note_id=note.id, user_id=0, username="?", text=""
    )
    assert await api.service.receive_comment("uuid-before-the-crash", event)  # recorded, then the crash
    restarted = ReviewService(store=api.store, gitlab=api.service.gitlab, mr_state=api.service.mr_state,
                              settings=api.service.settings)  # fmt: skip
    stop = asyncio.Event()
    loop = asyncio.create_task(restarted.run_comments(stop.is_set, poll_s=0.25))
    for _ in range(100):
        if await api.store.list_reviews():
            break
        await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(loop, 5)
    (review,) = await api.store.list_reviews()
    # author and text come from GitLab, not from what the webhook said
    assert (review.kind, review.requested_by) == (ReviewKind.ON_DEMAND_FULL, "dev")


async def test_a_comment_deleted_or_edited_before_it_is_handled_is_ignored(api: Api) -> None:
    from ai_review.application.service import NoteEvent
    from ai_review.ports.state import EventOutcome

    state = api.world.emu.state
    dev = next(u for u in state.users.values() if u.username == "dev")
    gone, gone_note = state.add_note(api.world.mr, "/ai-review", dev, individual=True)
    edited, edited_note = state.add_note(api.world.mr, "/ai-review", dev, individual=True)
    for uuid, d, n in (("u-gone", gone, gone_note), ("u-edited", edited, edited_note)):
        await api.service.receive_comment(
            uuid,
            NoteEvent(mr=api.mr, discussion_id=d.id, note_id=n.id, user_id=dev.id, username="dev", text=""),
        )
    api.world.mr.discussions.remove(gone)  # the person deleted the comment
    edited_note.body = "never mind"  # or edited it
    assert await api.service.handle_pending() == 2
    assert await api.store.list_reviews() == [] and api.replies() == []

    def outcomes() -> list[str]:
        return [r[0] for r in api.store._db.execute("SELECT outcome FROM gitlab_events ORDER BY event_uuid")]

    assert await api.store._run(outcomes) == [EventOutcome.IGNORED.value] * 2


async def test_f_cmd_09_a_wrong_secret_is_401_and_nothing_happens(api: Api) -> None:
    problem_ok(await api.comment("/ai-review", token="wrong"), 401, "unauthorized")
    assert await api.store.list_reviews() == []


async def test_other_events_and_comments_are_ignored(api: Api) -> None:
    response = await api.client.post(
        "/v1/gitlab-events",
        json={"object_kind": "push"},
        headers={"X-Gitlab-Event": "Push Hook", "X-Gitlab-Token": WEBHOOK_SECRET},
    )
    assert response.status_code == 204
    assert (
        await api.comment("Looks good to me", uuid="00000000-0000-0000-0000-0000000000b1")
    ).status_code == 204
    assert (
        await api.comment("/ai-reviewer please", uuid="00000000-0000-0000-0000-0000000000b2")
    ).status_code == 204
    asked = await api.comment("/ai-review ask why?", uuid="00000000-0000-0000-0000-0000000000b3")
    assert asked.status_code == 202  # questions: plan step 15
    assert await api.store.list_reviews() == [] and api.replies() == []


async def test_retry_by_comment(api: Api) -> None:
    await api.comment("/ai-review retry")
    assert api.replies() == ["Nothing to retry: the last AI review of this MR did not fail."]
    created = await api.service.create_review(
        __import__("ai_review.application.service", fromlist=["x"]).ReviewRequest(
            mr=api.mr, head_sha=None, full=False, trigger=Trigger.ADMIN, requested_by=ADMIN
        )
    )
    attempt = await api.store.start_next_attempt(5, "2026-11-29", None)
    assert attempt is not None
    from ai_review.ports.state import AttemptOutcome, ReviewOutcome

    await api.store.finish_attempt(
        created.id,
        ReviewOutcome(attempt=AttemptOutcome.FAILED, verdict="error", failure={"kind": "internal"}),
    )
    await api.comment("/ai-review retry", uuid="00000000-0000-0000-0000-000000000003")
    review = await api.store.get_review(created.id)
    assert review is not None and review.status is ReviewStatus.QUEUED


async def test_f_sec_10_a_fork_mr_is_reviewed_when_a_developer_asks_and_never_by_others(api: Api) -> None:
    mr = api.new_mr(fork=True)
    await api.comment("/ai-review", mr=mr)
    (review,) = await api.store.list_reviews()
    assert review.kind is ReviewKind.ON_DEMAND  # advisory: on-demand reviews never change the gate
    await api.comment("/ai-review", who="outsider", mr=mr, uuid="00000000-0000-0000-0000-000000000004")
    assert len(await api.store.list_reviews()) == 1 and "Developer role" in api.replies(mr)[-1]


# ── documents and probes (F-API-06) ──────────────────────────────────────────


async def test_f_api_06_openapi_lists_every_endpoint(api: Api) -> None:
    document = (await api.client.get("/v1/openapi.json")).json()
    assert document["openapi"].startswith("3.1")
    paths = document["paths"]
    expected = {
        ("post", "/v1/projects/{project_id}/merge-requests/{mr_iid}/gate-checks"),
        ("get", "/v1/gate-checks/{check_id}"),
        ("get", "/v1/projects/{project_id}/merge-requests/{mr_iid}/gate"),
        ("post", "/v1/reviews"),
        ("get", "/v1/reviews/{review_id}"),
        ("get", "/v1/reviews"),
        ("post", "/v1/reviews/{review_id}/attempts"),
        ("post", "/v1/gitlab-events"),
    }
    assert {(m, p) for p, ops in paths.items() for m in ops} >= expected


async def test_probes(api: Api) -> None:
    assert (await api.client.get("/healthz")).json() == {"status": "ok"}
    assert (await api.client.get("/readyz")).status_code == 200
    api.ready[0] = False
    problem_ok(await api.client.get("/readyz"), 503, "not-ready")


async def test_f_api_05_an_unexpected_error_shows_only_a_reference(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(review_id: str) -> object:
        raise RuntimeError("SELECT * FROM reviews -- /ai_review/adapters/state/sqlite.py bot-token")

    monkeypatch.setattr(api.service, "get_review", broken)
    body = problem_ok(await api.client.get("/v1/reviews/rev_x", headers=api.admin()), 500, "internal-error")
    assert str(body["detail"]).startswith("Internal error (reference req_")


def test_decisions_are_the_designs() -> None:
    assert {d.value for d in GateDecision} >= {"fork", "skipped", "draft", "superseded", "not_needed"}
