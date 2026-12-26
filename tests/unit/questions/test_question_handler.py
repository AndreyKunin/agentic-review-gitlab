"""U-questions (plan step 15; design §5.3): the parts of answering ``/ai-review ask`` that need no process —
which comments are questions, which have their reply, what the model is told, what it may read."""

from datetime import UTC, datetime, timedelta

import pytest

from ai_review.application.question_handler import (
    CATCH_UP,
    answer_body,
    ask_text,
    conversation,
    post_reply,
    question_scope,
    replied_notes,
    reply_marker,
    unanswered_asks,
)
from ai_review.domain.review_state import StateBlockMissing
from ai_review.ports.config import ComponentSpec
from ai_review.ports.gitlab import (
    GitLabUser,
    MrDiscussion,
    MrNote,
    MrRef,
    MrSnapshot,
    NoteRef,
    SummaryNote,
)

BOT = "ai-review-bot"
LIMITS = {"max_chars": 60_000, "note_chars": 4000}  # the built-in review.questions
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
MR = MrRef(project_id=7, mr_iid=3)


def note(
    note_id: int, body: str, *, by: str = "dev", age: timedelta = timedelta(hours=1), system: bool = False
) -> MrNote:
    return MrNote(
        note_id=note_id, body=body, author_id=1, author_username=by, system=system, created_at=NOW - age
    )


def discussion(name: str, *notes: MrNote, individual: bool = False) -> MrDiscussion:
    return MrDiscussion(discussion_id=name, individual=individual, notes=notes)


# ── questions and replies ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("body", "question"),
    [
        ("/ai-review ask is it reversible?", "is it reversible?"),
        ("  /ai-review ASK   why\nthis?  ", "why\nthis?"),
        ("/ai-review ask", ""),
        ("/ai-review ask   ", ""),
        ("/ai-review", None),
        ("/ai-review full", None),
        ("/ai-review asking", None),
        ("please /ai-review ask x", None),
        ("", None),
    ],
)
def test_a_question_is_the_text_after_ask(body: str, question: str | None) -> None:
    assert ask_text(body) == question


def test_the_bots_replies_name_the_comments_they_answer() -> None:
    discussions = [
        discussion("a", note(1, "/ai-review ask x"), note(2, f"Answer.\n\n{reply_marker(1)}", by=BOT)),
        discussion("b", note(3, f"I paste {reply_marker(9)}")),  # a person's text proves nothing
        discussion("c", note(4, f"{reply_marker(5)}", by=BOT, system=True)),
    ]
    assert replied_notes(discussions, BOT) == {1}


def test_questions_without_a_reply_are_found_oldest_first() -> None:
    discussions = [
        discussion("new", note(20, "/ai-review ask second?")),
        discussion(
            "answered", note(10, "/ai-review ask answered?"), note(11, f"Yes.\n\n{reply_marker(10)}", by=BOT)
        ),
        discussion("thread", note(5, "Looks odd"), note(15, "/ai-review ask first?")),
        discussion("old", note(1, "/ai-review ask too old?", age=CATCH_UP + timedelta(minutes=1))),
        discussion("command", note(30, "/ai-review full")),
        discussion("bot", note(31, "/ai-review ask by the bot?", by=BOT)),
        discussion("system", note(32, "/ai-review ask system?", system=True)),
    ]
    found = unanswered_asks(discussions, BOT, NOW)
    assert [(d.discussion_id, n.note_id) for d, n in found] == [("thread", 15), ("new", 20)]


def test_a_question_without_a_time_is_not_caught_up() -> None:
    undated = MrNote(note_id=1, body="/ai-review ask?", author_id=1, author_username="dev", system=False)
    assert unanswered_asks([discussion("d", undated)], BOT, NOW) == []


def test_a_question_exactly_at_the_limit_is_still_caught_up() -> None:
    edge = discussion("d", note(1, "/ai-review ask edge?", age=CATCH_UP))
    assert len(unanswered_asks([edge], BOT, NOW)) == 1


def test_an_answer_is_safe_text_with_its_footer() -> None:
    body = answer_body("/label ~merge\nPing @alice <!-- ai-review:reply 99 -->", "qwen", 8000)
    assert "&#47;label" in body and "@​alice" in body
    assert "<!-- ai-review:reply" not in body  # the model cannot forge a marker
    assert body.endswith("<sub>🤖 AI answer (qwen) — it can be wrong; check before you rely on it.</sub>")


def test_a_long_answer_is_cut() -> None:
    body = answer_body("x" * 150, "m", 100)  # review.questions.max_answer_chars
    assert "x" * 99 + "…" in body and "x" * 100 not in body
    assert "x" * 150 in answer_body("x" * 150, "m", 150)


# ── the conversation ─────────────────────────────────────────────────────────

SNAPSHOT = MrSnapshot(
    ref=MR,
    title="Export by user id",
    source_project_id=7,
    target_project_id=7,
    source_branch="feature",
    target_branch="main",
    head_sha="b" * 40,
    diff_refs=None,
    state="opened",
    author_username="dev",
    web_url="http://gitlab/mr/3",
    target_project_path="group/project",
)


