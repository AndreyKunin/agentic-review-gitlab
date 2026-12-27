"""Record real GitLab API exchanges as test fixtures (plan step 5; decision Q36). Run by hand, never by tests.

    uv run --locked python -m tests.recording.record_gitlab \
        [--url http://localhost] [--project ai-review-recordings]

Everything happens inside ONE scratch project in the token owner's namespace (created if missing). The script
commits two files on a branch, opens a merge request, and exercises exactly the calls the reviewer's GitLab
client makes: read the MR and its versions, files, tree, membership, the current user; draft notes (new thread
on a line, general note, reply + resolve in one draft), bulk publish, list/delete drafts, discussions, resolve
and reopen, notes (create, update, list), a reply in a thread, a project webhook and its event log — plus
deliberate errors (missing MR, missing file, bad position, bad token).

Since 2026-11-30 it also reads one note back, runs GitLab's Secret Detection template in a branch pipeline
on a planted (fake) key — the scratch project borrows the runner of ``local/agent-review``, and ``test_dev``
becomes its Developer — then lists the pipeline's jobs and downloads the report by ``file_type`` with that
Developer's token (``%USERPROFILE%/.ai-review/gitlab-test-dev-token``). It waits 5 minutes to see whether
GitLab delivers the failed webhook again (it does not, on 19.6.2).

It also checks that the reviewer's escaping of model text (``safe_text``, design §3.7) stops GitLab quick
actions and mentions while the text still displays as written: each check posts an unescaped control next to
the escaped text. The labels it uses (``ai-review-escape-*``) are created in the scratch project.

The token is read from ``%USERPROFILE%/.ai-review/gitlab-recording-token`` (or $GITLAB_RECORDING_TOKEN)
and never printed. Saved fixtures contain no token, and personal data (names, e-mails, avatars, the real
username) is replaced with fixed placeholders. The scratch project is left in place for re-recording; delete
it by hand.
"""

import argparse
import html
import json
import os
import pathlib
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

OUT = pathlib.Path(__file__).resolve().parents[1] / "unit" / "gitlab" / "recordings"
TOKEN_FILE = pathlib.Path.home() / ".ai-review" / "gitlab-recording-token"
KEPT_HEADERS = {
    "content-type",
    "x-next-page",
    "x-page",
    "x-per-page",
    "x-total",
    "x-total-pages",
    "link",
    "retry-after",
    "x-request-id",
}
BOT = "ai-review-bot"


def _token() -> str:
    token = os.environ.get("GITLAB_RECORDING_TOKEN") or (
        TOKEN_FILE.read_text(encoding="utf-8").strip() if TOKEN_FILE.exists() else ""
    )
    if not token:
        sys.exit(f"No token: put a personal access token (scope api) into {TOKEN_FILE}")
    return token


@dataclass
class Recorder:
    client: httpx.Client
    username: str = ""
    exchanges: dict[str, dict[str, Any]] = field(default_factory=dict)
    findings: dict[str, Any] = field(default_factory=dict)

    def call(
        self,
        name: str,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        client: httpx.Client | None = None,
    ) -> httpx.Response:
        response = (client or self.client).request(method, "/api/v4" + path, params=params, json=body)
        self.exchanges[name] = {
            "request": {"method": method, "path": "/api/v4" + path, "query": params or {}, "json": body},
            "response": {
                "status": response.status_code,
                "headers": {k: v for k, v in response.headers.items() if k.lower() in KEPT_HEADERS},
                "body": _parse(response),
            },
        }
        print(f"  {response.status_code}  {method:6} {path}  [{name}]")
        return response

    def save(self) -> None:
        OUT.mkdir(parents=True, exist_ok=True)
        text = json.dumps(
            {
                "gitlab_version": self.findings.get("version"),
                "exchanges": self.exchanges,
                "findings": self.findings,
            },
            indent=2,
            sort_keys=True,
        )
        text = _scrub(text, self.username)
        (OUT / "gitlab-19.json").write_bytes(text.encode("utf-8") + b"\n")
        print(f"\nsaved {len(self.exchanges)} exchanges to {OUT / 'gitlab-19.json'}")


