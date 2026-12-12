"""Admin CLI for the service, Tier 2 (design §5.4, §8.4; plan step 16 part A).

Runs on an operator's machine with the operator's own GitLab token (``GITLAB_TOKEN``), never the bot's:

- ``ai-review admin configuration get [--output FILE]`` — the active ``defaults.yaml``. Its first line names
  the revision it came from (``# ai-review configuration revision: 7``), so ``set`` can send it as
  ``If-Match`` and a change made meanwhile by someone else is not overwritten.
- ``ai-review admin configuration set FILE [--wait]`` — replace it; with ``--wait`` until the service has
  restarted with it (``active``, exit 0) or refused it at start (``rejected``, exit 1, with the error).
- ``ai-review admin configuration revisions`` / ``revision N`` — the history.
- ``ai-review admin webhooks sync [--group G] [--dry-run]`` — the comment webhook in every enabled project
  (GitLab Free has no group webhooks for comments): enabled means the project file says ``enabled: true``, or
  it says nothing and ``projects.enabled_by_default`` of the service's configuration is true; a project
  with ``external_processing: forbidden`` never gets one. Existing webhooks with the URL are left alone.

- ``ai-review admin report --from DAY --to DAY [--project ID]`` — the success metrics of a period as JSON
  (design §5.3), both days included.

Exit codes: 0 done, 1 refused (an invalid file, a rejected revision), 2 a usage, environment or network
problem.
"""

import argparse
import asyncio
import json
import re
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote

import httpx
import yaml

EXIT_OK, EXIT_REFUSED, EXIT_ERROR = 0, 1, 2
REVISION_LINE = re.compile(r"^# ai-review configuration revision: (\d+)\n", re.MULTILINE)
WAIT_S = 60  # one long-poll; repeated until the revision is decided
MAX_WAIT_S = 600


def add_parser(commands: Any) -> None:
    admin = commands.add_parser(
        "admin",
        help="Administer the AI review service (Tier 2).",
        description="Operator commands, with your own GitLab token (GITLAB_TOKEN) and AI_REVIEW_SERVICE_URL.",
        epilog="Exit codes: 0 done, 1 refused (an invalid file, a rejected revision), 2 a usage, environment "
        "or network problem.",
    )
    groups = admin.add_subparsers(dest="admin_command", required=True, metavar="AREA")
    configuration = groups.add_parser(
        "configuration",
        help="Read or replace the service's defaults.yaml.",
        description="The service's defaults.yaml, kept as numbered revisions; a change restarts the service "
        "with it, or is refused and the previous revision stays.",
    )
    actions = configuration.add_subparsers(dest="configuration_command", required=True, metavar="ACTION")
    get = actions.add_parser(
        "get", help="Print the active defaults.yaml.", description="Its first line names its revision."
    )
    get.add_argument("--output", help="Write it to this file instead of standard output.")
    put = actions.add_parser(
        "set", help="Replace defaults.yaml.", description="Checked, then applied by a restart."
    )
    put.add_argument("file", help="The new defaults.yaml (as `get` wrote it).")
    put.add_argument(
        "--wait", action="store_true", help="Wait until the service runs with it, or refused it."
    )
    put.add_argument("--if-match", help="The revision it is based on; default: the file's first line.")
    actions.add_parser(
        "revisions",
        help="List the revisions, newest first.",
        description="Each revision's number, status, author and time.",
    )
    one = actions.add_parser(
        "revision", help="Show one revision.", description="One revision's status and, if refused, why."
    )
    one.add_argument("number", type=int, help="The revision number.")
    webhooks = groups.add_parser(
        "webhooks",
        help="Comment webhooks of the projects.",
        description="GitLab sends /ai-review comments to the service through one webhook per project.",
    )
    hook_actions = webhooks.add_subparsers(dest="webhooks_command", required=True, metavar="ACTION")
    sync = hook_actions.add_parser(
        "sync",
        help="Create the missing comment webhooks of the enabled projects.",
        description="Needs GITLAB_URL and GITLAB_WEBHOOK_SECRET too; your token needs api and Maintainer.",
    )
    sync.add_argument("--group", help="Only projects in this group (and its subgroups).")
    sync.add_argument("--dry-run", action="store_true", help="Only list what would be done.")
    report = groups.add_parser(
        "report",
        help="The success metrics of a period, as JSON.",
        description="Reviews, gate checks, findings and tokens; both days included (UTC).",
    )
    report.add_argument("--from", dest="first", required=True, type=_day, help="First day, YYYY-MM-DD.")
    report.add_argument("--to", dest="last", required=True, type=_day, help="Last day, YYYY-MM-DD.")
    report.add_argument("--project", type=int, help="Only this project (its numeric id).")


