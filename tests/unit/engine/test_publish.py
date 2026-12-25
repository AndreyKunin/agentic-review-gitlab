"""Step 7, publishing (plan step 9): rendering, the summary-note store, and review sequences on gitlab-emu.

Done when: any sequence of reviews of one MR leaves exactly one thread per finding, in the right state.
"""

import asyncio
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.adapters.state.summary_note import SummaryNoteStore
from ai_review.application.steps.model import (
    ChangedFileData,
    EngineResult,
    FindingData,
    PreparedReview,
    Recheck,
    RepliesResult,
    ReplyJudgment,
    SecretLocation,
    UsageData,
    VerifyResult,
)
from ai_review.application.steps.publish import (
    NO_SECRET_SCAN,
    SummaryExtras,
    code_block,
    publish,
    reply_body,
    safe_text,
    thread_body,
)
from ai_review.application.threads import ASKED_MARKER, OBJECTION_MARKER, ThreadRules
from ai_review.domain.findings import Finding, FindingState, Severity, Side
from ai_review.domain.fingerprints import FindingId
from ai_review.domain.review_state import ACCEPTED_MARKER, GateState, ReviewState, find_finding_markers
from ai_review.ports.gitlab import MrSnapshot
from tests.support.gitlab_world import BASE, World, build_world, client_for

RULES = ThreadRules(
    severity_threshold=Severity.HIGH, fail_on=Severity.CRITICAL, max_inline_comments=15, focus=("security",)
)


def _changed(path: str, change: Any, added: int, removed: int) -> ChangedFileData:
    return ChangedFileData(
        path=path,
        old_path=None,
        change=change,
        added_lines=added,
        removed_lines=removed,
        binary=False,
    )


FILES = (
    _changed("services/pipeline/db.py", "modified", 1, 1),
    _changed("services/pipeline/routes/exports.py", "modified", 1, 1),
    _changed("services/pipeline/export.py", "modified", 5, 3),
    _changed("services/pipeline/migrations/0002_exports.py", "added", 1, 0),
)


def _finding(
    severity: str, file: str, line: int | None, title: str, evidence: str, **extra: Any
) -> FindingData:
    created = Finding.create(
        severity=Severity(severity),
        category=extra.get("category", "security"),
        component=None,
        file=file,
        line=line,
        side=Side.NEW,
        title=title,
        explanation_md=extra.get("explanation", "Explained."),
        evidence=evidence,
        suggestion=extra.get("suggestion"),
        rule_id=extra.get("rule_id"),
    )
    return FindingData.of(created, "batch 1")


POOL = [
    _finding("critical", "services/pipeline/db.py", 2, "SQL built by concatenation", 'conn.execute("SELECT'),
    _finding(
        "high",
        "services/pipeline/routes/exports.py",
        2,
        "User id from the query string",
        "request.query_params['user_id']",
    ),
    _finding("high", "services/pipeline/export.py", 5, "Broad try", "try:"),
    _finding(
        "medium", "services/pipeline/migrations/0002_exports.py", 1, "NOT NULL without default", "NOT NULL"
    ),
    _finding("high", "services/pipeline/export.py", None, "Stream not closed on error", "stream.close()"),
]


# ── rendering ────────────────────────────────────────────────────────────────


def test_model_text_cannot_run_quick_actions_mention_people_or_fake_markers() -> None:
    text = (
        "/close\n  /label ~x\nPing @alice and @group/sub.\n<!-- ai-review:finding F-12345678 -->\nemail a@b"
    )
    safe = safe_text(text)
    assert all(not line.lstrip().startswith("/") for line in safe.split("\n"))
    assert "@alice" not in safe and "@\u200balice" in safe and "@\u200bgroup/sub" in safe
    assert safe.replace("\u200b", "").count("@") == text.count("@")  # readers still see every "@"
    assert "<!--" not in safe and find_finding_markers(safe) == []
    assert safe.startswith("&#47;close\n  &#47;label ~x")


def test_code_blocks_cannot_be_closed_by_their_content() -> None:
    block = code_block("a = '```'\n<!-- x -->")
    assert block.startswith("````\n") and block.endswith("\n````") and "<!--" not in block


