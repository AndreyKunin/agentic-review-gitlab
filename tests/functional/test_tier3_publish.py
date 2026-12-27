"""F-T3-PUB: publishing a review through the real Tier 3 service (design §4.12, §3.6, §4.7; plan T9).

The MCP client plays the developer's agent: it gets the brief, then submits a result built from it. The
tests check what the emulator holds afterwards. The service never reads the code: a finding's file, line and
evidence are what the agent checked in its checkout.
"""

import asyncio
import contextlib
import json
from collections.abc import Iterator
from typing import Any

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import CallToolResult, TextContent

from ai_review.application.steps.model import CandidateSubmission, FindingData
from ai_review.application.steps.publish import thread_body
from tests.functional.harness import SERVICE, Harness, Mr

SKILL = 2
SQL: dict[str, Any] = {
    "severity": "critical",
    "category": "security",
    "file": "services/pipeline/db.py",
    "line": 2,
    "title": "SQL built by concatenation",
    "explanation_md": "User input reaches the query.",
    "brief": "The query is built from user input.",
    "evidence": 'conn.execute("SELECT',
    "secret": False,
}
NULLS: dict[str, Any] = {
    "severity": "medium",
    "category": "correctness",
    "file": "services/pipeline/migrations/0002_exports.py",
    "line": 1,
    "title": "NOT NULL without default",
    "explanation_md": "Existing rows break the migration.",
    "brief": "The migration fails on a table with rows.",
    "evidence": "NOT NULL",
    "secret": False,
}


@pytest.fixture
def local(env: Harness) -> Iterator[Harness]:
    env.start_service(env.local_defaults(local_reviews__per_person_per_hour=1000))
    yield env
    env.stop_service()


class Agent:
    """The developer's agent, as far as the service sees it: the two tools."""

    def __init__(self, env: Harness, mr: Mr, who: str = "dev") -> None:
        self.env, self.mr, self.token = env, mr, env.oauth_token(who)

    async def call(self, tool: str, **args: Any) -> CallToolResult:
        args = {"project": self.mr.project, "mr": self.mr.iid, "skill_version": SKILL} | args
        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {self.token}"}, timeout=120) as http,
            Client(streamable_http_client(f"{SERVICE}/mcp", http_client=http)) as client,
        ):
            return await client.call_tool(tool, args)

    async def brief(self) -> dict[str, Any]:
        result = await self.call("ai_review_brief")
        assert not result.is_error, result.content
        found: dict[str, Any] | None = result.structured_content
        assert found is not None
        return found

    async def submit(
        self, brief: dict[str, Any], *findings: dict[str, Any], **changes: Any
    ) -> CallToolResult:
        result: dict[str, Any] = {
            "schema_version": 1,
            "findings": list(findings),
            "severity_threshold": "high",
        } | changes.pop("result", {})
        args: dict[str, Any] = {
            "version": brief["version"],
            "fingerprint": brief["fingerprint"],
            "fingerprint_hmac": brief["fingerprint_signature"],
            "head_sha": brief["head_sha"],
            "result": result,
            "agent": "Claude Code",
            "model": "claude-opus-5-5",
        } | changes
        return await self.call("ai_review_submit", **args)

    async def review(self, *findings: dict[str, Any], **changes: Any) -> dict[str, Any]:
        answer = await self.submit(await self.brief(), *findings, **changes)
        assert not answer.is_error, answer.content
        found: dict[str, Any] | None = answer.structured_content
        assert found is not None
        return found


def refusal(result: CallToolResult) -> dict[str, Any]:
    assert result.is_error
    block = result.content[0]
    assert isinstance(block, TextContent)
    found: dict[str, Any] = json.loads(block.text)
    return found


def writes(env: Harness) -> list[dict[str, Any]]:
    return [c for c in env.gitlab_calls() if c["method"] != "GET"]


async def test_f_t3_pub_01_a_first_review_posts_as_tier2_with_the_attribution(local: Harness) -> None:
    mr = local.mr()
    answer = await Agent(local, mr).review(SQL, NULLS)
    assert (answer["version"], answer["new_threads"], answer["summary_only"]) == (1, 1, 1)
    (thread,) = local.threads(mr)
    first = thread["notes"][0]["body"]
    as_tier2 = CandidateSubmission(**{k: v for k, v in SQL.items() if k != "secret"})  # Tier 2 has no flag
    tier2 = thread_body(FindingData.from_submission(as_tier2, "x"), placed=True)
    # Tier 2's text for the same finding: head, title, explanation, evidence; then the hidden details and,
    # in Tier 3, the attribution marker
    assert first.split("\n\n")[:4] == tier2.split("\n\n")[:4]
    assert "<!-- ai-review:by " in first
    summary = local.summary(mr)
    assert summary is not None and "<!-- ai-review:by " in summary
    assert (
        "Last review requested by @\u200bdev with Claude Code (claude-opus-5-5), review version 1." in summary
    )
    assert "Last review requested" not in first
    assert answer["summary_note_url"].endswith(f"#note_{_summary_note_id(local, mr)}")