def _day(text: str) -> str:
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a day (YYYY-MM-DD)") from None


class AdminError(Exception):
    """A problem to print and exit with ``code``."""

    def __init__(self, message: str, code: int = EXIT_ERROR) -> None:
        super().__init__(message)
        self.code = code


def _problem(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    lines = [f"{response.status_code} {body.get('detail', body.get('title', ''))}"]
    lines += [f"  {e.get('pointer') or '/'}: {e.get('detail')}" for e in body.get("errors") or []]
    return "\n".join(lines)


def _gitlab_message(response: httpx.Response) -> str:
    """GitLab's reason for a refusal: ``message`` (a text, or a field → problems mapping for an invalid
    request) or ``error_description``/``error`` for a token problem; empty when it gave none."""
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    message = body.get("message") or body.get("error_description") or body.get("error") or ""
    if isinstance(message, dict):
        return "; ".join(
            f"{field} {' '.join(map(str, problems)) if isinstance(problems, list) else problems}"
            for field, problems in message.items()
        )
    return str(message)


class Admin:
    def __init__(self, http: httpx.AsyncClient, service: str, token: str, out: TextIO) -> None:
        self.http = http
        self.service = service.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}
        self.out = out

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return await self.http.request(
                method, self.service + path, headers={**self.headers, **kwargs.pop("headers", {})}, **kwargs
            )
        except httpx.HTTPError as error:
            raise AdminError(
                f"the service at {self.service} is unreachable ({type(error).__name__})"
            ) from None

    async def configuration(self) -> tuple[int, bytes]:
        response = await self._send("GET", "/v1/configuration")
        if response.status_code != 200:
            raise AdminError(_problem(response))
        found = re.fullmatch(r'"rev-(\d+)"', response.headers.get("etag", ""))
        if found is None:
            raise AdminError("the service answered without an ETag")
        return int(found.group(1)), response.content

    async def get(self, output: str | None) -> int:
        revision, content = await self.configuration()
        text = REVISION_LINE.sub("", content.decode("utf-8"))
        text = f"# ai-review configuration revision: {revision}\n{text}"
        if output:
            await asyncio.to_thread(Path(output).write_bytes, text.encode())
            print(f"revision {revision} written to {output}", file=self.out)
        else:
            self.out.write(text)
        return EXIT_OK

    async def set(self, path: str, *, wait: bool, if_match: str | None) -> int:
        try:
            content = await asyncio.to_thread(Path(path).read_bytes)
        except OSError:
            raise AdminError(f"{path} cannot be read") from None
        if if_match is None:
            found = REVISION_LINE.search(content.decode("utf-8", "replace"))
            if found is None:
                raise AdminError(
                    f"{path} does not say which revision it is based on: run `configuration get` first, "
                    "or give --if-match"
                )
            if_match = found.group(1)
        number = if_match.strip('"').removeprefix("rev-")
        response = await self._send(
            "PUT",
            "/v1/configuration",
            content=content,
            headers={"Content-Type": "application/yaml", "If-Match": f'"rev-{number}"'},
        )
        if response.status_code == 422:
            raise AdminError(_problem(response), EXIT_REFUSED)
        if response.status_code != 202:
            raise AdminError(_problem(response))
        revision = response.json()
        print(f"revision {revision['revision']} {revision['status']}: {revision['summary']}", file=self.out)
        if not wait:
            return EXIT_OK
        return await self._wait(int(revision["revision"]))

    async def _wait(self, number: int) -> int:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + MAX_WAIT_S
        while loop.time() < deadline:
            try:
                response = await self.http.get(
                    f"{self.service}/v1/configuration/revisions/{number}?wait={WAIT_S}",
                    headers=self.headers,
                    timeout=WAIT_S + 30,
                )
            except httpx.HTTPError:  # the service is restarting: ask again
                await asyncio.sleep(1)
                continue
            if response.status_code >= 500:  # restarting: not ready yet
                await asyncio.sleep(1)
                continue
            if response.status_code != 200:
                raise AdminError(_problem(response))
            revision = response.json()
            if revision["status"] == "active":
                print(f"revision {number} active since {revision['applied_at']}", file=self.out)
                return EXIT_OK
            if revision["status"] in ("rejected", "superseded"):
                detail = (revision.get("error") or {}).get("detail", "")
                raise AdminError(f"revision {number} {revision['status']}: {detail}", EXIT_REFUSED)
        raise AdminError(f"revision {number} is still pending after {MAX_WAIT_S} s")

    async def report(self, first: str, last: str, project: int | None) -> int:
        params: dict[str, Any] = {"from": first, "to": last}
        if project is not None:
            params["project_id"] = project
        response = await self._send("GET", "/v1/report", params=params)
        if response.status_code != 200:
            raise AdminError(_problem(response), EXIT_REFUSED if response.status_code == 400 else EXIT_ERROR)
        self.out.write(json.dumps(response.json(), indent=2) + "\n")
        return EXIT_OK

    async def revisions(self) -> int:
        response = await self._send("GET", "/v1/configuration/revisions")
        if response.status_code != 200:
            raise AdminError(_problem(response))
        for r in response.json()["items"]:
            print(f"{r['revision']:>5}  {r['status']:<10}  {r['submitted_at']}  {r['submitted_by']:<16}  "
                  f"{r['summary']}", file=self.out)  # fmt: skip
        return EXIT_OK

    async def revision(self, number: int) -> int:
        response = await self._send("GET", f"/v1/configuration/revisions/{number}")
        if response.status_code != 200:
            raise AdminError(_problem(response))
        self.out.write(yaml.safe_dump(response.json(), sort_keys=False, allow_unicode=True))
        return EXIT_OK


