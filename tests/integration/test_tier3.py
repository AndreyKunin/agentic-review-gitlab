"""I-T3: the Tier 3 service, installed with the Helm chart next to the real GitLab (tier-3 test plan §5; plan
T12). The coding agent is the MCP SDK's client, but every token comes from the real GitLab through the real
browser sign-in with PKCE (``tests/support/gitlab_sign_in.py``), as the agent's app gets it.

The service is the release ``ai-review-local`` in the namespace of the same name, reached through the
cluster's ingress by its host name (``provision.LOCAL_SERVICE_HOST``).

No test waits for a time or limits one: each waits for the event it needs (an answer, a log line of the
service, a Kubernetes watch), and no client has a time limit."""

import asyncio
import contextlib
import json
import os
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import CallToolResult, TextContent

from ai_review.domain.review_state import NoteKind, find_finding_markers, read_attribution
from ai_review.domain.secrets import SecretValue
from ai_review.domain.signing import Signer
from tests.emulators.gitlab_emu.app import create_emulator
from tests.integration.harness import It, Mr
from tests.integration.provision import LOCAL_SERVICE_HOST, OAUTH_CALLBACK
from tests.support.gitlab_sign_in import sign_in

NAMESPACE = "ai-review-local"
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
}
USER_ID: dict[str, Any] = {
    "severity": "high",
    "category": "security",
    "file": "services/pipeline/routes/exports.py",
    "line": 2,
    "title": "User id from the query string",
    "explanation_md": "Anyone can export another user's data.",
    "brief": "The user id comes from the request.",
    "evidence": "request.query_params['user_id']",
}


def gitlab() -> str:
    return f"http://{os.environ['IT_HOST']}"


def service_url() -> str:
    return f"http://{LOCAL_SERVICE_HOST}:{os.environ['IT_SERVICE_PORT']}"


@cache
def _state() -> dict[str, Any]:
    found: dict[str, Any] = json.loads((Path(os.environ["IT_STATE"]) / "state.json").read_bytes())
    return found


@cache
def token(role: str, application: str = "oauth") -> str:
    """A person's OAuth token from the real GitLab, signed in once per run (kept in memory only)."""
    user = _state()["users"][role]
    client_id = _state()[application]["client_id"]
    answer = sign_in(gitlab(), user["username"], user["password"], client_id, OAUTH_CALLBACK)
    assert answer["scope"] == "read_user"
    found: str = answer["access_token"]
    return found


class Agent:
    """The developer's agent, as the service sees it: the two tools, with a person's token."""

    def __init__(self, mr: Mr, bearer: str) -> None:
        self.mr, self.bearer = mr, bearer

    async def call(self, tool: str, **args: Any) -> CallToolResult:
        args = {"project": str(self.mr.project_id), "mr": self.mr.iid, "skill_version": SKILL} | args
        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {self.bearer}"}, timeout=None) as http,
            Client(streamable_http_client(f"{service_url()}/mcp", http_client=http)) as client,
        ):
            return await client.call_tool(tool, args)

    async def brief(self) -> dict[str, Any]:
        """The brief; asked again at once while GitLab prepares a new MR's diff (409 ``mr-not-ready``), as the
        agent's instructions say: the next answer is the event, no clock."""
        while (result := await self.call("ai_review_brief")).is_error and _named(result, "mr-not-ready"):
            pass
        assert not result.is_error, result.content
        found: dict[str, Any] | None = result.structured_content
        assert found is not None
        return found

    async def submit(self, brief: dict[str, Any], *findings: dict[str, Any], **result: Any) -> CallToolResult:
        sent = {"schema_version": 1, "findings": list(findings), "severity_threshold": "high"} | result
        return await self.call(
            "ai_review_submit",
            version=brief["version"],
            fingerprint=brief["fingerprint"],
            fingerprint_hmac=brief["fingerprint_signature"],
            head_sha=brief["head_sha"],
            result=sent,
            agent="integration test",
        )


def _named(result: CallToolResult, name: str) -> bool:
    block = result.content[0]
    return isinstance(block, TextContent) and json.loads(block.text).get("name") == name


def refusal(result: CallToolResult) -> dict[str, Any]:
    assert result.is_error
    block = result.content[0]
    assert isinstance(block, TextContent)
    found: dict[str, Any] = json.loads(block.text)
    return found


def answer(result: CallToolResult) -> dict[str, Any]:
    assert not result.is_error, result.content
    found: dict[str, Any] | None = result.structured_content
    assert found is not None
    return found