def _parse(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return response.text


_PERSONAL_KEYS = re.compile(
    r'"(email|public_email|commit_email|avatar_url|name|bio|location|website_url|linkedin|twitter'
    r"|discord|skype|github|organization|job_title|author_name|author_email|committer_name|committer_email)"
    r'": "[^"]*"'
)


# credentials GitLab puts into answers: a project's runner registration token, OAuth tokens (test plan §7)
_CREDENTIAL_KEYS = re.compile(r'"(runners_token|access_token|refresh_token|id_token|secret)": "[^"]*"')
_RUNNER_TOKEN = re.compile(r"GR1348941[A-Za-z0-9_-]+")


def _scrub(text: str, username: str, *, personal_keys: bool = True) -> str:
    """Personal data and credentials out of a recording; ``personal_keys=False`` when the caller has already
    scrubbed the personal keys by structure."""
    if personal_keys:
        text = _PERSONAL_KEYS.sub(lambda m: f'"{m.group(1)}": "[scrubbed]"', text)
    text = _CREDENTIAL_KEYS.sub(lambda m: f'"{m.group(1)}": "[scrubbed]"', text)
    text = _RUNNER_TOKEN.sub("[scrubbed]", text)
    if username:
        text = text.replace(username, BOT)
    text = text.replace("test_dev", "developer-user")
    text = text.replace("recording-webhook-secret", "[scrubbed]")
    return text


def _wait_for_diff_refs(rec: Recorder, pid: int, iid: int) -> dict[str, Any]:
    for _ in range(30):
        mr: dict[str, Any] = rec.client.get(f"/api/v4/projects/{pid}/merge_requests/{iid}").json()
        if mr.get("diff_refs") and mr["diff_refs"].get("head_sha"):
            return mr
        time.sleep(1)
    sys.exit("diff_refs never appeared")


def _discussion_with(rec: Recorder, pid: int, iid: int, marker: str) -> dict[str, Any]:
    discussions = rec.client.get(
        f"/api/v4/projects/{pid}/merge_requests/{iid}/discussions", params={"per_page": 100}
    ).json()
    for discussion in discussions:
        if any(marker in note.get("body", "") for note in discussion["notes"]):
            found: dict[str, Any] = discussion
            return found
    sys.exit(f"no discussion carries {marker}")


ESCAPE_LABEL = "ai-review-escape-check"
CONTROL_LABEL = "ai-review-escape-control"
MENTIONED = "test_dev"  # an existing user; the fixture shows "developer-user"


def _labels(rec: Recorder, base: str) -> list[str]:
    labels: list[str] = rec.client.get(f"/api/v4{base}").json().get("labels") or []
    return labels


def _check_escaping(rec: Recorder, pid: int, base: str, project: str) -> None:
    """Does ``safe_text`` (steps/publish.py) stop quick actions and mentions, and still display as written?

    Each check has an unescaped control, so a result is only conclusive when the control shows the effect.
    """
    from ai_review.application.steps.publish import safe_text

    quick = f"/label ~{ESCAPE_LABEL}"
    mention = f"Ping @{MENTIONED} about this."
    escaped_quick, escaped_mention = safe_text(quick), safe_text(mention)
    rec.findings["escape_inputs"] = {quick: escaped_quick, mention: escaped_mention}

    # 1. rendering: a mention becomes a user link; the escaped text shows "/" and "@" but links nobody
    def render(name: str, text: str) -> str:
        response = rec.call(name, "POST", "/markdown", body={"text": text, "gfm": True, "project": project})
        rendered: str = response.json().get("html", "")
        return rendered

    control_html = render("escape_markdown_control", mention)
    escaped_html = render("escape_markdown_escaped", f"{escaped_mention}\n\n{escaped_quick}")
    rec.findings["escape_control_mention_linked"] = 'data-reference-type="user"' in control_html
    rec.findings["escape_escaped_mention_linked"] = 'data-reference-type="user"' in escaped_html
    # what a reader sees: tags dropped, entities decoded, zero-width spaces invisible
    shown = html.unescape(re.sub(r"<[^>]+>", "", escaped_html)).replace("​", "")
    # "/label" must show at a line start; GitLab may draw "~label" as a label badge, without the "~"
    rec.findings["escape_escaped_text_shows"] = mention in shown and "\n/label " in "\n" + shown

    # 2. quick actions: the control note adds its label; the escaped note must not add its own
    for label in (ESCAPE_LABEL, CONTROL_LABEL):
        rec.client.post(f"/api/v4/projects/{pid}/labels", json={"name": label, "color": "#808080"})
    rec.client.put(f"/api/v4{base}", json={"remove_labels": f"{ESCAPE_LABEL},{CONTROL_LABEL}"})
    control = {"body": f"/label ~{CONTROL_LABEL}"}
    rec.call("escape_note_quick_action_control", "POST", base + "/notes", body=control)
    rec.call("escape_note_quick_action_escaped", "POST", base + "/notes", body={"body": escaped_quick})
    time.sleep(2)
    labels = _labels(rec, base)
    rec.findings["escape_control_quick_action_ran"] = CONTROL_LABEL in labels
    rec.findings["escape_escaped_quick_action_ran"] = ESCAPE_LABEL in labels
    rec.client.put(f"/api/v4{base}", json={"remove_labels": f"{ESCAPE_LABEL},{CONTROL_LABEL}"})


RUNNER_PROJECT = "local/agent-review"  # the local runner is registered there; the scratch project borrows it
PLANTED_KEY = "AKIAQX4RZ7TW2YB3NM5K"  # AWS-shaped, not a real key
CI_FILE = "include:\n  - template: Jobs/Secret-Detection.gitlab-ci.yml\n"
HOOK_WAIT_S = 300  # GitLab's automatic retries, if any, would show within minutes
DEV_TOKEN_FILE = pathlib.Path.home() / ".ai-review" / "gitlab-test-dev-token"


def _record_pipeline(rec: Recorder, pid: int, default: str) -> None:
    """A branch pipeline runs the Secret Detection template on a planted key; then an MR is opened on it.

    The report is downloaded with the Developer user's token, as the bot (a Developer) does: the template sets
    ``artifacts:access: developer``."""
    client = rec.client
    shared = quote(RUNNER_PROJECT, safe="")
    for runner in client.get(f"/api/v4/projects/{shared}/runners").json():
        client.post(f"/api/v4/projects/{pid}/runners", json={"runner_id": runner["id"]})  # 400 when already
    developer = client.get("/api/v4/users", params={"username": "test_dev"}).json()
    client.post(f"/api/v4/projects/{pid}/members", json={"user_id": developer[0]["id"], "access_level": 30})
    branch = f"pipeline-{int(time.time())}"
    client.post(
        f"/api/v4/projects/{pid}/repository/commits",
        json={
            "branch": branch,
            "start_branch": default,
            "commit_message": "settings with a key",
            "actions": [
                {"action": "create", "file_path": ".gitlab-ci.yml", "content": CI_FILE},
                {"action": "create", "file_path": "settings.py", "content": f'AWS_KEY = "{PLANTED_KEY}"\n'},
            ],
        },
    )
    pipeline: dict[str, Any] = {}
    for _ in range(120):  # the analyser image may have to be pulled first
        found = client.get(f"/api/v4/projects/{pid}/pipelines", params={"ref": branch}).json()
        pipeline = found[0] if found else {}
        if pipeline.get("status") in {"success", "failed", "canceled", "skipped"}:
            break
        time.sleep(5)
    rec.findings["pipeline_status"] = pipeline.get("status")
    if not pipeline:
        sys.exit("no pipeline was created: is the runner online?")
    mr = client.post(
        f"/api/v4/projects/{pid}/merge_requests",
        json={"source_branch": branch, "target_branch": default, "title": "Settings with a key"},
    ).json()
    _wait_for_diff_refs(rec, pid, mr["iid"])
    for _ in range(10):  # head_pipeline is linked after the MR is created
        if client.get(f"/api/v4/projects/{pid}/merge_requests/{mr['iid']}").json().get("head_pipeline"):
            break
        time.sleep(2)
    rec.findings["pipeline_mr_iid"], rec.findings["pipeline_id"] = mr["iid"], pipeline["id"]
    rec.findings["planted_key"] = PLANTED_KEY
    rec.call("pipeline_mr", "GET", f"/projects/{pid}/merge_requests/{mr['iid']}")
    jobs_path = f"/projects/{pid}/pipelines/{pipeline['id']}/jobs"
    paged = {"include_retried": "true", "per_page": 100}
    jobs = rec.call("pipeline_jobs", "GET", jobs_path, params=paged).json()
    rec.call("pipeline_jobs_missing", "GET", f"/projects/{pid}/pipelines/999999999/jobs")
    job = next((j for j in jobs if j["name"] == "secret_detection"), None)
    if job is None:
        rec.findings["secret_detection_job"] = None
        return
    dev_token = DEV_TOKEN_FILE.read_text(encoding="utf-8").strip() if DEV_TOKEN_FILE.exists() else ""
    with httpx.Client(base_url=str(client.base_url), headers={"PRIVATE-TOKEN": dev_token}, timeout=30) as dev:
        artifacts = f"/projects/{pid}/jobs/{job['id']}/artifacts"
        secret = {"file_type": "secret_detection"}
        report = rec.call("job_report_secret_detection", "GET", artifacts, params=secret, client=dev)
        rec.call("job_report_sast_missing", "GET", artifacts, params={"file_type": "sast"}, client=dev)
        rec.call("job_report_missing_job", "GET", f"/projects/{pid}/jobs/999999999/artifacts",
                 params={"file_type": "secret_detection"}, client=dev)  # fmt: skip
    body = _parse(report)
    rec.findings["secret_detection_report_found_key"] = PLANTED_KEY in json.dumps(body)
    rec.findings["secret_detection_report_redirected"] = bool(report.history)


def run(url: str, project_path: str) -> None:
    token = _token()
    headers = {"PRIVATE-TOKEN": token}
    with httpx.Client(base_url=url, headers=headers, timeout=30) as client:
        rec = Recorder(client)
        print("identity and version")
        me = rec.call("current_user", "GET", "/user").json()
        rec.username = me["username"]
        rec.findings["version"] = client.get("/api/v4/version").json().get("version")

        print("scratch project")
        found = client.get(f"/api/v4/projects/{quote(me['username'] + '/' + project_path, safe='')}")
        if found.status_code == 404:
            project = client.post(
                "/api/v4/projects",
                json={
                    "name": project_path,
                    "path": project_path,
                    "initialize_with_readme": True,
                    "visibility": "private",
                },
            ).json()
        else:
            project = found.json()
        pid = project["id"]
        branch = f"review-{int(time.time())}"
        default = project.get("default_branch") or "main"
        client.post(
            f"/api/v4/projects/{pid}/repository/commits",
            json={
                "branch": default,
                "commit_message": "base",
                "actions": [
                    {
                        "action": "create"
                        if client.get(
                            f"/api/v4/projects/{pid}/repository/files/app.py", params={"ref": default}
                        ).status_code
                        == 404
                        else "update",
                        "file_path": "app.py",
                        "content": "def export(request):\n    return []\n",
                    }
                ],
            },
        )
        client.post(
            f"/api/v4/projects/{pid}/repository/commits",
            json={
                "branch": branch,
                "start_branch": default,
                "commit_message": "export by user id",
                "actions": [
                    {
                        "action": "update",
                        "file_path": "app.py",
                        "content": (
                            "def export(request):\n"
                            "    user_id = request.query_params['user_id']\n    return load(user_id)\n"
                        ),
                    },
                    {
                        "action": "create",
                        "file_path": "services/pipeline/routes/exports.py",
                        "content": "# exports\nVALUE = 1\n",
                    },
                ],
            },
        )
        mr = client.post(
            f"/api/v4/projects/{pid}/merge_requests",
            json={
                "source_branch": branch,
                "target_branch": default,
                "title": "Export by user id",
                "labels": "backend,ai-review::skip",
            },
        ).json()
        iid = mr["iid"]
        mr = _wait_for_diff_refs(rec, pid, iid)
        refs = mr["diff_refs"]
        base = f"/projects/{pid}/merge_requests/{iid}"

        print("reading")
        rec.call("get_merge_request", "GET", base)
        rec.call("mr_versions", "GET", base + "/versions")
        rec.call(
            "file_raw_on_source",
            "GET",
            f"/projects/{pid}/repository/files/{quote('services/pipeline/routes/exports.py', safe='')}/raw",
            params={"ref": branch},
        )
        rec.call(
            "file_raw_missing",
            "GET",
            f"/projects/{pid}/repository/files/{quote('ai-review-rules.yaml', safe='')}/raw",
            params={"ref": default},
        )
        rec.call(
            "tree_recursive",
            "GET",
            f"/projects/{pid}/repository/tree",
            params={"ref": branch, "recursive": "true", "per_page": 100},
        )
        rec.call("member_access_self", "GET", f"/projects/{pid}/members/all/{me['id']}")
        rec.call("member_access_unknown", "GET", f"/projects/{pid}/members/all/999999999")
        rec.call("mr_missing", "GET", f"/projects/{pid}/merge_requests/999999")
        developer = client.get("/api/v4/users", params={"username": "test_dev"}).json()
        if developer:  # read-only: the access level GitLab reports for a Developer (docs page was 404)
            shared = quote("local/agent-review", safe="")
            rec.call("member_access_developer", "GET", f"/projects/{shared}/members/all/{developer[0]['id']}")

        print("drafts: new thread on a line, general note")
        position = {
            "position_type": "text",
            "base_sha": refs["base_sha"],
            "start_sha": refs["start_sha"],
            "head_sha": refs["head_sha"],
            "old_path": "app.py",
            "new_path": "app.py",
            "new_line": 2,
        }
        rec.call(
            "draft_create_line_thread",
            "POST",
            base + "/draft_notes",
            body={"note": "Finding A\n\n<!-- ai-review:finding F-aaaaaaaa -->", "position": position},
        )
        rec.call(
            "draft_create_general",
            "POST",
            base + "/draft_notes",
            body={"note": "Finding B (no line)\n\n<!-- ai-review:finding F-bbbbbbbb -->"},
        )
        rec.call(
            "draft_create_bad_position",
            "POST",
            base + "/draft_notes",
            body={"note": "bad", "position": {**position, "new_line": 9999}},
        )
        rec.call("draft_list", "GET", base + "/draft_notes")
        rec.call("draft_bulk_publish", "POST", base + "/draft_notes/bulk_publish")
        rec.call("discussions_after_first_publish", "GET", base + "/discussions", params={"per_page": 100})
        rec.findings["bad_position_draft_left_behind"] = [
            d["note"] for d in client.get(f"/api/v4{base}/draft_notes").json()
        ]

        print("draft: reply + resolve in ONE draft")
        thread_a = _discussion_with(rec, pid, iid, "F-aaaaaaaa")
        rec.call(
            "draft_reply_and_resolve",
            "POST",
            base + "/draft_notes",
            body={
                "note": "✅ Fixed in abc1234",
                "in_reply_to_discussion_id": thread_a["id"],
                "resolve_discussion": True,
            },
        )
        rec.call("draft_bulk_publish_reply", "POST", base + "/draft_notes/bulk_publish")
        after = rec.call(
            "discussion_after_reply_and_resolve", "GET", base + f"/discussions/{thread_a['id']}"
        ).json()
        rec.findings["reply_and_resolve_in_one_draft_resolves"] = all(
            n.get("resolved") for n in after["notes"] if n.get("resolvable")
        )
        rec.findings["reply_and_resolve_note_count"] = len(after["notes"])

        print("reopen, then resolve again directly")
        reopened = rec.call(
            "discussion_reopen", "PUT", base + f"/discussions/{thread_a['id']}", params={"resolved": "false"}
        ).json()
        rec.findings["reopen_works"] = not any(
            n.get("resolved") for n in reopened["notes"] if n.get("resolvable")
        )
        rec.call(
            "discussion_resolve", "PUT", base + f"/discussions/{thread_a['id']}", params={"resolved": "true"}
        )

        print("leftover drafts are deleted")
        leftover = rec.call(
            "draft_create_leftover", "POST", base + "/draft_notes", body={"note": "leftover"}
        ).json()
        rec.call("draft_delete", "DELETE", base + f"/draft_notes/{leftover['id']}")

        print("summary note and a reply in a thread")
        summary = rec.call(
            "note_create_summary",
            "POST",
            base + "/notes",
            body={"body": "<!-- ai-review:summary -->\n### 🤖 AI review"},
        ).json()
        rec.call(
            "note_update_summary",
            "PUT",
            base + f"/notes/{summary['id']}",
            body={"body": "<!-- ai-review:summary -->\n### 🤖 AI review (updated)"},
        )
        rec.call("notes_list", "GET", base + "/notes", params={"per_page": 100, "sort": "asc"})
        rec.call(
            "discussion_reply",
            "POST",
            base + f"/discussions/{thread_a['id']}/notes",
            body={"body": "Answer to a question"},
        )
        rec.call("discussions_page_size_1", "GET", base + "/discussions", params={"per_page": 1})

        print("webhook and its event log (for the Note Hook payload)")
        hook = rec.call(
            "hook_create",
            "POST",
            f"/projects/{pid}/hooks",
            body={
                "url": "https://ai-review.invalid/v1/gitlab-events",
                "token": "recording-webhook-secret",
                "note_events": True,
                "push_events": False,
                "enable_ssl_verification": True,
            },
        )
        rec.call("hooks_list", "GET", f"/projects/{pid}/hooks")
        hook_id = hook.json()["id"] if hook.status_code == 201 else None
        hook_posted = time.monotonic()
        if hook_id:
            client.post(f"/api/v4{base}/notes", json={"body": "/ai-review ask is the migration reversible?"})
            time.sleep(5)
            rec.call("hook_events", "GET", f"/projects/{pid}/hooks/{hook_id}/events", params={"per_page": 5})

        print("projects an operator maintains, and a group's projects (ai-review admin webhooks sync)")
        rec.call(
            "projects_maintained",
            "GET",
            "/projects",
            params={"min_access_level": 40, "archived": "false", "per_page": 5},
        )
        rec.call(
            "group_projects",
            "GET",
            "/groups/local/projects",
            params={"include_subgroups": "true", "archived": "false", "per_page": 5},
        )

        print("one comment read back (a pending /ai-review comment is re-read from GitLab)")
        rec.call("note_get", "GET", base + f"/notes/{summary['id']}")
        rec.call("note_get_missing", "GET", base + "/notes/999999999")

        print("a reply to a plain comment (the bot's reply to /ai-review), then resolving the thread it made")
        plain = client.post(f"/api/v4{base}/notes", json={"body": "/ai-review ask is it reversible?"}).json()
        listed = client.get(f"/api/v4{base}/discussions", params={"per_page": 100}).json()
        plain_discussion = next(d["id"] for d in listed if d["notes"][0]["id"] == plain["id"])
        rec.call("plain_comment_discussion", "GET", base + f"/discussions/{plain_discussion}")
        rec.call(
            "reply_to_plain_comment",
            "POST",
            base + f"/discussions/{plain_discussion}/notes",
            body={"body": "An answer.\n\n<!-- ai-review:reply 0 -->"},
        )
        rec.call("plain_comment_after_reply", "GET", base + f"/discussions/{plain_discussion}")
        rec.call(
            "resolve_reply_thread",
            "PUT",
            base + f"/discussions/{plain_discussion}",
            params={"resolved": "true"},
        )

        print("pipeline with GitLab's Secret Detection: jobs and the report artifact (design §3.7, I-CMP-12)")
        _record_pipeline(rec, pid, default)

        if hook_id:  # minutes later: did GitLab deliver the failed webhook again by itself? (I-CMP-13)
            time.sleep(max(0.0, HOOK_WAIT_S - (time.monotonic() - hook_posted)))
            rec.findings["hook_checked_after_s"] = round(time.monotonic() - hook_posted)
            events = rec.call(
                "hook_events_later", "GET", f"/projects/{pid}/hooks/{hook_id}/events", params={"per_page": 20}
            ).json()
            attempts = len(events) if isinstance(events, list) else None
            rec.findings["hook_failed_delivery_attempts_later"] = attempts
            if attempts:
                event = f"/projects/{pid}/hooks/{hook_id}/events/{events[0]['id']}"
                resend = rec.call("hook_event_resend", "POST", event + "/resend")
                rec.findings["hook_resend_status"] = resend.status_code
            client.delete(f"/api/v4/projects/{pid}/hooks/{hook_id}")

        print("escaping in notes: quick actions and mentions (design §3.7)")
        _check_escaping(rec, pid, base, project["path_with_namespace"])

        print("errors")
        with httpx.Client(
            base_url=url, headers={"PRIVATE-TOKEN": "glpat-invalid-token-for-recording"}, timeout=30
        ) as bad:
            rec.call("bad_token", "GET", base, client=bad)
        rec.findings["mr_iid"], rec.findings["project_id"] = iid, pid
        rec.save()
        print(
            "\nfindings:",
            json.dumps({k: v for k, v in rec.findings.items() if k not in {"project_id"}}, indent=2),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://localhost", help="GitLab base URL.")
    parser.add_argument(
        "--project", default="ai-review-recordings", help="Scratch project path in your namespace."
    )
    args = parser.parse_args()
    run(args.url, args.project)