# ── webhooks sync (design §8.4) ──────────────────────────────────────────────


class WebhookSync:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        gitlab: str,
        token: str,
        hook_url: str,
        hook_secret: str,
        enabled_by_default: bool,
        project_file: str,
        out: TextIO,
    ) -> None:
        self.http = http
        self.api = gitlab.rstrip("/") + "/api/v4"
        self.headers = {"PRIVATE-TOKEN": token}
        self.hook_url = hook_url
        self.hook_secret = hook_secret
        self.enabled_by_default = enabled_by_default
        self.project_file = project_file
        self.out = out

    async def _get(self, path: str, **params: Any) -> httpx.Response:
        try:
            return await self.http.get(self.api + path, headers=self.headers, params=params)
        except httpx.HTTPError as error:
            raise AdminError(f"GitLab at {self.api} is unreachable ({type(error).__name__})") from None

    async def _pages(self, path: str, **params: Any) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = "1"
        while page:
            response = await self._get(path, per_page=100, page=page, **params)
            if response.status_code != 200:
                raise AdminError(f"GitLab refused {path}: {response.status_code}")
            items += response.json()
            page = response.headers.get("x-next-page", "")
        return items

    async def projects(self, group: str | None) -> list[dict[str, Any]]:
        # active: neither archived nor scheduled for deletion (a project waiting for deletion refuses a
        # webhook)
        if group:
            return await self._pages(
                f"/groups/{quote(group, safe='')}/projects", include_subgroups="true", active="true"
            )
        return await self._pages("/projects", min_access_level=40, active="true")

    async def enabled(self, project: dict[str, Any]) -> str | None:
        """None when the project should have the webhook; otherwise why not."""
        path = quote(self.project_file, safe="")
        response = await self._get(
            f"/projects/{project['id']}/repository/files/{path}/raw",
            ref=project.get("default_branch") or "main",
        )
        settings: Any = {}
        if response.status_code == 200:
            try:
                settings = yaml.safe_load(response.content) or {}
            except yaml.YAMLError:
                return f"{self.project_file} is not valid YAML"
        elif response.status_code != 404:
            return f"{self.project_file} cannot be read ({response.status_code})"
        if not isinstance(settings, dict):
            return f"{self.project_file} is not a mapping"
        if settings.get("external_processing") == "forbidden":
            return "external_processing: forbidden"
        if not settings.get("enabled", self.enabled_by_default):
            return "not enabled"
        return None

    async def run(self, group: str | None, dry_run: bool) -> int:
        added = 0
        for project in await self.projects(group):
            name = project["path_with_namespace"]
            reason = await self.enabled(project)
            if reason is not None:
                print(f"{name}: skipped ({reason})", file=self.out)
                continue
            hooks = await self._pages(f"/projects/{project['id']}/hooks")
            if any(h.get("url") == self.hook_url for h in hooks):
                print(f"{name}: has the webhook", file=self.out)
                continue
            if dry_run:
                print(f"{name}: would add the webhook", file=self.out)
                continue
            body = {
                "url": self.hook_url,
                "token": self.hook_secret,
                "note_events": True,
                "push_events": False,
                "enable_ssl_verification": self.hook_url.startswith("https://"),
            }
            try:
                response = await self.http.post(
                    f"{self.api}/projects/{project['id']}/hooks", headers=self.headers, json=body
                )
            except httpx.HTTPError as error:
                raise AdminError(f"GitLab at {self.api} is unreachable ({type(error).__name__})") from None
            if response.status_code != 201:
                why = _gitlab_message(response)
                status = f"{response.status_code}: {why}" if why else str(response.status_code)
                print(f"{name}: the webhook could not be added ({status})", file=self.out)
                continue
            added += 1
            print(f"{name}: webhook added", file=self.out)
        print(f"{added} webhook{'s' * (added != 1)} added{' (dry run)' if dry_run else ''}", file=self.out)
        return EXIT_OK


