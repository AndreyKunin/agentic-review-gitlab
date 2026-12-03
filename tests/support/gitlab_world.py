"""Fixtures: gitlab-emu set up with the sample repositories, in process and served over HTTP.

Imported by tests/conftest.py, so every test may request them.
"""

import shutil
import threading
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import uvicorn

from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.domain.secrets import SecretValue
from ai_review.ports.gitlab import MrRef
from tests.emulators.gitlab_emu.app import GitLabEmulator, create_emulator
from tests.emulators.gitlab_emu.model import DEVELOPER, MAINTAINER, REPORTER, MergeRequest, Project
from tests.fixtures.samples import build_samples
from tests.support.fakes import FakeClock

BASE = "http://gitlab-emu"
TOKENS = {
    "bot": "bot-token",
    "dev": "dev-token",
    "reporter": "reporter-token",
    "maintainer": "maintainer-token",
    "outsider": "outsider-token",
}


@pytest.fixture(scope="session")
def sample_repos(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    return build_samples(tmp_path_factory.mktemp("samples"))


@dataclass
class World:
    emu: GitLabEmulator
    monorepo: Project
    mr: MergeRequest  # sample-monorepo, branch planted → main

    @property
    def ref(self) -> MrRef:
        return MrRef(project_id=self.monorepo.id, mr_iid=self.mr.iid)


@pytest.fixture
def world(sample_repos: dict[str, Path], tmp_path: Path) -> World:
    return build_world(sample_repos["sample-monorepo"], tmp_path)


def build_world(monorepo_source: Path, directory: Path) -> World:
    """gitlab-emu with users, grp/sample-monorepo (a copy of ``monorepo_source``) and MR !1 planted → main."""
    emu = create_emulator(base_url=BASE)
    state = emu.state
    users = {
        name: state.add_user(name if name != "bot" else "ai-review-bot", token)
        for name, token in TOKENS.items()
    }
    repo = Path(shutil.copytree(monorepo_source, directory / "sample-monorepo.git"))
    monorepo = state.add_project("grp/sample-monorepo", repo)
    monorepo.members.update(
        {
            users["bot"].id: DEVELOPER,
            users["dev"].id: DEVELOPER,
            users["reporter"].id: REPORTER,
            users["maintainer"].id: MAINTAINER,
        }
    )
    mr = state.add_merge_request(
        monorepo, source_branch="planted", target_branch="main", author=users["dev"], labels=["backend"]
    )
    return World(emu=emu, monorepo=monorepo, mr=mr)


@pytest.fixture
async def http(world: World) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=world.emu.api), base_url=BASE) as client:
        yield client


def client_for(http: httpx.AsyncClient, who: str = "bot") -> GitLabClient:
    return GitLabClient(base_url=BASE, token=SecretValue(TOKENS[who]), http=http, clock=FakeClock())


@pytest.fixture
def gitlab(http: httpx.AsyncClient) -> GitLabClient:
    return client_for(http)


@pytest.fixture
def served(world: World) -> Iterator[str]:
    config = uvicorn.Config(world.emu.api, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        thread.join(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"127.0.0.1:{port}"
    server.should_exit = True
    thread.join(5)
