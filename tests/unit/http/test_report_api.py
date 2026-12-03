"""``GET /v1/report`` (plan step 17; design §5.3; test plan F-API-09 at unit level): the real service and
store over prepared data; the MRs' summary notes from a stand-in, since the prepared projects are not in
gitlab-emu."""

from pathlib import Path

from tests.support import report_data
from tests.support.report_data import EXPECTED, EXPECTED_4211, PROJECT
from tests.unit.http.conftest import Api
from tests.unit.http.test_api import problem_ok
from tests.unit.state.test_report import Notes

OCTOBER = {"from": "2026-10-01", "to": "2026-10-31"}


def prepared(api: Api, tmp_path: Path) -> Notes:
    report_data.insert(tmp_path / "ai-review.db")
    notes = Notes()
    assert api.report is not None
    api.report.gitlab = notes  # type: ignore[assignment]
    api.report.mr_state = notes
    return notes


async def test_f_api_09_every_figure_matches_the_prepared_data(api: Api, tmp_path: Path) -> None:
    prepared(api, tmp_path)
    answer = await api.client.get("/v1/report", params=OCTOBER, headers=api.admin())
    assert answer.status_code == 200 and answer.json() == EXPECTED


async def test_one_project(api: Api, tmp_path: Path) -> None:
    prepared(api, tmp_path)
    answer = await api.client.get(
        "/v1/report", params={**OCTOBER, "project_id": PROJECT}, headers=api.admin()
    )
    assert answer.json() == EXPECTED_4211


async def test_f_api_09_a_period_beyond_retention_lists_the_missing_parts(api: Api, tmp_path: Path) -> None:
    prepared(api, tmp_path)
    answer = await api.client.get("/v1/report", params={"from": "2024-01-01", "to": "2026-10-31"},
                                  headers=api.admin())  # fmt: skip
    parts = {p["part"] for p in answer.json()["incomplete"]}
    assert {"findings", "reviews", "gate_checks", "tokens_total"} <= parts


async def test_an_empty_database_reads_nothing_from_gitlab(api: Api) -> None:
    answer = await api.client.get("/v1/report", params=OCTOBER, headers=api.admin())
    body = answer.json()
    assert answer.status_code == 200 and body["reviews"]["total"] == 0 and body["incomplete"] == []


async def test_only_administrators_may_read_it(api: Api) -> None:
    problem_ok(await api.client.get("/v1/report", params=OCTOBER), 401, "unauthorized")
    problem_ok(await api.client.get("/v1/report", params=OCTOBER, headers=api.admin("dev")), 403, "forbidden")
    problem_ok(await api.client.get("/v1/report", params=OCTOBER, headers=api.ci()), 403, "forbidden")


async def test_the_period_is_checked(api: Api) -> None:
    missing = await api.client.get("/v1/report", params={"from": "2026-10-01"}, headers=api.admin())
    problem_ok(missing, 400, "invalid-request")
    assert missing.json()["errors"][0]["pointer"] == "/to"
    wrong = await api.client.get("/v1/report", params={"from": "2026-13-01", "to": "2026-10-31"},
                                 headers=api.admin())  # fmt: skip
    problem_ok(wrong, 400, "invalid-request")
    assert wrong.json()["errors"][0]["pointer"] == "/from"
    reversed_ = await api.client.get("/v1/report", params={"from": "2026-10-31", "to": "2026-10-01"},
                                     headers=api.admin())  # fmt: skip
    problem_ok(reversed_, 400, "invalid-request")
    assert reversed_.json()["errors"] == [{"pointer": "/to", "detail": "`to` is before `from`"}]
    bad_project = await api.client.get("/v1/report", params={**OCTOBER, "project_id": 0}, headers=api.admin())
    problem_ok(bad_project, 400, "invalid-request")