def bot_threads(it: It, mr: Mr) -> list[dict[str, Any]]:
    return [
        d
        for d in it.discussions(mr)
        if d["notes"][0]["author"]["username"] == it.bot and find_finding_markers(d["notes"][0]["body"])
    ]


@pytest.fixture
def mr(it: It) -> Mr:
    return it.mr("tier3")


# ── I-T3-01 to 03: the sign-in ───────────────────────────────────────────────


async def test_i_t3_01_the_real_oauth_round_trip_then_the_brief(mr: Mr) -> None:
    brief = await Agent(mr, token("dev")).brief()
    assert (brief["mr_iid"], brief["publish"], brief["version"]) == (mr.iid, True, 0)
    async with httpx.AsyncClient(timeout=None) as http:
        metadata = (await http.get(f"{service_url()}/.well-known/oauth-protected-resource/mcp")).json()
    assert metadata["authorization_servers"] == [gitlab()]
    assert metadata["scopes_supported"] == ["read_user"]


@pytest.mark.parametrize(
    "kind", ["a personal access token", "a second application's token", "a revoked token"]
)
def test_i_t3_02_a_token_not_made_for_the_service_gets_401(it: It, kind: str) -> None:
    if kind == "a personal access token":
        bearer = it.users["dev"]["token"]
    elif kind == "a second application's token":
        bearer = token("dev", "oauth_other")
    else:  # GitLab's tokens live two hours: a revoked one stands for an expired one, both are dead to GitLab
        user = _state()["users"]["ops"]
        client_id = _state()["oauth"]["client_id"]
        bearer = sign_in(
            f"http://{os.environ['IT_HOST']}", user["username"], user["password"], client_id, OAUTH_CALLBACK
        )["access_token"]
        revoked = httpx.post(
            f"http://{os.environ['IT_HOST']}/oauth/revoke", data={"token": bearer, "client_id": client_id}
        )
        assert revoked.status_code == 200
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    headers = {"Authorization": f"Bearer {bearer}", "Accept": "application/json, text/event-stream"}
    refused = httpx.post(f"{service_url()}/mcp", json=ping, headers=headers, timeout=None)
    assert refused.status_code == 401 and 'error="invalid_token"' in refused.headers["www-authenticate"]


async def test_i_t3_03_someone_who_is_not_a_member_gets_403(mr: Mr) -> None:
    found = refusal(await Agent(mr, token("out")).call("ai_review_brief"))
    assert found["status"] == 403


# ── I-T3-04 to 06: publishing ────────────────────────────────────────────────


async def test_i_t3_04_a_publish_to_a_real_mr(it: It, mr: Mr) -> None:
    agent = Agent(mr, token("dev"))
    published = answer(await agent.submit(await agent.brief(), SQL, USER_ID))
    assert (published["version"], published["new_threads"], published["moved_to_mr"]) == (1, 2, [])
    threads = it.threads(mr)  # on lines of the diff
    placed = {t["notes"][0]["position"]["new_path"]: t["notes"][0]["position"]["new_line"] for t in threads}
    assert placed == {SQL["file"]: 2, USER_ID["file"]: 2}
    signer = Signer(SecretValue(_state()["signing_key"]))
    dev = _state()["users"]["dev"]
    for thread in threads:
        first = thread["notes"][0]["body"]
        (finding,) = find_finding_markers(first)
        by = read_attribution(signer, first, NoteKind.THREAD, finding)
        assert by is not None and (by.user_id, by.username, by.version) == (dev["id"], dev["username"], 1)
    summary = it.summary(mr)
    assert summary is not None and read_attribution(signer, summary, NoteKind.SUMMARY, None) is not None
    assert (
        f"Last review requested by @\u200b{dev['username']} with integration test, review version 1."
        in summary
    )


async def test_i_t3_05_a_persons_reply_between_the_brief_and_the_submit(it: It, mr: Mr) -> None:
    agent = Agent(mr, token("dev"))
    answer(await agent.submit(await agent.brief(), SQL))
    brief = await agent.brief()
    (thread,) = bot_threads(it, mr)
    it._ok(
        it.dev.post(
            f"/projects/{mr.project_id}/merge_requests/{mr.iid}/discussions/{thread['id']}/notes",
            json={"body": "The input is validated upstream."},
        )
    )
    found = refusal(await agent.submit(brief, USER_ID))
    assert (found["status"], found["name"]) == (409, "version-conflict")
    assert len(bot_threads(it, mr)) == 1


