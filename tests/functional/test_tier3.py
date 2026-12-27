"""F-T3-BRIEF: the brief over MCP, through the real Tier 3 service (design §5.8, §5.9; plan T5, milestone
M-T1).

The product image runs ``ai-review serve`` with a Tier 3 ``defaults.yaml`` and no model. An MCP client — the
SDK's own — signs in with an OAuth token that gitlab-emu issued, and asks for the brief over Streamable HTTP.
Plain HTTP is allowed here only by ``AI_REVIEW_ALLOW_PLAIN_HTTP=1``; production is HTTPS only.
"""

import json
from collections.abc import Iterator
from typing import Any

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import CallToolResult, TextContent

from ai_review.application.local_review import Brief
from tests.functional.harness import DEV_TOKEN, GITLAB, SERVICE, Harness, Mr
from tests.unit.engine.test_engine_with_emu import SCENARIO

SKILL = 2  # the template's min_skill_version


@pytest.fixture
def local(env: Harness) -> Iterator[Harness]:
    """Tier 3: the service runs with the built-in Tier 3 template and the test client id."""
    env.start_service(env.local_defaults())
    yield env
    env.stop_service()


async def brief(token: str, mr: Mr, **changes: Any) -> CallToolResult:
    args = {"project": mr.project, "mr": mr.iid, "skill_version": SKILL} | changes
    async with (
        httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30) as http,
        Client(streamable_http_client(f"{SERVICE}/mcp", http_client=http)) as client,
    ):
        return await client.call_tool("ai_review_brief", args)


def refusal(result: CallToolResult) -> int:
    assert result.is_error
    block = result.content[0]
    assert isinstance(block, TextContent)
    status: int = json.loads(block.text)["status"]
    return status


def post_without_sdk(token: str | None) -> httpx.Response:
    headers = {"Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.post(f"{SERVICE}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=headers)


async def test_f_t3_brief_01_a_developer_gets_the_brief_of_an_open_mr(local: Harness) -> None:
    mr = local.mr()
    result = await brief(local.oauth_token(), mr)
    assert not result.is_error
    found = result.structured_content
    assert found is not None
    assert set(found) == set(Brief.model_fields)  # every field of design §4.10
    assert (found["project_id"], found["mr_iid"], found["publish"]) == (mr.project_id, mr.iid, True)
    paths = {call["path"] for call in local.gitlab_calls()}
    assert not [p for p in paths if "/repository/" in p or p.endswith(("/diffs", "/commits"))]  # a facade


def test_f_t3_brief_02_without_a_token_the_client_learns_where_to_sign_in(local: Harness) -> None:
    answer = post_without_sdk(None)
    assert answer.status_code == 401
    challenge = answer.headers["www-authenticate"]
    metadata_url = challenge.split('resource_metadata="', 1)[1].split('"', 1)[0]
    assert 'scope="read_user"' in challenge
    metadata = httpx.get(metadata_url).json()
    assert metadata["authorization_servers"] == [GITLAB]
    assert metadata["resource"] == f"{SERVICE}/mcp"


@pytest.mark.parametrize("kind", ["another application", "more scopes", "a personal access token"])
def test_f_t3_brief_03_a_token_not_made_for_the_service_gets_401(local: Harness, kind: str) -> None:
    if kind == "another application":
        token = local.oauth_token(client_id="9" * 64)
    elif kind == "more scopes":
        token = local.oauth_token(scopes=("read_user", "api"))
    else:
        token = DEV_TOKEN
    answer = post_without_sdk(token)
    assert answer.status_code == 401
    assert 'error="invalid_token"' in answer.headers["www-authenticate"]


async def test_f_t3_brief_04_a_reporter_is_refused(local: Harness) -> None:
    # A blocked user: GitLab's answer is not recorded, so gitlab-emu does not emulate it (U-T3-AUTH-08)
    assert refusal(await brief(local.oauth_token("reporter"), local.mr())) == 403


async def test_f_t3_brief_05_a_fork_mr_is_refused(local: Harness) -> None:
    assert refusal(await brief(local.oauth_token(), local.mr(fork=True))) == 403


async def test_f_t3_brief_06_a_merged_mr_gets_a_brief_that_may_not_be_published(local: Harness) -> None:
    mr = local.mr()
    local.gitlab.post(f"{mr.control_path}/update", json={"state": "merged"}).raise_for_status()
    result = await brief(local.oauth_token(), mr)
    assert result.structured_content is not None and result.structured_content["publish"] is False


async def test_f_t3_brief_07_an_old_skill_is_told_to_update(local: Harness) -> None:
    assert refusal(await brief(local.oauth_token(), local.mr(), skill_version=SKILL - 1)) == 426


async def test_f_t3_brief_08_too_many_requests_are_refused_for_that_person_only(env: Harness) -> None:
    env.start_service(env.local_defaults(local_reviews__per_person_per_hour=2))
    try:
        mr = env.mr()
        dev = env.oauth_token()
        answers = [await brief(dev, mr) for _ in range(3)]
        assert [a.is_error for a in answers] == [False, False, True]
        assert refusal(answers[2]) == 429
        assert not (await brief(env.oauth_token("ops"), mr)).is_error  # ops: Maintainer
    finally:
        env.stop_service()


async def test_f_t3_inst_02_a_tier_2_reviews_findings_are_the_first_tier_3_briefs_open_findings(
    env: Harness,
) -> None:
    """design §8.9: an installation moved from Tier 2 to Tier 3 keeps the MRs' findings — the threads and the
    state block are the same — and the next brief lists them (plan T13)."""
    env.start_service()  # Tier 2
    try:
        env.scenario(SCENARIO)
        mr = env.mr()
        assert env.submit(mr).code == 1  # blocked: the critical SQL finding
        reviewed = {t["notes"][0]["position"]["new_path"] for t in env.threads(mr)}
    finally:
        env.stop_service()
    env.start_service(env.local_defaults())  # the same GitLab, now Tier 3
    try:
        result = await brief(env.oauth_token(), mr)
        assert not result.is_error, result.content
        found = result.structured_content
        assert found is not None
        opened = found["open_findings"]
        assert [o["label"] for o in opened] == ["O1", "O2"]
        assert {o["file"] for o in opened} == reviewed
        assert found["last_reviewed_sha"] == found["head_sha"]
    finally:
        env.stop_service()