async def run_admin(
    args: argparse.Namespace, environ: Mapping[str, str], out: TextIO, http: httpx.AsyncClient
) -> int:
    service, token = environ.get("AI_REVIEW_SERVICE_URL", ""), environ.get("GITLAB_TOKEN", "")
    admin = Admin(http, service, token, out)
    if args.admin_command == "report":
        return await admin.report(args.first, args.last, args.project)
    if args.admin_command == "configuration":
        match args.configuration_command:
            case "get":
                return await admin.get(args.output)
            case "set":
                return await admin.set(args.file, wait=args.wait, if_match=args.if_match)
            case "revisions":
                return await admin.revisions()
            case _:
                return await admin.revision(args.number)
    gitlab, secret = environ.get("GITLAB_URL", ""), environ.get("GITLAB_WEBHOOK_SECRET", "")
    missing = [n for n, v in (("GITLAB_URL", gitlab), ("GITLAB_WEBHOOK_SECRET", secret)) if not v]
    if missing:
        raise AdminError(", ".join(f"{name} is not set" for name in missing))
    _, content = await admin.configuration()
    settings = yaml.safe_load(content) or {}
    sync = WebhookSync(
        http,
        gitlab=gitlab,
        token=token,
        hook_url=service.rstrip("/") + "/v1/gitlab-events",
        hook_secret=secret,
        enabled_by_default=bool((settings.get("projects") or {}).get("enabled_by_default", False)),
        project_file=environ.get("AI_REVIEW_PROJECT_FILE") or "ai-review-rules.yaml",
        out=out,
    )
    return await sync.run(args.group, args.dry_run)
