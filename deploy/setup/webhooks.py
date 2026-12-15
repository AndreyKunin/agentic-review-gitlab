"""The /ai-review comment webhooks of every active project in a group (setup scripts; INSTALL.md "Install
Tier 2").

Run by the setup scripts in the reviewer image: ``python - add|remove``, with GITLAB_URL, GROUP, HOOK_URL,
HOOK_SECRET (add) and GITLAB_MAINTAINER_TOKEN — a maintainer's own token — in the environment. ``add`` creates
the missing webhooks and gives existing ones the current secret; ``remove`` deletes them.
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from typing import Any

API = os.environ["GITLAB_URL"].rstrip("/") + "/api/v4"
TOKEN = os.environ["GITLAB_MAINTAINER_TOKEN"]
HOOK_URL = os.environ["HOOK_URL"]


def call(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any, bytes]:
    request = urllib.request.Request(
        API + path, method=method, data=json.dumps(body).encode() if body else None,
        headers={"PRIVATE-TOKEN": TOKEN, "Content-Type": "application/json"},
    )  # fmt: skip
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


def pages(path: str) -> Iterator[dict[str, Any]]:
    page = "1"
    while page:
        status, headers, body = call("GET", f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        if status != 200:
            sys.exit(f"GitLab refused {path}: {status} {body[:200].decode(errors='replace')}")
        yield from json.loads(body)
        page = headers.get("x-next-page", "")


def main(mode: str) -> None:
    group = urllib.parse.quote(os.environ["GROUP"], safe="")
    hook = {"url": HOOK_URL, "token": os.environ.get("HOOK_SECRET", ""), "note_events": True,
            "push_events": False, "enable_ssl_verification": HOOK_URL.startswith("https://")}  # fmt: skip
    # active: neither archived nor scheduled for deletion (such a project refuses a webhook)
    for project in pages(f"/groups/{group}/projects?include_subgroups=true&active=true"):
        name, base = project["path_with_namespace"], f"/projects/{project['id']}/hooks"
        found = [h for h in pages(base) if h.get("url") == HOOK_URL]
        if mode == "remove":
            for h in found:
                call("DELETE", f"{base}/{h['id']}")
                print(f"{name}: webhook removed")
            continue
        status, _, body = call("PUT", f"{base}/{found[0]['id']}", hook) if found else call("POST", base, hook)
        said = body[:200].decode(errors="replace")
        print(f"{name}: " + (("webhook updated" if found else "webhook added") if status < 300 else
                             f"webhook not set ({status}: {said})"))  # fmt: skip


if __name__ == "__main__":
    main(sys.argv[1])
