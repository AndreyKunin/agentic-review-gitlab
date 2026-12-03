"""Git over HTTP for gitlab-emu: ``git http-backend`` as a CGI program, so the reviewer's real clone works.

URL: ``/<namespace>/<project>.git/<git path>``. Authentication is HTTP Basic with any username and a user's
token as password, as GitLab accepts it. Reading needs Reporter access, pushing Developer.
"""

import asyncio
import base64
import os
import subprocess

from starlette.requests import Request
from starlette.responses import Response

from tests.emulators.gitlab_emu.model import DEVELOPER, REPORTER
from tests.emulators.gitlab_emu.state import GitLabState


def _token(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("basic "):
        return None
    try:
        decoded = base64.b64decode(header[6:]).decode()
    except ValueError:
        return None
    return decoded.split(":", 1)[1] if ":" in decoded else None


def _unauthorized() -> Response:
    return Response(
        "HTTP Basic: Access denied\n",
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="gitlab-emu"'},
    )


async def serve(state: GitLabState, request: Request, project_path: str, git_path: str) -> Response:
    project = next((p for p in state.projects.values() if p.path == project_path), None)
    if project is None:
        return Response("Not Found\n", status_code=404)
    user = next((u for u in state.users.values() if u.token == _token(request)), None)
    if user is None:
        return _unauthorized()
    pushing = "git-receive-pack" in git_path or request.query_params.get("service") == "git-receive-pack"
    needed = DEVELOPER if pushing else REPORTER
    if not user.admin and project.members.get(user.id, 0) < needed:
        return Response("Forbidden\n", status_code=403)
    body = await request.body()
    env = {
        **os.environ,
        "GIT_PROJECT_ROOT": str(project.repo.parent),
        "GIT_HTTP_EXPORT_ALL": "1",
        "PATH_INFO": f"/{project.repo.name}/{git_path}",
        "REQUEST_METHOD": request.method,
        "QUERY_STRING": request.url.query,
        "CONTENT_TYPE": request.headers.get("content-type", ""),
        "CONTENT_LENGTH": str(len(body)),
        "REMOTE_USER": user.username,
        "REMOTE_ADDR": "127.0.0.1",
        # git compresses large request bodies; http-backend inflates them only when told the encoding
        "HTTP_CONTENT_ENCODING": request.headers.get("content-encoding", ""),
        "GIT_PROTOCOL": request.headers.get("git-protocol", ""),
    }
    result = await asyncio.to_thread(
        subprocess.run, ["git", "http-backend"], input=body, env=env, capture_output=True
    )
    return _cgi_response(result.stdout)


def _cgi_response(output: bytes) -> Response:
    separator = b"\r\n\r\n" if b"\r\n\r\n" in output else b"\n\n"
    head, _, body = output.partition(separator)
    status = 200
    headers: dict[str, str] = {}
    for line in head.decode("latin-1").splitlines():
        name, _, value = line.partition(":")
        if name.lower() == "status":
            status = int(value.strip().split()[0])
        elif name:
            headers[name.strip()] = value.strip()
    return Response(body, status_code=status, headers=headers)
