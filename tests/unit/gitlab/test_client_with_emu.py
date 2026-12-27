"""The GitLab client against gitlab-emu: one batch review; threads updated, not repeated (§3.6)."""

import re

import httpx
import pytest

from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.domain.fingerprints import FindingId
from ai_review.domain.review_state import (
    SUMMARY_MARKER,
    GateState,
    ReviewState,
    StateBlockFound,
    finding_marker,
)
from ai_review.ports.gitlab import (
    DEVELOPER,
    MAINTAINER,
    REPORTER,
    GitLabError,
    GitLabErrorKind,
    LinePosition,
    NewThread,
    Reply,
)
from tests.emulators.gitlab_emu.state import Fault
from tests.support.gitlab_world import BASE, World, client_for

A, B, C = FindingId("F-aaaaaaaa"), FindingId("F-bbbbbbbb"), FindingId("F-cccccccc")


def _body(finding: FindingId, text: str = "Finding") -> str:
    return f"{text}\n\n{finding_marker(finding)}"


# exports.py on `planted`: line 2 is the added `user_id = request.query_params[...]`
ON_LINE = LinePosition(
    new_path="services/pipeline/routes/exports.py", old_path="services/pipeline/routes/exports.py", new_line=2
)


async def _refs(gitlab: GitLabClient, world: World):  # type: ignore[no-untyped-def]
    snapshot = await gitlab.get_merge_request(world.ref)
    assert snapshot.diff_refs is not None
    return snapshot.diff_refs


async def _inspect(world: World) -> dict:  # type: ignore[type-arg]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=world.emu.control), base_url="http://ctl"
    ) as ctl:
        response = await ctl.get(f"/_emu/merge_requests/{world.monorepo.path}/{world.mr.iid}")
        return response.json()  # type: ignore[no-any-return]


# ── reading ──────────────────────────────────────────────────────────────────


async def test_merge_request_from_the_emulator(gitlab: GitLabClient, world: World) -> None:
    snapshot = await gitlab.get_merge_request(world.ref)
    base, start, head = world.emu.state.shas(world.mr)
    assert snapshot.diff_refs is not None
    assert (snapshot.diff_refs.base_sha, snapshot.diff_refs.start_sha, snapshot.diff_refs.head_sha) == (
        base,
        start,
        head,
    )
    assert (snapshot.head_sha, snapshot.target_branch, snapshot.from_fork) == (head, "main", False)


async def test_project_by_path(gitlab: GitLabClient, world: World) -> None:
    assert await gitlab.project_id("grp/sample-monorepo") == world.monorepo.id
    assert await gitlab.project_id(str(world.monorepo.id)) == world.monorepo.id


async def test_files_on_target_and_source_branch(gitlab: GitLabClient, world: World) -> None:
    rules = await gitlab.read_repository_file(world.monorepo.id, "ai-review-rules.yaml", "main")
    assert rules is not None and b"components:" in rules
    planted = await gitlab.read_repository_file(world.monorepo.id, "services/pipeline/db.py", "planted")
    assert planted is not None and b"+ user_id +" in planted
    assert await gitlab.read_repository_file(world.monorepo.id, "nope.txt", "main") is None


async def test_tree_with_depth(gitlab: GitLabClient, world: World) -> None:
    entries = {e.path: e.kind for e in await gitlab.get_repository_tree(world.monorepo.id, "main", depth=3)}
    assert entries["services"] == "tree" and entries["ai-review-rules.yaml"] == "blob"
    assert "services/pipeline/routes" in entries and "services/pipeline/routes/exports.py" not in entries


async def test_member_access_levels(gitlab: GitLabClient, world: World) -> None:
    users = {u.username: u.id for u in world.emu.state.users.values()}
    assert await gitlab.get_member_access_level(world.monorepo.id, users["dev"]) == DEVELOPER
    assert await gitlab.get_member_access_level(world.monorepo.id, users["reporter"]) == REPORTER
    assert await gitlab.get_member_access_level(world.monorepo.id, users["maintainer"]) == MAINTAINER
    assert await gitlab.get_member_access_level(world.monorepo.id, users["outsider"]) == 0


# ── publishing ───────────────────────────────────────────────────────────────