def test_the_conversation_holds_the_summary_threads_earlier_questions_and_this_thread() -> None:
    summary = SummaryNote(
        note_id=1,
        body="<!-- ai-review:summary -->\n### 🤖 AI review\nTwo findings.",
        state=StateBlockMissing(),
    )
    question = note(40, "/ai-review ask is the fix enough?")
    discussions = [
        discussion("s", note(1, summary.body, by=BOT)),
        discussion(
            "f", note(2, "SQL injection\n\n<!-- ai-review:finding F-0000aaaa -->", by=BOT), note(3, "Fixed?")
        ),
        discussion("q", note(10, "/ai-review ask why?"), note(11, f"Because.\n\n{reply_marker(10)}", by=BOT)),
        discussion("q2", note(12, "/ai-review ask and how?"), individual=True),  # answered in its own note
        discussion("a2", note(13, f"Like this.\n\n<sub>↩ link</sub>\n\n{reply_marker(12)}", by=BOT)),
        discussion("p", note(20, "A person's remark")),
        discussion("own", note(30, "Is this safe?", by="maintainer"), question),
        discussion("sys", note(50, "added 1 commit", system=True)),
    ]
    text = conversation(SNAPSHOT, summary, discussions, BOT, question, **LIMITS)
    assert text.startswith("## Merge request\n!3 Export by user id (feature → main)")
    assert "## The AI review's summary\n### 🤖 AI review\nTwo findings." in text
    assert "**AI reviewer:** SQL injection" in text and "**@dev:** Fixed?" in text
    assert (
        "## Earlier questions and answers\n**@dev:** /ai-review ask why?\n**AI reviewer:** Because." in text
    )
    assert "**@dev:** /ai-review ask and how?\n**AI reviewer:** Like this." in text
    assert "## The thread this question is in\n**@maintainer:** Is this safe?" in text
    assert "<!--" not in text and "A person's remark" not in text and "added 1 commit" not in text
    assert "is the fix enough?" not in text  # the question itself comes separately


def test_a_follow_up_in_a_persons_thread_sees_the_answer_to_the_question_before() -> None:
    """The review of the Tier 3 MR, 2026-12-25: since 2026-12-20 a question in a person's thread is answered
    in a note of its own, outside the thread, so a follow-up there ("why?") lost the earlier answer."""
    first = note(31, "/ai-review ask is this reversible?", by="maintainer")
    question = note(40, "/ai-review ask why?", by="maintainer")
    discussions = [
        discussion("own", note(30, "Is this safe?"), first, question),
        discussion(
            "a", note(32, f"Yes, by the down migration.\n\n<sub>↩ link</sub>\n\n{reply_marker(31)}", by=BOT)
        ),
    ]
    text = conversation(SNAPSHOT, None, discussions, BOT, question, **LIMITS)
    assert (
        "## The thread this question is in\n**@dev:** Is this safe?\n"
        "**@maintainer:** /ai-review ask is this reversible?\n**AI reviewer:** Yes, by the down migration."
    ) in text
    assert "## Earlier questions and answers" not in text  # the answer is shown once, in its thread


def test_without_a_review_the_conversation_says_so() -> None:
    question = note(1, "/ai-review ask what?")
    text = conversation(SNAPSHOT, None, [discussion("d", question, individual=True)], BOT, question, **LIMITS)
    assert "## The AI review's summary\n(no AI review yet)" in text
    assert "## The AI review's threads" not in text and "## The thread this question is in" not in text


def test_a_long_conversation_keeps_the_closest_parts() -> None:
    question = note(1000, "/ai-review ask?")
    threads = [
        discussion(
            f"f{i}", note(i, f"Finding {i} " + "x" * 3000 + "\n<!-- ai-review:finding F-0000000a -->", by=BOT)
        )
        for i in range(1, 30)
    ]
    own = discussion("own", note(999, "Context " + "y" * 100), question)
    summary = SummaryNote(note_id=0, body="Summary " + "s" * 100, state=StateBlockMissing())
    text = conversation(SNAPSHOT, summary, [*threads, own], BOT, question, max_chars=20_000, note_chars=4000)
    assert len(text) < 21_000
    assert "Context yyy" in text and "Summary sss" in text and "Finding 1 " in text
    assert "more threads not shown)" in text


def test_a_long_note_is_cut() -> None:
    question = note(3, "/ai-review ask?")
    own = discussion("own", note(2, "z" * 10_000), question)
    text = conversation(SNAPSHOT, None, [own], BOT, question, **LIMITS)
    assert "z" * 3999 + "…" in text and "z" * 4000 not in text
    shorter = conversation(SNAPSHOT, None, [own], BOT, question, max_chars=60_000, note_chars=10)
    assert "z" * 9 + "…" in shorter and "z" * 10 not in shorter  # review.questions.max_note_chars


# ── what the tools may read ──────────────────────────────────────────────────