def _summary_note_id(env: Harness, mr: Mr) -> int:
    for discussion in env.inspect(mr)["discussions"]:
        if discussion["notes"][0]["body"].startswith("<!-- ai-review:summary -->"):
            note_id: int = discussion["notes"][0]["id"]
            return note_id
    raise AssertionError("no summary note")


async def test_f_t3_pub_02_a_second_review_resolves_a_fixed_finding(local: Harness) -> None:
    mr = local.mr()
    agent = Agent(local, mr)
    await agent.review(SQL)
    brief = await agent.brief()
    assert brief["last_reviewed_sha"] == brief["head_sha"]  # the agent reviews last_reviewed_sha..head
    (opened,) = brief["open_findings"]
    recheck = {"id": opened["label"], "status": "fixed", "reason": "Bound parameters now."}
    answer = await agent.submit(brief, result={"rechecks": [recheck]})
    assert answer.structured_content is not None and answer.structured_content["version"] == 2
    (thread,) = local.threads(mr)
    assert thread["notes"][0]["resolved"] and thread["notes"][-1]["body"].startswith("✅ Fixed in")


async def test_f_t3_pub_03_a_person_replied_while_the_developer_reviewed(local: Harness) -> None:
    mr = local.mr()
    agent = Agent(local, mr)
    await agent.review(SQL)
    brief = await agent.brief()
    local.reply(mr, local.threads(mr)[0]["id"], "This is fine, the input is validated upstream.")
    before = len(writes(local))
    found = refusal(await agent.submit(brief, NULLS))
    assert (found["status"], found["name"]) == (409, "version-conflict")
    assert len(writes(local)) == before
    assert (await agent.brief())["version"] == 1


async def test_f_t3_pub_04_two_clients_at_once(local: Harness) -> None:
    mr = local.mr()
    first, second = Agent(local, mr), Agent(local, mr, who="ops")
    brief = await first.brief()
    answers = await asyncio.gather(first.submit(brief, SQL), second.submit(brief, SQL))
    assert sorted(a.is_error for a in answers) == [False, True]
    loser = next(a for a in answers if a.is_error)
    assert (refusal(loser)["status"], refusal(loser)["name"]) == (409, "version-conflict")
    assert len(local.threads(mr)) == 1


async def test_f_t3_pub_05_a_push_while_the_developer_reviewed(local: Harness) -> None:
    mr = local.mr()
    agent = Agent(local, mr)
    brief = await agent.brief()
    local.push(mr, {"services/pipeline/extra.py": "x = 1\n"})
    found = refusal(await agent.submit(brief, SQL))
    assert (found["status"], found["name"]) == (409, "head-moved")
    assert local.threads(mr) == []


async def test_f_t3_pub_06_the_mr_is_merged_while_the_developer_reviewed(local: Harness) -> None:
    mr = local.mr()
    agent = Agent(local, mr)
    brief = await agent.brief()
    local.gitlab.post(f"{mr.control_path}/update", json={"state": "merged"}).raise_for_status()
    found = refusal(await agent.submit(brief, SQL))
    assert (found["status"], found["name"]) == (409, "mr-closed")


async def test_f_t3_pub_07_a_finding_gitlab_cannot_place_goes_on_the_mr(local: Harness) -> None:
    mr = local.mr()
    answer = await Agent(local, mr).review(SQL | {"line": 9999})
    assert len(answer["moved_to_mr"]) == 1
    (thread,) = local.threads(mr)
    assert "position" not in thread["notes"][0] or not thread["notes"][0].get("position")


async def test_f_t3_pub_08_gitlab_breaks_off_then_a_new_review_completes(local: Harness) -> None:
    mr = local.mr()
    agent = Agent(local, mr)
    local.gitlab_fault(r"/draft_notes/bulk_publish$", 500, times=1, method="POST")
    found = refusal(await agent.submit(await agent.brief(), SQL, NULLS))
    assert (found["status"], found["name"], found["version"]) == (502, "partly-applied", 1)
    answer = await agent.review(SQL, NULLS)
    assert answer["version"] == 2
    assert len(local.threads(mr)) == 1 and local.summary(mr) is not None


async def test_f_t3_pub_09_gitlab_unavailable_before_the_first_write(local: Harness) -> None:
    mr = local.mr()
    agent = Agent(local, mr)
    brief = await agent.brief()
    local.gitlab_fault(r"/merge_requests/\d+/discussions$", 503, times=3, method="GET")
    found = refusal(await agent.submit(brief, SQL))
    assert (found["status"], found["name"]) == (503, "gitlab-unavailable")
    answer = await agent.submit(brief, SQL)  # the same result again
    assert answer.structured_content is not None and answer.structured_content["version"] == 1