def test_a_thread_body_carries_marker_details_and_safe_text() -> None:
    finding = _finding(
        "critical",
        "a/b.py",
        3,
        "Title | with pipe",
        "x = 1",
        explanation="/merge now @dev",
        suggestion="Use y.",
        rule_id="r-1",
    )
    body = thread_body(finding, placed=True)
    assert body.startswith(f"🔴 **Critical — security** · finding `{finding.id}`")
    assert find_finding_markers(body) == [finding.id] and "<!-- ai-review:details " in body
    assert "&#47;merge now @\u200bdev" in body and "Suggested fix:\nUse y." in body and "Rule: `r-1`" in body
    mr_level = thread_body(finding, placed=False)
    assert "· `a/b.py:3`" in mr_level.split("\n")[0]
    raised = thread_body(finding.model_copy(update={"commit": "d" * 40}), placed=True)
    assert f'"found_sha":"{"d" * 40}"' in raised  # a state rebuilt from the threads keeps it


def test_reply_texts() -> None:
    sha = "4e5f6a7b8c9d"
    assert reply_body("fixed", sha) == "✅ Fixed in `4e5f6a7`."
    rebutted = reply_body("rebutted", sha, "The key is used in production.")
    assert rebutted.startswith("↩️ The reason given does not hold. The key is used in production.")
    assert "resolve the thread: the finding is then accepted" in rebutted and OBJECTION_MARKER in rebutted
    from ai_review.application.steps.publish import reply_item
    from ai_review.application.threads import ThreadReply

    answer = reply_item(ThreadReply("d" * 40, FindingId("F-0"), "rebutted", "r"), sha)
    assert (answer.resolve, answer.reopen) == (False, False)  # the thread was left open: it stays so
    assert (
        reply_body("obsolete", sha).startswith("No longer applies")
        and reply_body("reappeared", sha) == "⚠️ Reappeared in `4e5f6a7`."
    )


# ── the MR on gitlab-emu ─────────────────────────────────────────────────────


@dataclass
class Mr:
    world: World
    gitlab: GitLabClient
    snapshot: MrSnapshot
    store: SummaryNoteStore
    published: list[int] = field(default_factory=list)

    @property
    def mr(self) -> Any:
        return self.world.mr


def _result(
    snapshot: MrSnapshot, confirmed: list[FindingData], rechecked: list[Recheck], *, secret_scan: bool = True
) -> EngineResult:
    refs = snapshot.diff_refs
    assert refs is not None
    prepared = PreparedReview(
        kind="full",
        head_sha=snapshot.head_sha,
        base_sha=refs.base_sha,
        merge_base=refs.base_sha,
        target_sha=refs.start_sha,
        changed_files=FILES,
        ignored_files=(),
        open_findings=(),
        secrets=(),
        secret_detection_ran=secret_scan,
        repository_map="",
    )
    return EngineResult(
        prepared=prepared,
        scope=None,
        verify=VerifyResult(confirmed=tuple(confirmed), rejected=(), rechecked=tuple(rechecked)),
        usage=UsageData(),
    )


async def review(mr: Mr, present: set[int], **options: Any) -> Any:
    """What the engine would report when the problems ``present`` (pool indexes) are in the code."""
    threads = await mr.gitlab.list_bot_threads(mr.snapshot.ref)
    loaded = await mr.store.load(mr.snapshot.ref, threads)
    tracked = loaded.state.findings if loaded.state is not None else {}
    index = {FindingId(f.id): n for n, f in enumerate(POOL)}
    rechecked = [
        Recheck(id=i, status="still_present" if index[i] in present else "fixed", line=None, reason="r")
        for i, f in tracked.items()
        if f.state is FindingState.OPEN
    ]
    reported = {i for i, f in tracked.items() if f.state in (FindingState.OPEN, FindingState.ACCEPTED)}
    confirmed = [POOL[n] for n in sorted(present) if FindingId(POOL[n].id) not in reported]
    result = _result(mr.snapshot, confirmed, rechecked)
    judged = RepliesResult(judgments=tuple(options.get("judgments", ())))  # what the replies step decided
    return await publish(
        gitlab=mr.gitlab, store=mr.store, mr=mr.snapshot,
        result=result.model_copy(update={"replies": judged}),
        rules=options.get("rules", RULES), gate=GateState.BLOCKED, gate_sha=mr.snapshot.head_sha,
        extras=options.get("extras", SummaryExtras()), attribution=options.get("attribution"),
    )  # fmt: skip


def _discussions(mr: Mr) -> list[Any]:
    found: list[Any] = mr.mr.discussions
    return found


def bot_threads(mr: Mr) -> dict[str, list[Any]]:
    found: dict[str, list[Any]] = {}
    for discussion in _discussions(mr):
        first = discussion.notes[0]
        if first.author.username == "ai-review-bot" and not discussion.individual:
            for marker in find_finding_markers(first.body):
                found.setdefault(marker, []).append(discussion)
    return found


