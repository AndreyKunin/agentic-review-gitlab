"""Record the GitLab calls of Tier 3 (tier-3 plan T1) as test fixtures. Run by hand, never by tests.

    uv run --locked python -m tests.recording.record_gitlab_tier3 [--url http://localhost]

It works in the scratch project of ``record_gitlab`` (``<token owner>/ai-review-recordings``) and saves
``tests/unit/gitlab/recordings/gitlab-19-tier3.json``; ``gitlab-19.json`` is not touched. It records:

- the GitLab sign-in a Tier 3 service checks (tier-3 §6): GitLab's OAuth metadata, and
  ``GET /oauth/token/info`` with an OAuth token, a personal access token and garbage; ``GET /user`` and
  ``GET /projects`` with the OAuth token. For that it creates a temporary instance-wide OAuth application
  (scope ``read_user``, no client secret) with the administrator's token, signs ``test_dev`` in with PKCE as a
  browser would, and afterwards revokes the token and deletes the application.

Credentials, never printed and never saved (test plan §7, Test credentials):
``%USERPROFILE%/.ai-review/gitlab-recording-token`` (the scratch project's owner), ``gitlab-root-token`` (an
administrator: the temporary OAuth application), ``gitlab-test-dev-token`` (``test_dev``'s personal access
token), and ``test_dev``'s password in ``$GITLAB_TEST_DEV_PASSWORD`` or ``gitlab-test-dev-password``.
"""

import argparse
import json
import os
import pathlib
import re
import sys
import time
from typing import Any
from urllib.parse import quote

import httpx

from tests.recording.record_gitlab import (
    _PERSONAL_KEYS,
    DEV_TOKEN_FILE,
    KEPT_HEADERS,
    OUT,
    Recorder,
    _parse,
    _scrub,
    _token,
)
from tests.support.gitlab_sign_in import SignInFailed, sign_in

CREDENTIALS = pathlib.Path.home() / ".ai-review"
ROOT_TOKEN_FILE = CREDENTIALS / "gitlab-root-token"
DEV_PASSWORD_FILE = CREDENTIALS / "gitlab-test-dev-password"
REDIRECT = "http://127.0.0.1:33419/callback"
SCRUBBED = "[scrubbed]"


PERSONAL = set(re.findall(r"\|?([a-z_]+)", _PERSONAL_KEYS.pattern.split("(", 1)[1].split(")", 1)[0]))


def _personal_out(data: Any) -> Any:
    """Personal values replaced, by structure."""
    if isinstance(data, dict):
        return {
            key: SCRUBBED if key in PERSONAL and isinstance(value, str) else _personal_out(value)
            for key, value in data.items()
        }
    if isinstance(data, list):
        return [_personal_out(item) for item in data]
    return data


def _secret_file(path: pathlib.Path, variable: str) -> str:
    value = os.environ.get(variable) or (path.read_text(encoding="utf-8").strip() if path.exists() else "")
    if not value:
        sys.exit(f"missing: set {variable} or put it into {path}")
    return value


class Tier3Recorder(Recorder):
    """Also records calls outside /api/v4 (the OAuth endpoints) and scrubs every credential it saw."""

    hidden: list[str]

    def raw(
        self, name: str, method: str, path: str, *, headers: dict[str, str], client: httpx.Client
    ) -> httpx.Response:
        response = client.request(method, path, headers=headers)
        self.exchanges[name] = {
            "request": {"method": method, "path": path, "query": {}, "json": None},
            "response": {
                "status": response.status_code,
                "headers": {k: v for k, v in response.headers.items() if k.lower() in KEPT_HEADERS},
                "body": _parse(response),
            },
        }
        print(f"  {response.status_code}  {method:6} {path}  [{name}]")
        return response

    def save_tier3(self) -> None:
        text = json.dumps(
            {
                "gitlab_version": self.findings.get("version"),
                "exchanges": _personal_out(self.exchanges),
                "findings": self.findings,
            },
            indent=2,
            sort_keys=True,
        )
        for value in self.hidden:
            text = text.replace(value, SCRUBBED)
        text = _scrub(text, self.username, personal_keys=False)
        path = OUT / "gitlab-19-tier3.json"
        path.write_bytes(text.encode("utf-8") + b"\n")
        print(f"\nsaved {len(self.exchanges)} exchanges to {path}")


def _sign_in(url: str, client_id: str, password: str) -> dict[str, Any]:
    """test_dev signs in in a browser, consents, and the agent's app exchanges the code with PKCE."""
    try:
        return sign_in(url, "test_dev", password, client_id, REDIRECT)
    except SignInFailed as failed:
        sys.exit(str(failed))