async def test_i_t3_06_two_submits_at_the_same_moment(it: It, mr: Mr) -> None:
    dev, ops = Agent(mr, token("dev")), Agent(mr, token("ops"))
    brief = await dev.brief()
    results = await asyncio.gather(dev.submit(brief, SQL), ops.submit(brief, SQL))
    assert sorted(r.is_error for r in results) == [False, True]
    loser = refusal(next(r for r in results if r.is_error))
    assert (loser["status"], loser["name"]) == (409, "version-conflict")
    assert len(bot_threads(it, mr)) == 1


# ── I-T3-09: the pod killed during a publish ─────────────────────────────────


def kubectl(*args: str, check: bool = True) -> str:
    """``kubectl`` in the k3s node; it ends when kubectl does."""
    done = subprocess.run(
        ["docker", "exec", "-i", os.environ["IT_SERVER"], "kubectl", *args], capture_output=True, text=True
    )
    if check:
        assert done.returncode == 0, done.stderr
    return done.stdout if done.returncode == 0 else ""


def first_line(args: list[str], wanted: Callable[[str], bool]) -> str:
    """Follows a streaming ``kubectl`` (``logs -f``, ``get -w``) until a line is ``wanted``; that line."""
    command = ["docker", "exec", "-i", os.environ["IT_SERVER"], "kubectl", *args]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as stream:  # closes the pipe, waits
        assert stream.stdout is not None
        try:
            for line in stream.stdout:
                if wanted(line):
                    return line.strip()
            raise AssertionError(f"kubectl {' '.join(args)} ended before the line it waited for")
        finally:
            stream.kill()


def service_pod() -> str:
    selector = f"app.kubernetes.io/instance={NAMESPACE}"
    (name,) = kubectl("-n", NAMESPACE, "get", "pods", "-l", selector, "-o", "name").split()
    return name


FOREVER = "--timeout=-1s"  # kubectl wait's own default is 30 s: here the event decides, not a clock


async def test_i_t3_09_the_pod_killed_during_a_publish(it: It, mr: Mr) -> None:
    agent = Agent(mr, token("dev"))
    many = [SQL | {"severity": "high", "line": None, "evidence": f"value_{n} = {n}"} for n in range(150)]
    brief = await agent.brief()
    old = service_pod()
    taken = f"holds the lease of MR {mr.project_id}!{mr.iid}"  # this test's own MR: no other line has it
    # the pod's whole log is followed, from its start: the line cannot pass before the stream is attached
    follow = ["-n", NAMESPACE, "logs", "-f", old]
    following = asyncio.create_task(asyncio.to_thread(first_line, follow, lambda line: taken in line))
    publishing = asyncio.create_task(agent.submit(brief, *many))
    await following  # the service holds the lease and is publishing 150 threads: it is killed now
    kubectl("-n", NAMESPACE, "delete", old, "--grace-period=0", "--force", "--wait=false")
    publishing.cancel()
    with contextlib.suppress(BaseException):
        await publishing
    selector = f"app.kubernetes.io/instance={NAMESPACE}"
    watch = ["-n", NAMESPACE, "get", "pods", "-l", selector, "-w", "-o", "name"]
    new = await asyncio.to_thread(first_line, watch, lambda line: line.strip() not in ("", old))
    kubectl("-n", NAMESPACE, "wait", "--for=condition=Ready", new, FOREVER)
    serving = f"--for=jsonpath={{.subsets[0].addresses[0].targetRef.name}}={new.removeprefix('pod/')}"
    kubectl("-n", NAMESPACE, "wait", serving, f"endpoints/{NAMESPACE}", FOREVER)
    redone = answer(await agent.submit(await agent.brief(), *many))  # the stopped lease is taken over
    assert redone["version"] >= 1
    ids = [find_finding_markers(t["notes"][0]["body"])[0] for t in bot_threads(it, mr)]
    assert len(ids) == len(set(ids)) == 150  # every finding once, nothing doubled


# ── I-T3-10: the emulator answers the new calls as GitLab does ───────────────


def _keys(item: Any) -> set[str]:
    return set(item) if isinstance(item, dict) else set()


