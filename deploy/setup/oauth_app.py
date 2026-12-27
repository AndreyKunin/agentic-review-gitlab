"""The GitLab OAuth application of a Tier 3 installation, owned by a group (setup scripts; INSTALL.md "Install
Tier 3").

Run by the setup scripts in the reviewer image: ``python - create|delete``, with GITLAB_URL, GROUP and
GITLAB_OWNER_TOKEN (a group Owner's own token, never stored) in the environment; ``create`` also needs NAME
and REDIRECTS (the callback addresses, one per line), ``delete`` APP_ID. ``create`` prints the application's
id and client id, ``<id> <client id>``; its secret is dropped (Tier 3 needs none). ``delete`` accepts an
application that is gone already. GitLab 19.6 cannot change an application's callback addresses (a ``PUT``
answers 200 and changes nothing, recorded 2026-12-25), so a change is a new application.
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

GROUP = os.environ["GROUP"]
BASE = os.environ["GITLAB_URL"].rstrip("/") + "/api/v4/groups/"
API = BASE + urllib.parse.quote(GROUP, safe="") + "/applications"


def call(method: str, path: str = "", body: dict[str, Any] | None = None) -> tuple[int, Any]:
    request = urllib.request.Request(
        API + path, method=method, data=json.dumps(body).encode() if body else None,
        headers={"PRIVATE-TOKEN": os.environ["GITLAB_OWNER_TOKEN"], "Content-Type": "application/json"},
    )  # fmt: skip
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            return error.code, json.loads(raw)
        except ValueError:
            return error.code, raw.decode(errors="replace")[:200]
    except (urllib.error.URLError, OSError) as error:
        sys.exit(f"GitLab at {os.environ['GITLAB_URL']} cannot be reached: {error}")


def refused(status: int, answer: Any) -> None:
    if status == 401:
        sys.exit("GITLAB_OWNER_TOKEN is not a valid GitLab token (401)")
    if status == 403:
        sys.exit(f"GITLAB_OWNER_TOKEN's user is not an Owner of the group {GROUP} (403)")
    if status == 404:
        sys.exit(f"the group {GROUP} does not exist, or the token's user cannot see it (404)")
    sys.exit(f"GitLab answered {status}: {answer}")


def main(mode: str) -> None:
    if mode == "create":
        status, answer = call("POST", body={
            "name": os.environ["NAME"], "redirect_uri": os.environ["REDIRECTS"].strip(),
            "scopes": "read_user", "confidential": False,
        })  # fmt: skip
        if status != 201:
            refused(status, answer)
        print(answer["id"], answer["application_id"])
        return
    status, answer = call("DELETE", "/" + os.environ["APP_ID"])
    if status not in (204, 404):
        refused(status, answer)


if __name__ == "__main__":
    main(sys.argv[1])