def _record_sign_in(rec: Tier3Recorder, url: str, dev_token: str) -> None:
    root = _secret_file(ROOT_TOKEN_FILE, "GITLAB_ROOT_TOKEN")
    password = _secret_file(DEV_PASSWORD_FILE, "GITLAB_TEST_DEV_PASSWORD")
    rec.hidden += [root, password]
    with (
        httpx.Client(base_url=url, headers={"PRIVATE-TOKEN": root}, timeout=30) as admin,
        httpx.Client(base_url=url, timeout=30) as anonymous,
    ):
        rec.raw(
            "oauth_authorization_server",
            "GET",
            "/.well-known/oauth-authorization-server",
            headers={},
            client=anonymous,
        )
        created = admin.post(
            "/api/v4/applications",
            data={
                "name": f"ai-review-recording-{int(time.time())}",
                "redirect_uri": REDIRECT,
                "scopes": "read_user",
                "confidential": "false",
            },
        )
        if created.status_code != 201:
            sys.exit(f"the temporary OAuth application was refused: HTTP {created.status_code}")
        application = created.json()
        rec.findings["oauth_application_confidential"] = application.get("confidential")
        tokens: dict[str, Any] = {}
        try:
            tokens = _sign_in(url, application["application_id"], password)
            access, refresh = tokens["access_token"], tokens.get("refresh_token", "")
            rec.hidden += [access, refresh]
            rec.findings["oauth_token_scope"] = tokens.get("scope")
            rec.findings["oauth_token_expires_in"] = tokens.get("expires_in")
            rec.findings["oauth_client_id_is_64_hex"] = bool(
                re.fullmatch(r"[0-9a-f]{64}", application["application_id"])
            )
            bearer = {"Authorization": f"Bearer {access}"}
            rec.raw("token_info", "GET", "/oauth/token/info", headers=bearer, client=anonymous)
            rec.raw(
                "token_info_personal_token",
                "GET",
                "/oauth/token/info",
                headers={"Authorization": f"Bearer {dev_token}"},
                client=anonymous,
            )
            rec.raw(
                "token_info_garbage",
                "GET",
                "/oauth/token/info",
                headers={"Authorization": "Bearer not-a-token"},
                client=anonymous,
            )
            rec.raw("token_info_without_token", "GET", "/oauth/token/info", headers={}, client=anonymous)
            rec.raw("oauth_user", "GET", "/api/v4/user", headers=bearer, client=anonymous)
            rec.raw(
                "oauth_user_as_private_token",
                "GET",
                "/api/v4/user",
                headers={"PRIVATE-TOKEN": access},
                client=anonymous,
            )
            rec.raw("oauth_projects", "GET", "/api/v4/projects", headers=bearer, client=anonymous)
            rec.findings["oauth_application_uid_matches"] = (
                rec.exchanges["token_info"]["response"]["body"].get("application", {}).get("uid")
                == application["application_id"]
            )
        finally:
            if tokens.get("access_token"):
                anonymous.post(
                    "/oauth/revoke",
                    data={"token": tokens["access_token"], "client_id": application["application_id"]},
                )
            deleted = admin.delete(f"/api/v4/applications/{application['id']}")
            rec.findings["oauth_application_deleted"] = deleted.status_code == 204


def run(url: str, project_path: str) -> None:
    token = _token()
    dev_token = DEV_TOKEN_FILE.read_text(encoding="utf-8").strip() if DEV_TOKEN_FILE.exists() else ""
    if not dev_token:
        sys.exit(f"missing: {DEV_TOKEN_FILE}")
    with (
        httpx.Client(base_url=url, headers={"PRIVATE-TOKEN": token}, timeout=30) as client,
    ):
        rec = Tier3Recorder(client)
        rec.hidden = [token, dev_token]
        me = client.get("/api/v4/user").json()
        rec.username = me["username"]
        rec.findings["version"] = client.get("/api/v4/version").json().get("version")
        found = client.get(f"/api/v4/projects/{quote(me['username'] + '/' + project_path, safe='')}")
        if found.status_code != 200:
            sys.exit(
                f"run tests/recording/record_gitlab.py first: {me['username']}/{project_path} is missing"
            )
        project = found.json()
        rec.findings["project_id"] = project["id"]
        print("the GitLab sign-in")
        _record_sign_in(rec, url, dev_token)
        rec.save_tier3()
        print(
            "\nfindings:", json.dumps({k: v for k, v in rec.findings.items() if k != "project_id"}, indent=2)
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--url", default="http://localhost", help="GitLab base URL.")
    parser.add_argument(
        "--project", default="ai-review-recordings", help="The scratch project of record_gitlab."
    )
    args = parser.parse_args()
    run(args.url, args.project)
