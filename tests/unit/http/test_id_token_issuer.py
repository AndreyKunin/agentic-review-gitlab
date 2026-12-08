"""The issuer of CI ID tokens may differ from the address the service reaches GitLab at (plan step 21).

GitLab signs ID tokens with its external URL (`iss`); a service inside a cluster often reaches GitLab at an
internal address. ``AI_REVIEW_OIDC_ISSUER`` names the external URL; the signing keys are still read from
``GITLAB_URL``. Without it the issuer is ``GITLAB_URL``, as before.
"""

import httpx
import pytest

from ai_review.adapters.config.env import ENV_VARS, Kind, Tier
from ai_review.http.auth import IdTokenVerifier
from ai_review.http.problem import Problem
from tests.support.gitlab_world import BASE, World

PUBLIC = "http://localhost"  # what a GitLab whose external_url is localhost writes into `iss`


def _token(world: World, issuer: str | None = None) -> str:
    return world.emu.issuer.mint(
        project_id=world.monorepo.id, project_path="grp/app", audience="ai-review", sha="a" * 40,
        extra={"iss": issuer} if issuer else None,
    )  # fmt: skip


async def test_a_separate_issuer_is_checked_while_keys_come_from_gitlab_url(
    world: World, http: httpx.AsyncClient
) -> None:
    verifier = IdTokenVerifier(gitlab_url=BASE, issuer=PUBLIC, audience="ai-review", http=http)
    caller = await verifier.verify(_token(world, PUBLIC))
    assert caller.project_id == world.monorepo.id  # the keys were read from GITLAB_URL
    with pytest.raises(Problem) as refused:
        await verifier.verify(_token(world))  # signed by the same GitLab, but `iss` is the internal address
    assert refused.value.status == 401 and f"not issued by {PUBLIC}" in str(refused.value.detail)


async def test_without_a_separate_issuer_it_is_gitlab_url(world: World, http: httpx.AsyncClient) -> None:
    verifier = IdTokenVerifier(gitlab_url=BASE, audience="ai-review", http=http)
    assert (await verifier.verify(_token(world))).project_id == world.monorepo.id
    with pytest.raises(Problem) as refused:
        await verifier.verify(_token(world, PUBLIC))
    assert refused.value.status == 401 and f"not issued by {BASE}" in str(refused.value.detail)


async def test_a_trailing_slash_does_not_matter(world: World, http: httpx.AsyncClient) -> None:
    verifier = IdTokenVerifier(gitlab_url=BASE + "/", issuer=PUBLIC + "/", audience="ai-review", http=http)
    assert (await verifier.verify(_token(world, PUBLIC))).project_id == world.monorepo.id


def test_the_setting_is_declared_for_the_service() -> None:
    (var,) = [v for v in ENV_VARS if v.name == "AI_REVIEW_OIDC_ISSUER"]
    assert (var.tier, var.kind, var.default, var.secret) == (Tier.TWO, Kind.URL, None, False)
    assert "GITLAB_URL" in var.description