def person(mr: Mr, finding: FindingData, action: str) -> None:
    (discussion,) = bot_threads(mr)[finding.id]
    dev = next(u for u in mr.world.emu.state.users.values() if u.username == "dev")
    if action == "delete":
        mr.mr.discussions = [d for d in mr.mr.discussions if d is not discussion]
    else:
        discussion.set_resolved(action == "resolve", dev)


async def saved_state(mr: Mr) -> ReviewState:
    note = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert note is not None
    loaded = await mr.store.load(mr.snapshot.ref, await mr.gitlab.list_bot_threads(mr.snapshot.ref))
    assert loaded.origin == "stored" and loaded.state is not None
    return loaded.state


async def check_invariants(mr: Mr) -> ReviewState:
    """One thread per finding at most, and every thread in the state its finding is in."""
    threads = bot_threads(mr)
    assert all(len(found) == 1 for found in threads.values()), "a finding has two threads"
    summaries = [d for d in _discussions(mr) if d.notes[0].body.startswith("<!-- ai-review:summary -->")]
    state = await saved_state(mr)
    if any(f.state is FindingState.OPEN for f in state.findings.values()):
        assert len(summaries) == 1, "not exactly one summary note"
        assert mr.mr.drafts == []
    else:  # nothing open: no note; the state is in the bot's one draft
        assert summaries == [], "a summary note with nothing open"
        assert [d.note.startswith("<!-- ai-review:summary -->") for d in mr.mr.drafts] == [True]
    for finding_id, tracked in state.findings.items():
        found = threads.get(finding_id)
        if tracked.state is FindingState.OPEN and tracked.has_thread:
            assert found is not None and not found[0].notes[0].resolved, (
                f"{finding_id} open but its thread is not"
            )
        # fixed, obsolete, accepted: the reviewer resolved the thread; a person may reopen it (their call)
        if not tracked.has_thread:
            assert found is None, f"{finding_id} has a thread the state does not know"
    assert set(threads) <= set(state.findings), "a thread the state does not know"
    return state


@pytest.fixture
async def mr(world: World, http: httpx.AsyncClient) -> Mr:
    gitlab = client_for(http)
    return Mr(
        world=world,
        gitlab=gitlab,
        snapshot=await gitlab.get_merge_request(world.ref),
        store=SummaryNoteStore(gitlab),
    )


def _visible(body: str) -> str:
    """What people see of a note: without the hidden markers and state."""
    return "\n".join(line for line in body.split("\n") if not line.startswith("<!-- ai-review:"))


def _states(state: ReviewState) -> dict[str, str]:
    return {POOL[[f.id for f in POOL].index(i)].title: f.state.value for i, f in state.findings.items()}


async def test_the_life_of_an_mr(mr: Mr) -> None:
    first = await review(mr, {0, 1, 2, 3})
    state = await check_invariants(mr)
    assert set(bot_threads(mr)) == {POOL[0].id, POOL[1].id, POOL[2].id}  # medium: summary row only
    assert not state.findings[FindingId(POOL[3].id)].has_thread
    assert first.plan.changes == {f.id: "new" for f in POOL[:4]}
    note = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert note is not None and not note.hidden
    assert "| Severity | Where | Issue |\n|---|---|---|" in note.body  # no state column
    assert "| 🔴 Critical | `services/pipeline/db.py:2` | SQL built by concatenation |" in note.body
    assert "| 🟡 Medium |" in note.body  # a summary row: no thread, still listed
    assert "- **SQL built by concatenation** — Explained." in note.body  # its brief, under the table
    assert NO_SECRET_SCAN not in note.body

    await review(mr, {1, 2})  # 0 and 3 fixed
    state = await check_invariants(mr)
    assert _states(state) == {
        "SQL built by concatenation": "fixed",
        "User id from the query string": "open",
        "Broad try": "open",
        "NOT NULL without default": "fixed",
    }
    note = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert note is not None and "User id from the query string" in note.body
    shown = _visible(note.body)
    assert "SQL built by concatenation" not in shown and "NOT NULL" not in shown  # fixed: gone
    replies = [n.body for n in bot_threads(mr)[POOL[0].id][0].notes[1:]]
    assert replies == [f"✅ Fixed in `{mr.snapshot.head_sha[:7]}`."]

    person(mr, POOL[1], "resolve")  # with a reason the reviewer accepts
    person(mr, POOL[2], "delete")  # accepted: nothing to judge or reopen
    accepted = ReplyJudgment(id=POOL[1].id, outcome="accepted", reason="Only internal callers.")
    await review(mr, {0, 1, 2}, judgments=[accepted])  # 0 reappears; 1 and 2 still in the code but accepted
    state = await check_invariants(mr)
    assert _states(state)["SQL built by concatenation"] == "open"
    assert (
        _states(state)["User id from the query string"] == "accepted"
        and _states(state)["Broad try"] == "accepted"
    )
    notes = [n.body for n in bot_threads(mr)[POOL[0].id][0].notes[1:]]
    assert notes[-1].startswith("⚠️ Reappeared in")
    (thread_1,) = bot_threads(mr)[POOL[1].id]
    assert thread_1.notes[-1].body == f"👍 Accepted: Only internal callers.\n\n{ACCEPTED_MARKER}"
    assert thread_1.notes[0].resolved  # still resolved: GitLab unresolves on a reply without "resolve"
    assert POOL[2].id not in bot_threads(mr)  # never posted again

    before = sum(len(d.notes) for d in _discussions(mr))
    await review(mr, {0, 1, 2})  # nothing changed: nothing new in the MR
    assert sum(len(d.notes) for d in _discussions(mr)) == before
    await check_invariants(mr)


