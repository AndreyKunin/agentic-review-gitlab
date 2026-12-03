"""The configuration endpoints (plan step 16 part A; design §5.4): F-CFG-01…03 and F-API-07 at unit
level — the real service, store, revision files and dry run; the restart recorded instead of made."""

import yaml

from tests.unit.config.helpers import defaults_data
from tests.unit.http.conftest import ADMIN, Api
from tests.unit.http.test_api import problem_ok

YAML = {"Content-Type": "application/yaml"}


def _raised() -> bytes:
    data = defaults_data()
    data["budget"]["daily"]["max_input_tokens"] = 40_000_000
    return yaml.safe_dump(data, sort_keys=False).encode()


async def test_f_cfg_01_get_then_put_with_if_match(api: Api) -> None:
    got = await api.client.get("/v1/configuration", headers=api.admin())
    assert got.status_code == 200 and got.headers["content-type"].startswith("application/yaml")
    assert got.headers["etag"] == '"rev-1"' and yaml.safe_load(got.content)["version"] == 1
    put = await api.client.put(
        "/v1/configuration",
        content=_raised(),
        headers={**api.admin(), **YAML, "If-Match": got.headers["etag"]},
    )
    assert put.status_code == 202 and put.headers["location"] == "/v1/configuration/revisions/2"
    body = put.json()
    assert (body["revision"], body["status"], body["submitted_by"]) == (2, "pending", ADMIN)
    assert body["summary"] == "budget.daily.max_input_tokens: 10000000 → 40000000"
    assert api.restarts == [1]  # the service drains and re-executes with it
    history = (await api.client.get("/v1/configuration/revisions", headers=api.admin())).json()
    assert [r["revision"] for r in history["items"]] == [2, 1]
    one = (await api.client.get("/v1/configuration/revisions/2", headers=api.admin())).json()
    assert one["status"] == "pending" and one["applied_at"] is None and one["error"] is None


async def test_f_cfg_02_without_if_match_or_with_a_stale_etag(api: Api) -> None:
    headers = {**api.admin(), **YAML}
    problem_ok(await api.client.put("/v1/configuration", content=_raised(), headers=headers), 428,
               "precondition-required")  # fmt: skip
    stale = await api.client.put(
        "/v1/configuration", content=_raised(), headers={**headers, "If-Match": '"rev-0"'}
    )
    problem_ok(stale, 412, "precondition-failed")
    assert api.restarts == []


async def test_f_cfg_03_an_invalid_file_is_refused_with_each_problem(api: Api) -> None:
    data = defaults_data()
    data["gate"]["mode"] = "strict"
    data["retention"]["backups_kept"] = -1
    content = yaml.safe_dump(data, sort_keys=False).encode()
    answer = await api.client.put(
        "/v1/configuration", content=content, headers={**api.admin(), **YAML, "If-Match": '"rev-1"'}
    )
    problem_ok(answer, 422, "invalid-configuration")
    pointers = {e["pointer"] for e in answer.json()["errors"]}
    assert pointers == {"/gate/mode", "/retention/backups_kept"}
    assert all("line " in e["detail"] for e in answer.json()["errors"])
    assert api.restarts == []


async def test_f_cfg_03_a_new_adapter_whose_variable_is_not_set(api: Api) -> None:
    data = defaults_data()
    data["model"] = {
        "adapter": "openai_compatible", "model": "qwen", "verifier_model": "qwen",
        "max_concurrency_per_review": 2,
        "connection": {"base_url_env": "VLLM_BASE_URL",
                       "capabilities": {"tool_calling": True, "context_window_tokens": 32768}},
    }  # fmt: skip
    data["network"]["allowed_hosts"] = ["vllm.internal"]
    answer = await api.client.put(
        "/v1/configuration",
        content=yaml.safe_dump(data).encode(),
        headers={**api.admin(), **YAML, "If-Match": '"rev-1"'},
    )
    problem_ok(answer, 422, "invalid-configuration")
    assert "VLLM_BASE_URL is not set" in answer.json()["errors"][0]["detail"]


async def test_only_yaml_or_json_and_not_too_large(api: Api) -> None:
    headers = {**api.admin(), "If-Match": '"rev-1"'}
    text = await api.client.put(
        "/v1/configuration", content=b"x", headers={**headers, "Content-Type": "text/plain"}
    )
    problem_ok(text, 415, "unsupported-media-type")
    big = await api.client.put("/v1/configuration", content=b"#" * 300_000, headers={**headers, **YAML})
    problem_ok(big, 413, "request-too-large")


async def test_one_change_at_a_time(api: Api) -> None:
    headers = {**api.admin(), **YAML, "If-Match": '"rev-1"'}
    assert (await api.client.put("/v1/configuration", content=_raised(), headers=headers)).status_code == 202
    problem_ok(await api.client.put("/v1/configuration", content=_raised(), headers=headers), 409,
               "configuration-pending")  # fmt: skip


async def test_f_api_07_only_administrators(api: Api) -> None:
    paths = ["/v1/configuration", "/v1/configuration", "/v1/configuration/revisions",
             "/v1/configuration/revisions/1"]  # fmt: skip
    for method, path in zip(["GET", "PUT", "GET", "GET"], paths, strict=True):
        answer = await api.client.request(method, path, headers={**api.ci(), **YAML}, content=b"x")
        problem_ok(answer, 403, "forbidden")
    problem_ok(await api.client.get("/v1/configuration"), 401, "unauthorized")


async def test_a_revision_that_does_not_exist(api: Api) -> None:
    problem_ok(await api.client.get("/v1/configuration/revisions/9", headers=api.admin()), 404, "not-found")


async def test_waiting_for_a_revision_returns_as_soon_as_it_is_decided(api: Api) -> None:
    import asyncio

    headers = {**api.admin(), **YAML, "If-Match": '"rev-1"'}
    await api.client.put("/v1/configuration", content=_raised(), headers=headers)

    async def started() -> None:  # what the re-executed service does
        await asyncio.sleep(0.3)
        await api.store.activate_config_revision(2)

    task = asyncio.create_task(started())
    one = (await api.client.get("/v1/configuration/revisions/2?wait=10", headers=api.admin())).json()
    await task
    assert one["status"] == "active" and one["applied_at"] is not None
    assert (await api.client.get("/v1/configuration", headers=api.admin())).headers["etag"] == '"rev-2"'
