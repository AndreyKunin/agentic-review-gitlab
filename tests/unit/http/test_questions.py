"""F-CMD-04/05 at unit level (plan step 15; design §5.3): ``/ai-review ask`` through the webhook — a question
is a pointer to its comment, every reply carries its marker, and questions whose webhook never arrived are
found by catching up in the MR."""

from datetime import UTC, datetime, timedelta

import pytest

from ai_review.application.question_handler import reply_marker
from ai_review.ports.gitlab import MrRef
from ai_review.ports.state import QuestionRecord, QuestionStatus
from tests.emulators.gitlab_emu.model import Note
from tests.support import git_commits
from tests.unit.http.conftest import Api

NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)  # a day after gitlab-emu's fixed note time


@pytest.fixture(autouse=True)
def _clock(api: Api) -> None:
    api.service.now = lambda: NOW


async def queued(api: Api) -> list[QuestionRecord]:
    """The queue, oldest first (each taken off and finished, so the next call sees the rest)."""
    found: list[QuestionRecord] = []
    while (question := await api.store.start_next_question(100)) is not None:
        found.append(question)
    return found


def note_without_webhook(api: Api, body: str, *, by: str = "dev", age: timedelta | None = None) -> Note:
    """A comment GitLab never delivered to the service (it was down; GitLab does not resend)."""
    state = api.world.emu.state
    author = next(u for u in state.users.values() if u.username == by)
    _, note = state.add_note(api.world.mr, body, author, individual=True)
    if age is not None:
        note.created_at = (NOW - age).isoformat().replace("+00:00", "Z")
    return note


# ── asking ───────────────────────────────────────────────────────────────────


async def test_a_question_is_queued_as_a_pointer_to_its_comment(api: Api) -> None:
    assert (await api.comment("/ai-review ask is the migration reversible?")).status_code == 202
    (question,) = await queued(api)
    note = api.world.mr.discussions[-1].notes[0]
    assert (question.mr, question.note_id, question.asked_by) == (api.mr, note.id, "dev")
    assert question.discussion_id == api.world.mr.discussions[-1].id
    assert api.replies() == [] and api.notified  # the supervisor was woken; the answer comes from it


async def test_an_empty_question_gets_an_example(api: Api) -> None:
    await api.comment("/ai-review ask")
    assert await queued(api) == []
    assert api.replies() == [
        "Ask a question after `/ai-review ask`, for example: `/ai-review ask is this migration reversible?`"
    ]


async def test_a_too_long_question_is_refused_by_the_mrs_limit(api: Api) -> None:
    await api.comment("/ai-review ask " + "why " * 600)
    (question,) = await queued(api)
    start = await api.service.prepare_question(question)
    assert start.spec is None
    assert start.reply == "This question is too long for the AI (2399 characters; at most 2000)."


async def test_a_project_may_change_the_question_limits(api: Api) -> None:
    rules = (
        "version: 1\nenabled: true\n"
        "review:\n  questions: { max_question_chars: 5000, max_answer_chars: 300 }\n"
    )
    git_commits.commit(api.world.monorepo.repo, "main", {"ai-review-rules.yaml": rules})
    await api.comment("/ai-review ask " + "why " * 600)
    (question,) = await queued(api)
    start = await api.service.prepare_question(question)
    assert start.spec is not None
    config = start.spec.question_config
    assert (config.max_question_chars, config.max_answer_chars) == (5000, 300)
    assert (config.max_conversation_chars, config.max_note_chars) == (60_000, 4000)  # not overridden


async def test_an_invalid_question_limit_is_named_with_its_line(api: Api) -> None:
    rules = "version: 1\nenabled: true\nreview:\n  questions:\n    max_answer_chars: 0\n"
    git_commits.commit(api.world.monorepo.repo, "main", {"ai-review-rules.yaml": rules})
    await api.comment("/ai-review ask why?")
    (question,) = await queued(api)
    start = await api.service.prepare_question(question)
    assert (
        start.reply is not None
        and "line 5" in start.reply
        and "review.questions.max_answer_chars" in start.reply
    )


async def test_a_reporter_cannot_ask(api: Api) -> None:
    await api.comment("/ai-review ask why?", who="reporter")
    assert await queued(api) == [] and api.replies()[0].startswith("Only members of this project")


async def test_every_reply_names_the_comment_it_answers(api: Api) -> None:
    await api.comment("/ai-review ask")
    note = next(d.notes[0] for d in api.world.mr.discussions if d.notes[0].author.username == "dev")
    (reply,) = api.raw_replies()
    assert reply.endswith(reply_marker(note.id))


async def test_the_reply_is_a_note_of_its_own_not_a_reply_in_the_persons_discussion(api: Api) -> None:
    """User decision 2026-12-20: the reviewer never writes into a discussion a person started."""
    await api.comment("/ai-review what?")
    asked = next(d for d in api.world.mr.discussions if d.notes[0].author.username == "dev")
    answered = next(d for d in api.world.mr.discussions if d.notes[0].author.username == "ai-review-bot")
    assert len(asked.notes) == 1 and asked.individual and not asked.notes[0].resolved
    assert answered.individual and f"#note_{asked.notes[0].id}" in answered.notes[0].body


async def test_the_same_comment_is_one_question_however_it_arrives(api: Api) -> None:
    await api.comment("/ai-review ask why?", uuid="00000000-0000-0000-0000-0000000000a1")
    api.service.touch(api.mr)
    await api.service.catch_up()  # sees the comment again, without a reply yet
    assert len(await queued(api)) == 1


# ── catching up ──────────────────────────────────────────────────────────────