async def test_a_line_outside_the_diff_and_a_finding_without_a_line_get_mr_threads(mr: Mr) -> None:
    outside = _finding("critical", "services/pipeline/db.py", 99, "Far away", "far away")
    outcome = await review_with(mr, [outside, POOL[4]])
    assert outside.id in outcome.moved_to_mr
    threads = await mr.gitlab.list_bot_threads(mr.snapshot.ref)
    assert {t.finding_id: t.has_position for t in threads} == {outside.id: False, POOL[4].id: False}


async def review_with(mr: Mr, confirmed: list[FindingData]) -> Any:
    return await publish(
        gitlab=mr.gitlab, store=mr.store, mr=mr.snapshot, result=_result(mr.snapshot, confirmed, []),
        rules=RULES, gate=GateState.BLOCKED, gate_sha=mr.snapshot.head_sha,
    )  # fmt: skip


async def test_a_crash_between_publishing_and_saving_posts_nothing_twice(
    mr: Mr, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_save = mr.store.save

    async def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("process killed")

    monkeypatch.setattr(mr.store, "save", crash)
    with pytest.raises(RuntimeError):
        await review(mr, {0, 1, 2})
    assert set(bot_threads(mr)) == {
        POOL[0].id,
        POOL[1].id,
        POOL[2].id,
    }  # posted, but the note was not written
    monkeypatch.setattr(mr.store, "save", real_save)
    await review(mr, {0, 1, 2})  # the retry
    state = await check_invariants(mr)
    assert set(state.findings) == {FindingId(f.id) for f in POOL[:3]}

    monkeypatch.setattr(mr.store, "save", crash)
    with pytest.raises(RuntimeError):
        await review(mr, {1, 2})  # 0 fixed: replied and resolved, state not saved
    monkeypatch.setattr(mr.store, "save", real_save)
    await review(mr, {1, 2})
    state = await check_invariants(mr)
    assert len(bot_threads(mr)[POOL[0].id][0].notes) == 2  # one "fixed" reply, not two
    assert state.findings[FindingId(POOL[0].id)].state is FindingState.FIXED  # not mistaken for accepted


async def test_a_lost_state_block_is_rebuilt_from_the_threads(mr: Mr) -> None:
    await review(mr, {0, 1, 2})
    person(mr, POOL[1], "resolve")
    summary = next(d for d in _discussions(mr) if d.notes[0].body.startswith("<!-- ai-review:summary -->"))
    summary.notes[0].body = "<!-- ai-review:summary -->\nsomeone edited the note away"
    loaded = await mr.store.load(mr.snapshot.ref, await mr.gitlab.list_bot_threads(mr.snapshot.ref))
    assert (loaded.origin, loaded.reason) == ("rebuilt", "the summary note has no state block")
    assert (
        loaded.state is not None
        and loaded.state.findings[FindingId(POOL[1].id)].state is FindingState.ACCEPTED
    )
    await review(mr, {0, 1, 2})
    await check_invariants(mr)
    note = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert note is not None and "rebuilt from the threads" in note.body


async def test_the_store_on_a_new_mr_and_an_unreadable_block(mr: Mr) -> None:
    assert (await mr.store.load(mr.snapshot.ref, [])).origin == "none"
    await mr.store.save(mr.snapshot.ref, "x", ReviewState.empty())
    note = next(d for d in _discussions(mr) if d.notes[0].body.startswith("<!-- ai-review:summary -->"))
    note.notes[0].body = note.notes[0].body.replace('"v":1', '"v":7')
    loaded = await mr.store.load(mr.snapshot.ref, [])
    assert loaded.origin == "rebuilt" and "unreadable" in (loaded.reason or "")
    mr.mr.discussions.remove(note)
    await review(mr, {0})
    threads = await mr.gitlab.list_bot_threads(mr.snapshot.ref)
    mr.mr.discussions = [
        d for d in mr.mr.discussions if not d.notes[0].body.startswith("<!-- ai-review:summary -->")
    ]
    missing = await mr.store.load(mr.snapshot.ref, threads)
    assert (missing.origin, missing.reason) == ("rebuilt", "the summary note is missing")


async def test_the_summary_note_shows_verdict_and_warnings(mr: Mr) -> None:
    # nothing open, but the code went to the model unscanned: the note stays, to say so
    await publish(
        gitlab=mr.gitlab, store=mr.store, mr=mr.snapshot,
        result=_result(mr.snapshot, [], [], secret_scan=False),
        rules=RULES, gate=GateState.CLEAR, gate_sha=mr.snapshot.head_sha,
        extras=SummaryExtras(verdict="✅ passed", notes=("◐ Partial review",)),
    )  # fmt: skip
    note = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert note is not None and not note.hidden
    assert "**Open issues:** none." in note.body and NO_SECRET_SCAN in note.body
    assert "**Verdict:** ✅ passed" in note.body and "◐ Partial review" in note.body
    assert note.body.splitlines()[2].startswith("### 🤖 AI review — `")  # after the markers
    assert "Reply why in its thread" not in note.body  # no thread to reply in


# ── any sequence of reviews (the plan's "done when") ─────────────────────────

EVENTS = st.one_of(
    st.tuples(st.just("review"), st.sets(st.integers(0, len(POOL) - 2), max_size=4)),
    st.tuples(st.sampled_from(["resolve", "delete", "reopen"]), st.integers(0, len(POOL) - 2)),
    st.tuples(st.just("crash"), st.sets(st.integers(0, len(POOL) - 2), max_size=4)),
)


@settings(max_examples=50, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(EVENTS, min_size=1, max_size=8))
def test_any_sequence_of_reviews_leaves_one_thread_per_finding(
    sample_repos: dict[str, Path], events: list[Any]
) -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as directory:
            world = build_world(sample_repos["sample-monorepo"], Path(directory))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=world.emu.api), base_url=BASE
            ) as http:
                gitlab = client_for(http)
                mr = Mr(
                    world=world,
                    gitlab=gitlab,
                    snapshot=await gitlab.get_merge_request(world.ref),
                    store=SummaryNoteStore(gitlab),
                )
                reviewed = False
                for kind, value in events:
                    if kind == "review":
                        await review(mr, value)
                        reviewed = True
                        await check_invariants(mr)
                    elif kind == "crash":
                        real = mr.store.save

                        async def crash(*args: Any, **kwargs: Any) -> None:
                            raise RuntimeError("killed")

                        mr.store.save = crash  # type: ignore[method-assign]
                        with pytest.raises(RuntimeError):
                            await review(mr, value)
                        mr.store.save = real  # type: ignore[method-assign]
                    elif POOL[value].id in bot_threads(mr):
                        person(
                            mr,
                            POOL[value],
                            {"resolve": "resolve", "reopen": "unresolve", "delete": "delete"}[kind],
                        )
                if reviewed or any(k == "crash" for k, _ in events):
                    await review(mr, set())  # a final review settles everything
                    await check_invariants(mr)

    asyncio.run(scenario())


