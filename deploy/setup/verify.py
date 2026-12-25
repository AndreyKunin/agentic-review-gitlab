"""``--verify`` of the setup scripts (INSTALL.md "Install Tier 2", "Install Tier 3"): the service answers at
its address as GitLab, the CI jobs and the developers' agents reach it.

Run by the setup scripts in the reviewer image: ``python - <the installation's settings file>``, with
SERVICE_URL, GITLAB_URL and TIER in the environment. Every tier: ``/readyz`` answers ready.
Tier 3: the sign-in metadata names the service's ``/mcp`` and GitLab as the developers reach it. Exit 0 when
all is as it should be, else 1, with what is wrong.
"""

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

import yaml

SERVICE = os.environ["SERVICE_URL"].rstrip("/")
METADATA = "/.well-known/oauth-protected-resource/mcp"


def get(path: str) -> Any:
    try:
        with urllib.request.urlopen(SERVICE + path, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        sys.exit(f"{SERVICE}{path}: HTTP {error.code} {error.read().decode(errors='replace')[:200]}")
    except (urllib.error.URLError, OSError, ValueError) as error:
        sys.exit(f"{SERVICE}{path}: {error}")


def main() -> None:
    ready = get("/readyz")
    if ready != {"status": "ready"}:
        sys.exit(f"{SERVICE}/readyz: {ready}, not ready (the service's log says why)")
    print(f"{SERVICE}/readyz: ready")
    if os.environ["TIER"] != "3":
        return
    with open(sys.argv[1], encoding="utf-8") as file:
        mcp = yaml.safe_load(file)["local_reviews"]["mcp"]
    gitlab = (mcp.get("gitlab_public_url") or os.environ["GITLAB_URL"]).rstrip("/")
    metadata = get(METADATA)
    resource, servers = metadata.get("resource"), metadata.get("authorization_servers")
    if resource != SERVICE + "/mcp":
        hint = ""
        if str(resource).startswith("http://") and SERVICE.startswith("https://"):
            hint = ": the TLS proxy does not send X-Forwarded-Proto: https"
        sys.exit(f"{SERVICE}{METADATA}: the resource is {resource}, not {SERVICE}/mcp{hint}")
    if servers != [gitlab]:
        named = ", ".join(str(s) for s in servers) if isinstance(servers, list) else str(servers)
        sys.exit(f"{SERVICE}{METADATA}: the agents sign in at {named}, not at {gitlab}")
    print(f"{SERVICE}{METADATA}: the agents sign in with GitLab at {gitlab}")


if __name__ == "__main__":
    main()