async def test_one_batch_with_a_line_thread_and_an_mr_thread(gitlab: GitLabClient, world: World) -> None:
    refs = await _refs(gitlab, world)
    result = await gitlab.publish_review(
        world.ref, refs, [NewThread(A, _body(A), ON_LINE), NewThread(B, _body(B), None)]
    )
    assert (result.threads, result.replies, result.moved_to_mr) == (2, 0, ())
    threads = {t.finding_id: t for t in await gitlab.list_bot_threads(world.ref)}
    assert set(threads) == {A, B}
    assert threads[A].has_position and not threads[B].has_position
    calls = [c for c in world.emu.state.calls if c["path"].endswith("bulk_publish")]
    assert len(calls) == 1  # one review, one notification
    assert (await _inspect(world))["drafts"] == []


async def test_reply_and_resolve_then_reopen(gitlab: GitLabClient, world: World) -> None:
    refs = await _refs(gitlab, world)
    await gitlab.publish_review(world.ref, refs, [NewThread(A, _body(A), ON_LINE)])
    (thread,) = await gitlab.list_bot_threads(world.ref)
    await gitlab.publish_review(
        world.ref, refs, [Reply(thread.discussion_id, "✅ Fixed in abc1234", resolve=True)]
    )
    (fixed,) = await gitlab.list_bot_threads(world.ref)
    assert (fixed.resolved, fixed.resolved_by) == (True, "ai-review-bot")
    result = await gitlab.publish_review(
        world.ref, refs, [Reply(thread.discussion_id, "Reappeared in def5678", reopen=True)]
    )
    assert result.reopened == (thread.discussion_id,)
    (again,) = await gitlab.list_bot_threads(world.ref)
    assert again.resolved is False
    bodies = [n["body"] for n in (await _inspect(world))["discussions"][0]["notes"]]
    assert bodies[1:] == ["✅ Fixed in abc1234", "Reappeared in def5678"]


async def test_a_line_gitlab_will_not_place_is_posted_on_the_mr_instead(
    gitlab: GitLabClient, world: World
) -> None:
    # Recorded GitLab behaviour: bulk publish says 204 and silently keeps such a draft.
    refs = await _refs(gitlab, world)
    outside = LinePosition(
        new_path="services/pipeline/routes/exports.py",
        old_path="services/pipeline/routes/exports.py",
        new_line=999,
    )
    result = await gitlab.publish_review(
        world.ref, refs, [NewThread(A, _body(A), outside), NewThread(C, _body(C), ON_LINE)]
    )
    assert result.moved_to_mr == (A,)
    threads = {t.finding_id: t for t in await gitlab.list_bot_threads(world.ref)}
    assert set(threads) == {A, C}
    assert not threads[A].has_position and threads[C].has_position
    assert (await _inspect(world))["drafts"] == []