async def test_the_summary_leaves_out_the_scope_and_what_changed(mr: Mr) -> None:
    # user decision 2026-12-09: the MR's description says what changed; scope and reads beyond it are noise
    from ai_review.application.steps.model import (
        ComponentData,
        ExcludedData,
        ExpansionData,
        ScopeResult,
    )

    scope = ScopeResult(
        affected=(ComponentData(component="data-pipeline", reason="changed", paths=("services",)),),
        excluded=(ExcludedData(component="frontend", reason="does not read it"),),
        changed_files=("services/pipeline/db.py",),
    )
    result = _result(mr.snapshot, [POOL[0]], []).model_copy(
        update={"scope": scope,
                "expansions": (ExpansionData(path="web", reason="the page calls it", allowed=True),)}
    )  # fmt: skip
    await publish(gitlab=mr.gitlab, store=mr.store, mr=mr.snapshot, result=result, rules=RULES)
    body = (await mr.gitlab.find_summary_note(mr.snapshot.ref)).body  # type: ignore[union-attr]
    assert "SQL built by concatenation" in body
    for gone in ("**Scope:**", "data-pipeline", "frontend", "Read beyond", "What changed"):
        assert gone not in body, gone


async def test_the_summary_names_what_was_not_reviewed(mr: Mr) -> None:
    """Design §4.3 step 1: what is filtered is counted and named in the summary note, so nothing disappears
    silently (a red test found the note silent, plan R6)."""
    from ai_review.application.steps.model import FilteredFile

    noise = (
        *(FilteredFile(path=f"gen/m{n:02d}.py", reason="generated") for n in range(12)),
        FilteredFile(path="package-lock.json", reason="lockfile"),
        FilteredFile(path="docs/a.md", reason="ignored"),
    )
    result = _result(mr.snapshot, [POOL[0]], []).model_copy(update={"filtered": noise})
    await publish(gitlab=mr.gitlab, store=mr.store, mr=mr.snapshot, result=result, rules=RULES)
    body = (await mr.gitlab.find_summary_note(mr.snapshot.ref)).body  # type: ignore[union-attr]
    line = next(x for x in body.split("\n\n") if x.startswith("**Not reviewed:**"))
    assert line.startswith(
        "**Not reviewed:** 14 files (generated 12, ignored 1, lockfile 1): `docs/a.md`, `gen/m00.py`"
    )
    assert line.endswith("`gen/m08.py` and 4 more.")  # by path, at most 10 named
    plain = _result(mr.snapshot, [POOL[0]], [])
    await publish(gitlab=mr.gitlab, store=mr.store, mr=mr.snapshot, result=plain, rules=RULES)
    body = (await mr.gitlab.find_summary_note(mr.snapshot.ref)).body  # type: ignore[union-attr]
    assert "**Not reviewed:**" not in body  # nothing filtered: no line


