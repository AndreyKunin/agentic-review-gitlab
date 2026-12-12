"""``ai-review admin`` (plan step 16 part A; design §5.4, §8.4): F-CFG-06 and F-API-10 at unit level — the CLI
against the service in process and gitlab-emu, one transport routing by host."""

import asyncio
import io
import json
import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from ai_review.cli import main
from ai_review.ports.state import ConfigStatus
from tests.emulators.gitlab_emu.model import DEVELOPER, MAINTAINER
from tests.support import git_commits
from tests.support.gitlab_world import BASE, TOKENS
from tests.unit.http.conftest import SERVICE, Api

HOOK = "the-hook-secret"


class Hosts(httpx.AsyncBaseTransport):
    """The service in process and gitlab-emu, by host; any other host cannot be reached."""

    def __init__(self, api: Api) -> None:
        self.service = httpx.ASGITransport(app=api.app.app)
        self.gitlab = httpx.ASGITransport(app=api.world.emu.api)
        self.hosts = {httpx.URL(SERVICE).host: self.service, httpx.URL(BASE).host: self.gitlab}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        target = self.hosts.get(request.url.host)
        if target is None:  # no such host on this network
            raise httpx.ConnectError("name does not resolve", request=request)
        return await target.handle_async_request(request)


async def admin(api: Api, *args: str, **environ: str) -> tuple[int, str, str]:
    env = {"AI_REVIEW_SERVICE_URL": SERVICE, "GITLAB_TOKEN": TOKENS["maintainer"], **environ}
    out, err = io.StringIO(), io.StringIO()

    def run() -> int:
        async def go() -> int:
            async with httpx.AsyncClient(transport=Hosts(api)) as http:
                from ai_review import admin_client

                try:
                    return await admin_client.run_admin(_parse(args), env, out, http)
                except admin_client.AdminError as error:
                    print(f"ai-review admin: {error}", file=err)
                    return error.code

        return asyncio.run(go())

    code = await asyncio.to_thread(run)
    return code, out.getvalue(), err.getvalue()


async def _restart_asked(api: Api) -> None:
    """Until the service was asked to restart with the new revision (bounded: 10 s)."""
    for _ in range(200):
        if api.restarts:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("no restart was asked for")


def _parse(args: tuple[str, ...]) -> Any:
    from ai_review.cli import build_parser

    return build_parser().parse_args(["admin", *args])


def test_admin_needs_the_service_and_the_operators_token() -> None:
    out, err = io.StringIO(), io.StringIO()
    assert main(["admin", "configuration", "revisions"], environ={}, out=out, err=err) == 2
    assert (
        "GITLAB_TOKEN is not set" in err.getvalue() and "AI_REVIEW_SERVICE_URL is not set" in err.getvalue()
    )


# ── configuration (F-CFG-06) ─────────────────────────────────────────────────


async def test_f_cfg_06_get_names_its_revision_and_set_sends_it(api: Api, tmp_path: Path) -> None:
    target = tmp_path / "defaults.yaml"
    code, out, _ = await admin(api, "configuration", "get", "--output", str(target))
    assert code == 0 and out == f"revision 1 written to {target}\n"
    text = target.read_bytes().decode()
    assert text.startswith("# ai-review configuration revision: 1\n") and yaml.safe_load(text)["version"] == 1
    data = yaml.safe_load(text)
    data["budget"]["daily"]["max_input_tokens"] = 40_000_000
    target.write_bytes(
        ("# ai-review configuration revision: 1\n" + yaml.safe_dump(data, sort_keys=False)).encode()
    )
    code, out, err = await admin(api, "configuration", "set", str(target))
    assert (code, err) == (0, "")
    assert out == "revision 2 pending: budget.daily.max_input_tokens: 10000000 → 40000000\n"
    assert api.restarts == [1]
    code, out, _ = await admin(api, "configuration", "revisions")
    lines = out.splitlines()
    assert code == 0 and lines[0].split()[:2] == ["2", "pending"] and lines[1].split()[:2] == ["1", "active"]
    code, out, _ = await admin(api, "configuration", "revision", "2")
    assert code == 0 and yaml.safe_load(out)["summary"].startswith("budget.daily")


async def test_get_to_standard_output_replaces_an_older_revision_line(api: Api) -> None:
    code, out, _ = await admin(api, "configuration", "get")
    assert code == 0 and out.count("# ai-review configuration revision:") == 1


async def test_set_waits_until_the_service_runs_with_it(api: Api, tmp_path: Path) -> None:
    _, text, _ = await admin(api, "configuration", "get")
    target = tmp_path / "defaults.yaml"
    target.write_bytes(text.replace("max_reviews: 5", "max_reviews: 3").encode())

    async def restarted() -> None:  # what the re-executed service does with the pending revision
        await _restart_asked(api)
        await asyncio.sleep(0.2)
        await api.store.activate_config_revision(2)

    task = asyncio.create_task(restarted())
    code, out, err = await admin(api, "configuration", "set", str(target), "--wait")
    await task
    assert (code, err) == (0, "") and out.splitlines()[-1].startswith("revision 2 active since ")