async def test_i_t3_10_the_emulators_answers_have_the_real_shape(it: It, mr: Mr) -> None:
    async with httpx.AsyncClient(base_url=gitlab(), timeout=None) as http:
        bearer = {"Authorization": f"Bearer {token('dev')}"}
        real = (await http.get("/oauth/token/info", headers=bearer)).json()
    emu = create_emulator(base_url="http://gitlab-emu")
    user = emu.state.add_user("someone", "someone-token")
    fake = emu.state.add_oauth_token(user, "c" * 64, ("read_user",))
    transport = httpx.ASGITransport(app=emu.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://gitlab-emu") as http:
        bearer = {"Authorization": f"Bearer {fake.token}"}
        emulated = (await http.get("/oauth/token/info", headers=bearer)).json()
    used = {"resource_owner_id", "scope", "expires_in", "application", "created_at"}
    assert used <= _keys(real) and used <= _keys(emulated)
    assert _keys(real["application"]) >= {"uid"} and _keys(emulated["application"]) >= {"uid"}
    project = it._ok(it.dev.get(f"/projects/{mr.project_id}"))
    assert {"http_url_to_repo", "ssh_url_to_repo", "path_with_namespace"} <= _keys(project)
    discussion = it.discussions(mr)
    for d in discussion:
        for note in d["notes"]:
            assert {"id", "updated_at", "system"} <= _keys(note)


# ── I-T3-11: an old merged MR ────────────────────────────────────────────────


async def test_i_t3_11_a_merged_mrs_head_can_still_be_fetched(it: It) -> None:
    """GitLab keeps ``refs/merge-requests/<iid>/head`` as long as the MR exists, and offers no API to remove
    it; what the agent needs when it is gone is ``head_sha`` itself (tier-3 §12). This records whether GitLab
    serves the head commit by its SHA after the merge and the source branch's deletion. The MR is a copy of
    main with one file of its own: merging it leaves the sample's main as the other tests need it."""
    mr = it.mr("tier3", branch="main", files={f"merged/{uuid.uuid4().hex[:6]}.txt": "merged\n"})
    brief = await Agent(mr, token("dev")).brief()
    ops = it.ops
    it._ok(
        ops.put(
            f"/projects/{mr.project_id}/merge_requests/{mr.iid}/merge",
            json={"should_remove_source_branch": True},
        )
    )
    merged = await Agent(mr, token("dev")).brief()
    assert merged["publish"] is False and merged["head_sha"] == brief["head_sha"]
    project = it._ok(it.dev.get(f"/projects/{mr.project_id}"))
    secret = it.users["dev"]["token"]
    url = project["http_url_to_repo"].replace(
        "http://localhost", f"http://oauth2:{secret}@{os.environ['IT_HOST']}"
    )
    fetched = await asyncio.to_thread(_fetch_commit, url, brief["head_sha"])
    assert fetched.returncode == 0, fetched.stderr.replace(secret, "***")


def _fetch_commit(url: str, sha: str) -> subprocess.CompletedProcess[str]:
    """Fetch one commit by its SHA alone, as the agent does when the MR's ref is gone (tier-3 §4.5)."""
    with tempfile.TemporaryDirectory() as folder:
        subprocess.run(["git", "init", "-q", folder], check=True)
        return subprocess.run(
            ["git", "-C", folder, "fetch", "-q", "--depth=1", url, sha],
            capture_output=True,
            text=True,
        )


# ── I-T3-12: the installation's Kubernetes security; no token in the logs ────


def test_i_t3_12_the_tier3_profile_is_as_hardened_as_tier2(it: It) -> None:
    namespace = json.loads(kubectl("get", "namespace", NAMESPACE, "-o", "json"))
    assert namespace["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"
    pods = json.loads(
        kubectl("-n", NAMESPACE, "get", "pods", "-l", "app.kubernetes.io/name=ai-review", "-o", "json")
    )
    (pod,) = [p for p in pods["items"] if p["status"].get("phase") == "Running"]
    assert pod["spec"]["automountServiceAccountToken"] is False
    for container in pod["spec"]["containers"]:
        context = container["securityContext"]
        assert context["allowPrivilegeEscalation"] is False and context["readOnlyRootFilesystem"] is True
        assert context["capabilities"]["drop"] == ["ALL"]
    policy = json.loads(kubectl("-n", NAMESPACE, "get", "networkpolicy", NAMESPACE, "-o", "json"))
    targets = [rule.get("to", []) for rule in policy["spec"]["egress"]]
    assert any(
        any(peer.get("ipBlock", {}).get("cidr") == f"{os.environ['IT_HOST']}/32" for peer in t)
        for t in targets
    )
    for rule in policy["spec"]["egress"]:  # only DNS and GitLab: read from the policy, nothing is probed
        if "to" not in rule:
            assert {p["port"] for p in rule["ports"]} == {53}, rule
        else:
            assert [peer["ipBlock"]["cidr"] for peer in rule["to"]] == [f"{os.environ['IT_HOST']}/32"], rule


def test_no_token_in_the_tier3_services_logs(it: It) -> None:
    logs = kubectl("-n", NAMESPACE, "logs", f"deploy/{NAMESPACE}", "--all-containers", check=False)
    secrets_seen = [token("dev"), it.users["bot"]["token"], _state()["signing_key"]]
    assert logs and not any(s in logs for s in secrets_seen)