# ── a person resolves a thread: the reviewer judges why (user decision 2026-12-09) ──


async def test_a_reason_that_does_not_hold_reopens_the_thread_once(mr: Mr) -> None:
    await review(mr, {0, 1, 2})
    person(mr, POOL[1], "resolve")
    disputed = ReplyJudgment(id=POOL[1].id, outcome="disputed", reason="The id still comes from the query.")
    outcome = await review(mr, {0, 1, 2}, judgments=[disputed])
    state = await check_invariants(mr)  # open again, and its thread too
    assert _states(state)["User id from the query string"] == "open"
    assert outcome.plan.changes[POOL[1].id] == "reopened"
    (thread_1,) = bot_threads(mr)[POOL[1].id]
    assert not thread_1.notes[0].resolved
    reply = thread_1.notes[-1].body
    assert reply.startswith("↩️ Reopened: the reason given does not hold. The id still comes from the query.")
    assert OBJECTION_MARKER in reply and "resolve the thread again" in reply
    note = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert note is not None and "| User id from the query string |" in note.body  # open again: listed
    person(mr, POOL[1], "resolve")  # again: the person has the last word, nothing is judged
    await review(mr, {0, 1, 2})
    state = await check_invariants(mr)
    assert _states(state)["User id from the query string"] == "accepted"
    assert bot_threads(mr)[POOL[1].id][0].notes[-1].body == reply  # nothing more was said


async def test_a_thread_resolved_without_a_reason_is_reopened_with_a_question_each_time(mr: Mr) -> None:
    await review(mr, {0, 1, 2})
    for _ in range(2):
        person(mr, POOL[1], "resolve")
        await review(mr, {0, 1, 2}, judgments=[ReplyJudgment(id=POOL[1].id, outcome="no_reason")])
        state = await check_invariants(mr)
        assert _states(state)["User id from the query string"] == "open"
    notes = bot_threads(mr)[POOL[1].id][0].notes
    asked = [n.body for n in notes[1:]]
    assert len(asked) == 2 and all(
        ASKED_MARKER in a and a.startswith("↩️ Reopened: please reply why") for a in asked
    )
    assert not notes[0].resolved