async def test_set_reports_a_rejected_revision(api: Api, tmp_path: Path) -> None:
    _, text, _ = await admin(api, "configuration", "get")
    target = tmp_path / "defaults.yaml"
    target.write_bytes(text.replace("max_reviews: 5", "max_reviews: 4").encode())

    async def refused() -> None:
        await _restart_asked(api)
        await api.store.reject_config_revision(2, {"detail": "secrets (vault): https://v is unreachable"})

    task = asyncio.create_task(refused())
    code, _, err = await admin(api, "configuration", "set", str(target), "--wait")
    await task
    assert code == 1 and "revision 2 rejected: secrets (vault): https://v is unreachable" in err


async def test_set_refuses_an_invalid_file_with_its_problems(api: Api, tmp_path: Path) -> None:
    _, text, _ = await admin(api, "configuration", "get")
    target = tmp_path / "defaults.yaml"
    target.write_bytes(text.replace("mode: blocking", "mode: strict").encode())
    code, _, err = await admin(api, "configuration", "set", str(target))
    assert code == 1 and "422 The configuration cannot be applied" in err and "/gate/mode" in err
    assert api.restarts == []


async def test_set_needs_the_revision_it_is_based_on(api: Api, tmp_path: Path) -> None:
    target = tmp_path / "defaults.yaml"
    target.write_bytes(b"version: 1\n")
    code, _, err = await admin(api, "configuration", "set", str(target))
    assert code == 2 and "does not say which revision it is based on" in err
    code, _, err = await admin(api, "configuration", "set", str(target), "--if-match", "7")
    assert code == 2 and "412 The configuration changed since your GET" in err


async def test_an_unreachable_service(api: Api) -> None:
    code, _, err = await admin(api, "configuration", "get", AI_REVIEW_SERVICE_URL="http://nowhere.invalid")
    assert code == 2 and "is unreachable" in err


async def test_a_non_administrator(api: Api) -> None:
    code, _, err = await admin(api, "configuration", "get", GITLAB_TOKEN=TOKENS["dev"])
    assert code == 2 and "403" in err


# ── webhooks sync (F-API-10) ─────────────────────────────────────────────────


def _projects(api: Api) -> None:
    """3 enabled projects (one already hooked), 1 disabled, 1 forbidden — all maintained by the operator."""
    state = api.world.emu.state
    operator = next(u for u in state.users.values() if u.username == "maintainer")
    source = api.world.monorepo.repo
    for name, rules in [("enabled-a", "enabled: true"), ("enabled-b", "enabled: true"),
                        ("hooked", "enabled: true"), ("disabled", "enabled: false"),
                        ("forbidden", "enabled: true\nexternal_processing: forbidden")]:  # fmt: skip
        repo = Path(shutil.copytree(source, source.parent / f"{name}.git"))
        git_commits.commit(repo, "main", {"ai-review-rules.yaml": f"version: 1\n{rules}\n"})
        project = state.add_project(f"grp/{name}", repo)
        project.members[operator.id] = MAINTAINER
    hooked = next(p for p in state.projects.values() if p.path == "grp/hooked")
    from tests.emulators.gitlab_emu.model import Hook

    hooked.hooks.append(Hook(id=99, url=SERVICE + "/v1/gitlab-events", token=HOOK, note_events=True,
                             merge_requests_events=False, push_events=False))  # fmt: skip
    _ = DEVELOPER


async def test_f_api_10_webhooks_sync(api: Api) -> None:
    _projects(api)
    environ = {"GITLAB_URL": BASE, "GITLAB_WEBHOOK_SECRET": HOOK}
    code, out, _ = await admin(api, "webhooks", "sync", "--group", "grp", "--dry-run", **environ)
    assert (
        code == 0
        and "grp/enabled-a: would add the webhook" in out
        and out.endswith("0 webhooks added (dry run)\n")
    )
    state = api.world.emu.state
    assert [len(p.hooks) for p in state.projects.values() if p.path.startswith("grp/enabled")] == [0, 0]
    code, out, _ = await admin(api, "webhooks", "sync", "--group", "grp", **environ)
    assert code == 0
    assert "grp/enabled-a: webhook added" in out and "grp/enabled-b: webhook added" in out
    assert "grp/hooked: has the webhook" in out and "grp/disabled: skipped (not enabled)" in out
    assert "grp/forbidden: skipped (external_processing: forbidden)" in out
    added = next(p for p in state.projects.values() if p.path == "grp/enabled-a").hooks[0]
    assert (added.url, added.token, added.note_events, added.push_events) == (
        SERVICE + "/v1/gitlab-events",
        HOOK,
        True,
        False,
    )
    code, out, _ = await admin(api, "webhooks", "sync", "--group", "grp", **environ)
    assert code == 0 and out.endswith("0 webhooks added\n")  # a second run creates none
    assert {c["user"] for c in state.calls if c["path"].startswith("/api/v4/")} <= {
        "maintainer"
    }  # never the bot