async def test_drafts_that_never_publish_are_an_error_not_silence(
    gitlab: GitLabClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    refs = await _refs(gitlab, world)
    monkeypatch.setattr(world.emu.state, "publish", lambda mr, author: None)  # GitLab keeps every draft
    with pytest.raises(GitLabError) as caught:
        await gitlab.publish_review(world.ref, refs, [NewThread(B, _body(B), None)])
    assert caught.value.kind is GitLabErrorKind.PUBLISH_INCOMPLETE


async def test_a_failed_publish_retried_leaves_no_duplicates(gitlab: GitLabClient, world: World) -> None:
    # F-THR-05 in miniature: the bulk publish fails once; the retry deletes the leftover drafts first.
    import re

    from tests.emulators.gitlab_emu.state import Fault

    refs = await _refs(gitlab, world)
    world.emu.state.faults.append(
        Fault(method="POST", path=re.compile("bulk_publish$"), status=500, remaining=1)
    )
    items = [NewThread(A, _body(A), ON_LINE), NewThread(B, _body(B), None)]
    with pytest.raises(GitLabError):
        await gitlab.publish_review(world.ref, refs, items)
    assert len((await _inspect(world))["drafts"]) == 2  # left behind by the failed attempt
    await gitlab.publish_review(world.ref, refs, items)
    assert sorted(t.finding_id for t in await gitlab.list_bot_threads(world.ref)) == [A, B]
    assert (await _inspect(world))["drafts"] == []


async def test_nothing_to_publish_makes_no_review(gitlab: GitLabClient, world: World) -> None:
    result = await gitlab.publish_review(world.ref, await _refs(gitlab, world), [])
    assert (result.threads, result.replies) == (0, 0)
    assert not [c for c in world.emu.state.calls if c["path"].endswith("bulk_publish")]


# ── summary note, threads of people ──────────────────────────────────────────


async def test_summary_note_is_posted_anew_at_the_end_of_the_mr(gitlab: GitLabClient, world: World) -> None:
    """Every save posts the note again and deletes the old one, so it is the MR's newest comment and GitLab's
    pagination does not hide it among many threads (user decision 2026-12-25; it was edited in place)."""
    state = ReviewState(gate=GateState.BLOCKED, gate_sha="a" * 7, last_reviewed_sha="a" * 7, findings={})
    first = await gitlab.upsert_summary_note(world.ref, "### 🤖 AI review — first", state)
    dev = next(u for u in world.emu.state.users.values() if u.username == "dev")
    world.emu.state.add_note(world.mr, "a person's comment after the review", dev, individual=True)
    second = await gitlab.upsert_summary_note(world.ref, "### 🤖 AI review — second", ReviewState.empty())
    assert first.note_id != second.note_id
    bodies = [n.body for d in world.mr.discussions for n in d.notes if not n.system]
    assert bodies[-1].endswith("second") and not [b for b in bodies if b.endswith("first")]
    note = await gitlab.find_summary_note(world.ref)
    assert note is not None and note.note_id == second.note_id
    assert note.state == StateBlockFound(state=ReviewState.empty())


async def _replied_summary(http: httpx.AsyncClient, gitlab: GitLabClient, world: World) -> tuple[int, str]:
    """A summary note a person replied under: its note id and discussion id."""
    first = await gitlab.upsert_summary_note(world.ref, "### 🤖 AI review — first", ReviewState.empty())
    (discussion,) = [
        d
        for d in await gitlab.list_discussions(world.ref)
        if any(n.note_id == first.note_id for n in d.notes)
    ]
    await client_for(http, "dev").reply_in_discussion(
        world.ref, discussion.discussion_id, "why is this high?"
    )
    return first.note_id, discussion.discussion_id


@pytest.mark.parametrize("shown", [True, False])
async def test_a_summary_note_with_replies_becomes_a_resolved_stub(
    http: httpx.AsyncClient, gitlab: GitLabClient, world: World, shown: bool
) -> None:
    """GitLab 19.6.2 keeps the replies when the note they answer is deleted, as an unresolved thread that
    holds the merge back (probed 2026-12-25). So a note with replies is not deleted: it becomes one line
    pointing at the new note, without the summary's marker and state, and its thread is resolved."""
    old_id, discussion_id = await _replied_summary(http, gitlab, world)
    new = await gitlab.upsert_summary_note(
        world.ref, "### 🤖 AI review — second", ReviewState.empty(), shown=shown
    )
    (discussion,) = [d for d in world.mr.discussions if d.id == discussion_id]
    stub, reply = discussion.notes
    assert stub.id == old_id and SUMMARY_MARKER not in stub.body and "ai-review:state" not in stub.body
    assert reply.body == "why is this high?" and all(n.resolved for n in discussion.notes)
    if shown:
        assert f"#note_{new.note_id}" in stub.body
        found = await gitlab.find_summary_note(world.ref)
        assert found is not None and found.note_id == new.note_id and found.body.endswith("second")
    else:
        assert "nothing is open" in stub.body.lower()
    summaries = [n for d in world.mr.discussions for n in d.notes if SUMMARY_MARKER in n.body]
    assert len(summaries) == (1 if shown else 0)


async def test_a_summary_note_left_by_an_interrupted_save_newest_wins_then_one_is_left(
    gitlab: GitLabClient, world: World
) -> None:
    """A save that stopped after posting the new note and before deleting the old one leaves two: the newest
    holds the newest state, and the next save leaves one."""
    await gitlab.upsert_summary_note(world.ref, "old", ReviewState.empty())
    old = await gitlab.find_summary_note(world.ref)
    assert old is not None
    bot = next(u for u in world.emu.state.users.values() if u.username == "ai-review-bot")
    world.emu.state.add_note(world.mr, old.body.replace("\nold", "\nnew"), bot, individual=True)
    found = await gitlab.find_summary_note(world.ref)
    assert found is not None and found.body.endswith("new")
    await gitlab.upsert_summary_note(world.ref, "third", ReviewState.empty())
    summaries = [n.body for d in world.mr.discussions for n in d.notes if SUMMARY_MARKER in n.body]
    assert len(summaries) == 1 and summaries[0].endswith("third")


async def test_a_stub_whose_resolve_failed_is_resolved_by_the_next_save(
    http: httpx.AsyncClient, gitlab: GitLabClient, world: World
) -> None:
    """The review of the Tier 3 MR, 2026-12-25: the note was rewritten before its thread was resolved, so
    when resolving failed no later save found the note again and its thread stayed open for good."""
    _, discussion_id = await _replied_summary(http, gitlab, world)
    world.emu.state.faults.append(Fault("PUT", re.compile(r"/discussions/"), 500, 3))
    await gitlab.upsert_summary_note(world.ref, "second", ReviewState.empty())
    await gitlab.upsert_summary_note(world.ref, "third", ReviewState.empty())
    (discussion,) = [d for d in world.mr.discussions if d.id == discussion_id]
    assert all(n.resolved for n in discussion.notes) and SUMMARY_MARKER not in discussion.notes[0].body
    summaries = [n.body for d in world.mr.discussions for n in d.notes if SUMMARY_MARKER in n.body]
    assert len(summaries) == 1 and summaries[0].endswith("third")


async def test_posting_the_summary_note_is_retried_after_a_short_error(
    gitlab: GitLabClient, world: World
) -> None:
    """The review of the Tier 3 MR, 2026-12-25: the note was edited in place with retries; posted anew, it
    had one attempt, so one 500 failed a review whose threads were posted."""
    await gitlab.upsert_summary_note(world.ref, "first", ReviewState.empty())
    world.emu.state.faults.append(Fault("POST", re.compile(r"/notes$"), 500, 1))
    await gitlab.upsert_summary_note(world.ref, "second", ReviewState.empty())
    summaries = [n.body for d in world.mr.discussions for n in d.notes if SUMMARY_MARKER in n.body]
    assert len(summaries) == 1 and summaries[0].endswith("second")


class _LosesFirstNoteAnswer(httpx.AsyncBaseTransport):
    """GitLab posts the note, but its answer is lost on the way: a 502 instead."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner, self.lost = inner, False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self.inner.handle_async_request(request)
        if not self.lost and request.method == "POST" and request.url.path.endswith("/notes"):
            self.lost = True
            await response.aread()
            return httpx.Response(502, json={"message": "502 Bad Gateway"})
        return response


async def test_a_summary_note_posted_but_unanswered_is_not_posted_twice(world: World) -> None:
    transport = _LosesFirstNoteAnswer(httpx.ASGITransport(app=world.emu.api))
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as http:
        gitlab = client_for(http)
        note = await gitlab.upsert_summary_note(world.ref, "first", ReviewState.empty())
    summaries = [n for d in world.mr.discussions for n in d.notes if SUMMARY_MARKER in n.body]
    assert transport.lost and [n.id for n in summaries] == [note.note_id]


async def test_a_failed_cleanup_of_the_old_note_does_not_fail_the_save(
    gitlab: GitLabClient, world: World
) -> None:
    """The review of the Tier 3 MR, 2026-12-25: the new note was posted, but a failed delete of the old one
    failed the whole review. The next save takes the old note away."""
    await gitlab.upsert_summary_note(world.ref, "first", ReviewState.empty())
    world.emu.state.faults.append(Fault("DELETE", re.compile(r"/notes/\d+$"), 500, 3))
    second = await gitlab.upsert_summary_note(world.ref, "second", ReviewState.empty())
    found = await gitlab.find_summary_note(world.ref)
    assert found is not None and found.note_id == second.note_id
    await gitlab.upsert_summary_note(world.ref, "third", ReviewState.empty())
    summaries = [n.body for d in world.mr.discussions for n in d.notes if SUMMARY_MARKER in n.body]
    assert len(summaries) == 1 and summaries[0].endswith("third")


async def test_a_persons_comment_with_a_pasted_marker_is_ignored(
    http: httpx.AsyncClient, gitlab: GitLabClient, world: World
) -> None:
    person = client_for(http, "dev")
    await person.publish_review(
        world.ref, await _refs(gitlab, world), [NewThread(A, _body(A, "Copied text"), None)]
    )
    await person.upsert_summary_note(world.ref, "fake summary", ReviewState.empty())
    assert await gitlab.list_bot_threads(world.ref) == []
    assert await gitlab.find_summary_note(world.ref) is None


async def test_threads_resolved_or_deleted_by_a_person(gitlab: GitLabClient, world: World) -> None:
    refs = await _refs(gitlab, world)
    await gitlab.publish_review(
        world.ref, refs, [NewThread(A, _body(A), ON_LINE), NewThread(B, _body(B), None)]
    )
    threads = {t.finding_id: t for t in await gitlab.list_bot_threads(world.ref)}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=world.emu.control), base_url="http://ctl"
    ) as ctl:
        common = {"project": world.monorepo.path, "iid": world.mr.iid, "username": "dev"}
        await ctl.post(
            "/_emu/threads", json={**common, "discussion_id": threads[A].discussion_id, "action": "resolve"}
        )
        await ctl.post(
            "/_emu/threads", json={**common, "discussion_id": threads[B].discussion_id, "action": "delete"}
        )
    (left,) = await gitlab.list_bot_threads(world.ref)
    assert (left.finding_id, left.resolved, left.resolved_by) == (A, True, "dev")


async def test_reply_in_a_discussion(gitlab: GitLabClient, world: World) -> None:
    await gitlab.publish_review(world.ref, await _refs(gitlab, world), [NewThread(B, _body(B), None)])
    (thread,) = await gitlab.list_bot_threads(world.ref)
    reply = await gitlab.reply_in_discussion(
        world.ref, thread.discussion_id, "The migration is not reversible."
    )
    assert reply.discussion_id == thread.discussion_id
    notes = (await _inspect(world))["discussions"][0]["notes"]
    assert notes[-1]["body"] == "The migration is not reversible."


async def test_a_reporter_reads_an_outsider_cannot(
    http: httpx.AsyncClient, gitlab: GitLabClient, world: World
) -> None:
    reporter = client_for(http, "reporter")
    await reporter.get_merge_request(world.ref)
    with pytest.raises(GitLabError) as caught:
        await client_for(http, "outsider").get_merge_request(world.ref)
    assert caught.value.kind is GitLabErrorKind.NOT_FOUND  # GitLab hides projects it does not show


async def test_the_merge_requests_description(gitlab: GitLabClient, world: World) -> None:
    assert (await gitlab.get_merge_request(world.ref)).description == ""  # none: GitLab sends null
    world.mr.description = "Adds CSV exports. Closes #12."
    assert (await gitlab.get_merge_request(world.ref)).description == "Adds CSV exports. Closes #12."


# ── Tier 3: a watched client for one publish (design §4.7, step 4; plan T9) ────


def wrote(client: GitLabClient) -> bool:
    return client.wrote


async def test_a_watched_client_calls_back_after_each_request_and_tells_whether_it_wrote(
    gitlab: GitLabClient, world: World
) -> None:
    calls: list[str] = []

    async def refresh() -> None:
        calls.append("refresh")

    watched = gitlab.watched(refresh)
    await watched.get_merge_request(world.ref)
    await watched.list_discussions(world.ref)
    assert not wrote(watched) and len(calls) == 2
    await watched.create_note(world.ref, "a note")
    assert wrote(watched) and len(calls) == 3
    assert not gitlab.wrote  # the original client is not watched


async def test_a_watched_client_counts_a_failed_write_as_written(gitlab: GitLabClient, world: World) -> None:
    world.emu.state.faults.append(Fault("POST", re.compile(r"/notes$"), 500, 1))
    calls: list[str] = []

    async def refresh() -> None:
        calls.append("refresh")

    watched = gitlab.watched(refresh)
    with pytest.raises(GitLabError):
        await watched.create_note(world.ref, "a note")
    assert watched.wrote and calls == ["refresh"]  # GitLab may have written before it failed