async def test_f_t3_pub_10_a_reason_judged_valid_accepts_the_finding(local: Harness) -> None:
    mr = local.mr()
    agent = Agent(local, mr)
    await agent.review(SQL)
    discussion = local.threads(mr)[0]["id"]
    local.reply(mr, discussion, "Only internal callers reach this.")
    local.person(mr, discussion, "resolve")
    brief = await agent.brief()
    (judged,) = brief["threads"]
    judgment = {"id": judged["label"], "verdict": "valid", "reason": "Only internal callers."}
    await agent.submit(brief, result={"judgments": [judgment]})
    thread = local.threads(mr)[0]
    assert thread["notes"][0]["resolved"] and thread["notes"][-1]["body"].startswith("👍 Accepted")
    states = {f["state"] for f in (local.state_block(mr) or {})["findings"].values()}
    assert states == {"accepted"}


async def test_f_t3_pub_11_an_invalid_reason_reopens_once_then_the_person_has_the_last_word(
    local: Harness,
) -> None:
    mr = local.mr()
    agent = Agent(local, mr)
    await agent.review(SQL)
    discussion = local.threads(mr)[0]["id"]
    local.reply(mr, discussion, "Not a problem.")
    local.person(mr, discussion, "resolve")
    brief = await agent.brief()
    judgment = {
        "id": brief["threads"][0]["label"],
        "verdict": "invalid",
        "reason": "Input is user-controlled.",
    }
    await agent.submit(brief, result={"judgments": [judgment]})
    thread = local.threads(mr)[0]
    assert (
        not thread["notes"][0]["resolved"] and "<!-- ai-review:objection -->" in thread["notes"][-1]["body"]
    )
    local.person(mr, discussion, "resolve")
    brief = await agent.brief()
    assert brief["threads"] == []  # nothing to judge: the person has the last word
    await agent.submit(brief)
    states = {f["state"] for f in (local.state_block(mr) or {})["findings"].values()}
    assert states == {"accepted"}


async def test_f_t3_pub_12_the_mrs_author_publishes(local: Harness) -> None:
    mr = local.mr()
    author = local.inspect(mr)["mr"]["author"]["username"]
    await Agent(local, mr, who=author).review(SQL)
    assert f"requested by @\u200b{author} " in (local.summary(mr) or "")


async def test_f_t3_pub_13_three_hundred_findings_get_three_hundred_threads(local: Harness) -> None:
    mr = local.mr()
    many = [SQL | {"severity": "high", "evidence": f"value_{n} = {n}", "line": None} for n in range(300)]
    answer = await Agent(local, mr).review(*many)
    assert (answer["new_threads"], answer["summary_only"]) == (300, 0)
    assert len(local.threads(mr)) == 300


async def test_f_t3_pub_14_text_is_posted_after_safe_text_and_a_secret_masked(local: Harness) -> None:
    mr = local.mr()
    commands = SQL | {"explanation_md": "@ops\n/close"}  # a quick action only at the start of a line
    secret = SQL | {
        "category": "security",  # the agent's flag decides, not the category (user decision 2026-12-25)
        "secret": True,
        "line": 3,
        "title": "hunter2-real-value",
        "evidence": 'password = "hunter2-real-value"',
    }
    await Agent(local, mr).review(commands, secret)
    bodies = [t["notes"][0]["body"] for t in local.threads(mr)]
    assert any("@\u200bops\n&#47;close" in b for b in bodies)
    assert any("[REDACTED: secret " in b for b in bodies)
    assert not [n for d in local.threads(mr) for n in d["notes"] if "hunter2" in n["body"]]


@pytest.mark.parametrize(
    "tamper", [{"version": 3}, {"fingerprint": "0" * 64}, {"fingerprint_hmac": "1" * 64}]
)
async def test_f_t3_pub_15_a_tampered_brief_is_refused(local: Harness, tamper: dict[str, Any]) -> None:
    mr = local.mr()
    agent = Agent(local, mr)
    found = refusal(await agent.submit(await agent.brief(), SQL, **tamper))
    assert (found["status"], found["name"]) == (422, "brief-mismatch")
    assert local.threads(mr) == [] and local.summary(mr) is None and writes(local) == []


async def test_f_t3_pub_16_a_service_killed_during_a_publish(env: Harness) -> None:
    env.start_service(env.local_defaults(local_reviews__lease_timeout_seconds=5))
    try:
        mr = env.mr()
        agent = Agent(env, mr)
        brief = await agent.brief()
        # the publish stalls in its bulk publish, after its drafts were written, and the service is killed
        env.gitlab_fault(r"/draft_notes/bulk_publish$", 500, times=1, method="POST", delay_s=20)
        stalled = asyncio.ensure_future(agent.submit(brief, SQL))
        await asyncio.sleep(3)
        env.kill_and_restart_service()
        stalled.cancel()
        with contextlib.suppress(BaseException):
            await stalled
        answer = await agent.review(SQL)  # waits for the stopped lease to time out, then takes it over
        assert answer["version"] == 1
        assert len(env.threads(mr)) == 1
    finally:
        env.stop_service()