async def test_webhooks_sync_needs_the_gitlab_url_and_the_secret(api: Api) -> None:
    code, _, err = await admin(api, "webhooks", "sync")
    assert code == 2 and "GITLAB_URL is not set" in err and "GITLAB_WEBHOOK_SECRET is not set" in err


async def test_enabled_by_default_comes_from_the_services_configuration(api: Api) -> None:
    _projects(api)
    state = api.world.emu.state
    plain = next(p for p in state.projects.values() if p.path == "grp/enabled-a")
    git_commits.commit(plain.repo, "main", {"ai-review-rules.yaml": None})  # no project file
    _, out, _ = await admin(api, "webhooks", "sync", "--group", "grp", "--dry-run",
                            GITLAB_URL=BASE, GITLAB_WEBHOOK_SECRET=HOOK)  # fmt: skip
    assert "grp/enabled-a: skipped (not enabled)" in out  # the built-in projects.enabled_by_default is false
    _ = ConfigStatus


@pytest.mark.parametrize("scope", [("--group", "grp"), ()], ids=["group", "all-maintained"])
async def test_webhooks_sync_leaves_out_projects_scheduled_for_deletion(
    api: Api, scope: tuple[str, ...]
) -> None:
    """Seen on GitLab 19.6: projects of a group scheduled for deletion are still listed with archived=false,
    and every webhook for them was refused with a bare 403. They are about to disappear: not ours to hook."""
    _projects(api)
    doomed = next(p for p in api.world.emu.state.projects.values() if p.path == "grp/enabled-b")
    doomed.pending_delete = True
    code, out, _ = await admin(api, "webhooks", "sync", *scope, GITLAB_URL=BASE, GITLAB_WEBHOOK_SECRET=HOOK)
    assert code == 0 and "grp/enabled-a: webhook added" in out
    assert "grp/enabled-b" not in out and "403" not in out
    assert out.endswith("2 webhooks added\n")  # enabled-a and the world's grp/sample-monorepo
    assert doomed.hooks == []


async def test_a_refused_webhook_says_what_gitlab_answered(api: Api) -> None:
    """A bare status code leaves the operator guessing; GitLab's message says why."""
    import re

    from tests.emulators.gitlab_emu.state import Fault

    _projects(api)
    api.world.emu.state.faults.append(
        Fault(method="POST", path=re.compile(r"/hooks$"), status=403, remaining=1)
    )
    _, out, _ = await admin(
        api, "webhooks", "sync", "--group", "grp", GITLAB_URL=BASE, GITLAB_WEBHOOK_SECRET=HOOK
    )
    assert ": the webhook could not be added (403: 403 emulated fault)\n" in out  # the first project to hook


@pytest.mark.parametrize(
    ("body", "said"),
    [
        ({"message": "403 Forbidden"}, "403 Forbidden"),
        ({"message": {"url": ["is blocked: Requests to the local network are not allowed"]}},
         "url is blocked: Requests to the local network are not allowed"),
        ({"error": "insufficient_scope", "error_description": "The request requires higher privileges"},
         "The request requires higher privileges"),
        ([], ""),
    ],
)  # fmt: skip
def test_gitlab_messages_in_their_shapes(body: Any, said: str) -> None:
    from ai_review.admin_client import _gitlab_message

    assert _gitlab_message(httpx.Response(403, json=body)) == said
    assert _gitlab_message(httpx.Response(502, text="<html>Bad Gateway</html>")) == ""


# ── report (plan step 17; design §5.3) ───────────────────────────────────────


async def test_report_prints_the_services_report_as_json(api: Api, tmp_path: Path) -> None:
    from tests.support.report_data import EXPECTED_4211, PROJECT
    from tests.unit.http.test_report_api import prepared

    prepared(api, tmp_path)
    code, out, _ = await admin(
        api, "report", "--from", "2026-10-01", "--to", "2026-10-31", "--project", "4211"
    )
    assert code == 0 and json.loads(out) == EXPECTED_4211 and PROJECT == 4211


async def test_report_refused_by_the_service_exits_1(api: Api) -> None:
    code, _, err = await admin(api, "report", "--from", "2026-10-31", "--to", "2026-10-01")
    assert code == 1 and "400" in err and "/to: `to` is before `from`" in err


async def test_report_needs_two_days(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        _parse(("report", "--from", "yesterday", "--to", "2026-10-31"))
    assert exited.value.code == 2 and "'yesterday' is not a day (YYYY-MM-DD)" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        _parse(("report", "--from", "2026-10-01"))


async def test_report_by_a_non_administrator(api: Api) -> None:
    code, _, err = await admin(
        api, "report", "--from", "2026-10-01", "--to", "2026-10-31", GITLAB_TOKEN=TOKENS["dev"]
    )
    assert code == 2 and "403" in err