async def test_a_question_whose_webhook_never_arrived_is_found_at_the_next_event_of_the_mr(api: Api) -> None:
    missed = note_without_webhook(api, "/ai-review ask was this asked while you were down?")
    assert await queued(api) == []
    await api.gate_check()  # the MR's next pipeline
    assert await api.service.catch_up() == 1
    (question,) = await queued(api)
    assert question.note_id == missed.id and question.asked_by == "dev"


async def test_any_comment_command_catches_up_its_mr(api: Api) -> None:
    missed = note_without_webhook(api, "/ai-review ask missed?")
    await api.comment("/ai-review please")  # a help reply, and a look at the MR
    await api.service.catch_up()
    assert [q.note_id for q in await queued(api)] == [missed.id]


async def test_catching_up_skips_old_answered_and_foreign_comments(api: Api) -> None:
    note_without_webhook(api, "/ai-review ask too old?", age=timedelta(days=8))
    answered = note_without_webhook(api, "/ai-review ask answered?")
    state = api.world.emu.state
    bot = next(u for u in state.users.values() if u.username == "ai-review-bot")
    thread = next(d for d in api.world.mr.discussions if d.notes[0].id == answered.id)
    state.reply(
        thread, Note(id=state.ids.next("note"), body=f"Yes.\n\n{reply_marker(answered.id)}", author=bot)
    )
    note_without_webhook(api, "/ai-review ask by a reporter?", by="reporter")
    api.service.touch(api.mr)
    await api.service.catch_up()
    assert await queued(api) == []
    assert api.replies()[-1].startswith("Only members of this project")  # the reporter's, answered now


async def test_a_lost_database_loses_no_question(api: Api) -> None:
    await api.comment("/ai-review ask asked before the loss?")
    note = api.world.mr.discussions[-1].notes[0]
    assert len(await queued(api)) == 1  # it was queued, then the database is lost before the answer
    from ai_review.adapters.state.sqlite import SqliteStateStore

    store = api.service.store
    async with SqliteStateStore(api.world.monorepo.repo.parent / "fresh.db") as fresh:
        api.service.store = fresh
        try:
            api.service.touch(api.mr)
            await api.service.catch_up()
            found = await fresh.start_next_question(10)
            assert found is not None and found.note_id == note.id  # found again in GitLab
        finally:
            api.service.store = store


async def test_an_mr_gitlab_cannot_show_is_caught_up_later(api: Api) -> None:
    from tests.unit.http.test_api import _fault

    missed = note_without_webhook(api, "/ai-review ask during an outage?")
    api.service.touch(api.mr)
    _fault(
        api,
        "GET",
        rf"/api/v4/projects/{api.mr.project_id}/merge_requests/{api.mr.mr_iid}/discussions",
        times=3,  # the client tries 3 times: one round fails
    )
    assert await api.service.catch_up() == 0
    assert await api.service.catch_up() == 1  # still touched; GitLab answers now
    assert [q.note_id for q in await queued(api)] == [missed.id]


# ── what a queued question starts with ───────────────────────────────────────


async def test_a_question_starts_with_the_mrs_settings_and_pipeline(api: Api) -> None:
    await api.comment("/ai-review ask why?")
    (question,) = await queued(api)
    start = await api.service.prepare_question(question)
    assert start.reply is None and start.spec is not None
    spec = start.spec
    assert (spec.question_id, spec.note_id, spec.discussion_id) == (
        question.id,
        question.note_id,
        question.discussion_id,
    )
    config = spec.question_config
    assert (config.max_input_tokens, config.max_output_tokens, config.timeout_min) == (200_000, 10_000, 5)
    assert "why" not in spec.model_dump_json()  # the text stays in GitLab


@pytest.mark.parametrize(
    ("rules", "reply"),
    [
        ("version: 1\nexternal_processing: forbidden\n", "AI review is not allowed for this project."),
        ("version: 1\nenabled: false\n", "AI review is not enabled for this project."),
        ("version: 1\ngate:\n  mode: strict\n", "⚠️ AI review not run: ai-review-rules.yaml line 3"),
    ],
)
async def test_a_project_that_does_not_allow_it_gets_a_reply_instead(
    api: Api, rules: str, reply: str
) -> None:
    await api.comment("/ai-review ask why?")
    (question,) = await queued(api)
    git_commits.commit(api.world.monorepo.repo, "main", {"ai-review-rules.yaml": rules})
    start = await api.service.prepare_question(question)
    assert start.spec is None and start.reply is not None and start.reply.startswith(reply)


async def test_a_question_deleted_or_edited_meanwhile_ends_quietly(api: Api) -> None:
    await api.comment("/ai-review ask why?")
    (question,) = await queued(api)
    api.world.mr.discussions[-1].notes[0].body = "never mind"
    start = await api.service.prepare_question(question)
    assert start.spec is None and start.reply is None


async def test_a_fork_mr_where_forks_are_off_gets_a_reply(api: Api) -> None:
    fork = api.new_mr(fork=True)
    rules = "version: 1\nenabled: true\ntriggers:\n  forks: off\n"  # the sample project opts in
    git_commits.commit(api.world.monorepo.repo, "main", {"ai-review-rules.yaml": rules})
    await api.comment("/ai-review ask why?", mr=fork)
    (question,) = await queued(api)
    start = await api.service.prepare_question(question)
    assert start.reply == "MRs from forks are not reviewed in this project."


async def test_a_question_does_not_change_a_running_review(api: Api) -> None:
    await api.comment("/ai-review")
    await api.comment("/ai-review ask is it reversible?", uuid="00000000-0000-0000-0000-0000000000b2")
    (review,) = await api.reviews()
    assert review.status.value == "queued" and len(await queued(api)) == 1
    _ = MrRef, QuestionStatus