async def test_a_thread_resolved_while_the_review_ran_waits_for_the_next_review(mr: Mr) -> None:
    await review(mr, {0, 1, 2})
    person(mr, POOL[1], "resolve")
    before = sum(len(d.notes) for d in _discussions(mr))
    outcome = await review(mr, {0, 1, 2})  # no judgment: the replies step did not see it resolved
    state = await saved_state(mr)
    assert _states(state)["User id from the query string"] == "open"  # not accepted unjudged
    assert outcome.plan.changes[POOL[1].id] == "still_open"
    assert sum(len(d.notes) for d in _discussions(mr)) == before  # nothing posted: it stays resolved
    assert bot_threads(mr)[POOL[1].id][0].notes[0].resolved


async def test_a_judged_reason_does_not_count_when_the_code_was_fixed_meanwhile(mr: Mr) -> None:
    await review(mr, {0, 1, 2})
    person(mr, POOL[1], "resolve")
    await review(mr, {0, 2}, judgments=[ReplyJudgment(id=POOL[1].id, outcome="disputed", reason="r")])
    state = await saved_state(mr)
    assert _states(state)["User id from the query string"] == "fixed"
    assert [n.body for n in bot_threads(mr)[POOL[1].id][0].notes[1:]] == []  # already resolved: no reply


def test_reply_bodies_make_the_reviewers_reason_safe() -> None:
    head = "abcdef1234567890"
    said = reply_body("accepted", head, "Fine.\n/close @dev <!-- x")
    assert said == f"👍 Accepted: Fine. /close @\u200bdev &lt;!-- x\n\n{ACCEPTED_MARKER}"
    assert (
        reply_body("placeholder", head, "the value looks like a placeholder: the value contains 'EXAMPLE'")
        == "✅ Not raised any more: the value looks like a placeholder: the value contains 'EXAMPLE'."
    )


async def test_the_summary_leaves_out_placeholder_secrets_and_says_how_to_dispute(mr: Mr) -> None:
    result = _result(mr.snapshot, [POOL[0]], [])
    secrets = (
        SecretLocation(rule="AWS access token", file="app/keys.py", line=1, commit=None, placeholder="p1"),
        SecretLocation(rule="GitLab token", file="app/keys.py", line=2, commit=None),
    )
    result = result.model_copy(update={"prepared": result.prepared.model_copy(update={"secrets": secrets})})
    await publish(
        gitlab=mr.gitlab, store=mr.store, mr=mr.snapshot, result=result, rules=RULES,
        gate=GateState.BLOCKED, gate_sha=mr.snapshot.head_sha,
    )  # fmt: skip
    note = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert note is not None
    assert "AWS access token" not in note.body and "placeholder" not in note.body  # user decision 2026-12-09
    assert "GitLab token" not in note.body  # a real one is a finding, with its own thread
    assert "Reply why in its thread, then resolve it: the reviewer checks the" in note.body


async def test_the_files_a_partial_review_left_unread_are_saved_for_the_next(mr: Mr) -> None:
    result = _result(mr.snapshot, [POOL[0]], []).model_copy(update={"unread": ("services/pipeline/db.py",)})
    await publish(
        gitlab=mr.gitlab, store=mr.store, mr=mr.snapshot, result=result, rules=RULES,
        gate=GateState.BLOCKED, gate_sha=mr.snapshot.head_sha,
    )  # fmt: skip
    assert (await saved_state(mr)).unread == ("services/pipeline/db.py",)
    await review(mr, {0})  # a review that read everything clears the list
    assert (await saved_state(mr)).unread == ()


# ── the summary note only while something is open (user decision 2026-12-09) ──


async def test_with_nothing_open_the_note_goes_and_the_state_stays_out_of_sight(
    mr: Mr, http: httpx.AsyncClient
) -> None:
    await review(mr, {0})
    first = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert first is not None and not first.hidden

    outcome = await review(mr, set())  # fixed: nothing open any more
    assert not outcome.shown
    assert not any(d.notes[0].body.startswith("<!-- ai-review:summary -->") for d in _discussions(mr))
    hidden = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert hidden is not None and hidden.hidden and hidden.body.endswith("No open issues.")
    state = await check_invariants(mr)  # the state is still there: the next push reviews only what is new
    assert state.last_reviewed_sha == mr.snapshot.head_sha and state.gate is GateState.BLOCKED
    assert _states(state) == {"SQL built by concatenation": "fixed"}
    dev = client_for(http, "dev")
    assert await dev.find_summary_note(mr.snapshot.ref) is None  # people see nothing: a draft is the bot's

    await review(mr, set())  # still nothing open: the draft is edited, not added again
    assert len(mr.mr.drafts) == 1

    await review(mr, {1})  # something open again: the note is back, the draft gone
    note = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert note is not None and not note.hidden and "User id from the query string" in note.body
    assert "SQL built by concatenation" not in _visible(note.body)
    await check_invariants(mr)