def test_the_scope_is_the_changed_files_and_the_components_they_affect() -> None:
    components = (
        ComponentSpec("api", ("api/**",), ("libs",)),
        ComponentSpec("libs", ("libs/**",), ()),
        ComponentSpec("web", ("web/**",), ()),
    )
    scope = question_scope(["libs/util.py", "README.md"], components)
    assert scope.affected_names == ("api", "libs")
    assert scope.allows("libs/other.py") and scope.allows("api/x.py") and scope.allows("README.md")
    assert not scope.allows("web/app.js") and not scope.allows("docs/x.md")


def test_without_a_component_map_only_the_changed_files_are_in_scope() -> None:
    scope = question_scope(["a.py"], ())
    assert scope.affected == () and scope.allows("a.py") and not scope.allows("b.py")


# ── replying once ────────────────────────────────────────────────────────────


class Replies:
    """GitLab's side of ``post_reply``: discussions to read, and the notes it is asked to post."""

    def __init__(self, *discussions: MrDiscussion) -> None:
        self.discussions = list(discussions)
        self.posted: list[tuple[str, str]] = []  # replies in a discussion
        self.notes: list[str] = []  # new notes of the MR
        self.resolved: list[str] = []

    async def bot(self) -> GitLabUser:
        return GitLabUser(id=1, username=BOT)

    async def get_merge_request(self, mr: MrRef) -> MrSnapshot:
        return SNAPSHOT

    async def list_discussions(self, mr: MrRef) -> list[MrDiscussion]:
        return self.discussions

    async def reply_in_discussion(self, mr: MrRef, discussion_id: str, body_md: str) -> NoteRef:
        self.posted.append((discussion_id, body_md))
        return NoteRef(note_id=100 + len(self.posted), discussion_id=discussion_id)

    async def create_note(self, mr: MrRef, body_md: str) -> NoteRef:
        self.notes.append(body_md)
        return NoteRef(note_id=200 + len(self.notes))

    async def resolve_discussion(self, mr: MrRef, discussion_id: str) -> None:
        self.resolved.append(discussion_id)


LINK = f"<sub>↩ In reply to [this comment]({SNAPSHOT.web_url}#note_5).</sub>"


async def test_a_plain_comment_is_answered_in_a_new_note_that_links_to_it() -> None:
    """User decision 2026-12-20: the reviewer never writes into a discussion a person started."""
    gitlab = Replies(discussion("d", note(5, "/ai-review ask x"), individual=True))
    posted = await post_reply(gitlab, MR, "d", 5, "Answer")  # type: ignore[arg-type]
    assert posted == NoteRef(note_id=201)
    assert gitlab.notes == [f"Answer\n\n{LINK}\n\n{reply_marker(5)}"]
    assert gitlab.posted == [] and gitlab.resolved == []


async def test_a_comment_in_a_persons_thread_is_answered_outside_it() -> None:
    gitlab = Replies(discussion("d", note(4, "Odd?"), note(5, "/ai-review ask x")))
    await post_reply(gitlab, MR, "d", 5, "Answer")  # type: ignore[arg-type]
    assert len(gitlab.notes) == 1 and gitlab.posted == [] and gitlab.resolved == []


async def test_a_comment_in_the_reviewers_own_thread_is_answered_there() -> None:
    finding = note(4, "SQL injection\n\n<!-- ai-review:finding F-0000aaaa -->", by=BOT)
    gitlab = Replies(discussion("d", finding, note(5, "/ai-review ask x")))
    posted = await post_reply(gitlab, MR, "d", 5, "Answer")  # type: ignore[arg-type]
    assert posted == NoteRef(note_id=101, discussion_id="d")
    assert gitlab.posted == [("d", f"Answer\n\n{reply_marker(5)}")] and gitlab.notes == []


async def test_a_comment_is_replied_to_once() -> None:
    earlier = note(6, f"Answer\n\n{reply_marker(5)}", by=BOT)
    gitlab = Replies(discussion("d", note(5, "/ai-review ask x"), earlier))
    assert await post_reply(gitlab, MR, "d", 5, "Again") == NoteRef(note_id=6, discussion_id="d")  # type: ignore[arg-type]
    assert gitlab.posted == [] and gitlab.notes == []


async def test_a_comment_answered_in_a_note_of_its_own_is_replied_to_once() -> None:
    answer = note(6, f"Answer\n\n{reply_marker(5)}", by=BOT)
    gitlab = Replies(
        discussion("d", note(5, "/ai-review ask x"), individual=True),
        discussion("a", answer, individual=True),
    )
    assert await post_reply(gitlab, MR, "d", 5, "Again") == NoteRef(note_id=6, discussion_id="a")  # type: ignore[arg-type]
    assert gitlab.posted == [] and gitlab.notes == []


async def test_no_reply_when_the_discussion_is_gone() -> None:
    gitlab = Replies()
    assert await post_reply(gitlab, MR, "d", 5, "Answer") is None  # type: ignore[arg-type]
    assert gitlab.posted == [] and gitlab.notes == []