async def test_a_state_draft_left_by_an_interrupted_save_is_removed_when_the_note_returns(mr: Mr) -> None:
    await mr.gitlab.upsert_summary_note(mr.snapshot.ref, "hidden", ReviewState.empty(), shown=False)
    world = mr.world.emu.state
    bot = next(u for u in world.users.values() if u.username == "ai-review-bot")
    body = (await mr.gitlab.find_summary_note(mr.snapshot.ref)).body  # type: ignore[union-attr]
    world.add_note(mr.mr, body, bot, individual=True)  # as if stopped between writing the note and the draft
    await mr.gitlab.upsert_summary_note(mr.snapshot.ref, "shown", ReviewState.empty(), shown=True)
    assert mr.mr.drafts == []
    note = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert note is not None and not note.hidden and note.body.endswith("shown")


async def test_a_failure_shows_the_note_without_the_hidden_text(mr: Mr) -> None:
    from ai_review.application.review_orchestrator import report_failure
    from ai_review.application.user_messages import Message

    await review(mr, {0})
    await review(mr, set())  # nothing open: hidden
    state = await saved_state(mr)
    await report_failure(mr.gitlab, mr.snapshot.ref, state, Message(id="x", text="⚠️ AI review failed."))
    note = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert note is not None and not note.hidden and mr.mr.drafts == []
    assert "⚠️ AI review failed." in note.body and "No open issues" not in note.body
    assert (await saved_state(mr)).last_reviewed_sha == state.last_reviewed_sha  # the state moved along


async def test_each_open_issue_is_explained_in_two_or_three_sentences_under_the_table(mr: Mr) -> None:
    written = POOL[0].model_copy(update={"brief": "One. Two. Three. Four is too many."})
    unsafe = POOL[1].model_copy(update={"brief": "/close @dev <!-- x"})
    await review_with(mr, [written, unsafe, POOL[2]])
    body = (await mr.gitlab.find_summary_note(mr.snapshot.ref)).body  # type: ignore[union-attr]
    table_end = body.index("| Broad try |")
    bullets = [line for line in body.split("\n") if line.startswith("- **")]
    assert body.index(bullets[0]) > table_end  # below the table
    assert bullets == [  # in the table's order
        "- **SQL built by concatenation** — One. Two. Three.",  # never more than three sentences
        "- **Broad try** — Explained.",  # the model wrote none: the explanation's start
        "- **User id from the query string** — &#47;close @​dev &lt;!-- x",  # shown, never run
    ]


async def test_a_finding_posted_before_briefs_takes_one_from_its_thread(mr: Mr) -> None:
    old = _finding("high", "services/pipeline/export.py", 5, "Broad try", "try:", explanation="A. B. C. D.")
    await review_with(mr, [old])
    (summary,) = [d for d in _discussions(mr) if d.notes[0].body.startswith("<!-- ai-review:summary -->")]
    summary.notes[0].body = re.sub(r',"brief":"[^"]*"', "", summary.notes[0].body)  # as an older reviewer
    assert '"brief"' not in summary.notes[0].body
    await review_with(mr, [])
    body = (await mr.gitlab.find_summary_note(mr.snapshot.ref)).body  # type: ignore[union-attr]
    assert "- **Broad try** — A. B. C." in body


async def test_the_service_links_the_note_only_while_it_is_shown(mr: Mr) -> None:
    from typing import cast

    from ai_review.application.service import ReviewService

    service = ReviewService(
        store=cast(Any, None), gitlab=mr.gitlab, mr_state=mr.store, settings=cast(Any, None)
    )
    await review(mr, {0})
    url = await service.summary_note_url(mr.snapshot.ref)
    assert url is not None and "#note_" in url
    await review(mr, set())  # nothing open: the note is gone, the draft is the bot's alone
    assert await service.summary_note_url(mr.snapshot.ref) is None


async def test_a_dry_run_says_when_there_would_be_no_note(mr: Mr) -> None:
    from ai_review.adapters.gitlab.dry_run import DryRunGitLab

    dry = DryRunGitLab(mr.gitlab)
    await publish(
        gitlab=dry,
        store=SummaryNoteStore(dry),
        mr=mr.snapshot,
        result=_result(mr.snapshot, [], []),
        rules=RULES,
    )
    assert "no summary note (nothing open; state kept hidden):\n### 🤖 AI review" in dry.report()
    assert _discussions(mr) == [] and mr.mr.drafts == []  # nothing written
