"""Emulator parity (test plan §5.8, I-PAR-01): functional scenarios run against real GitLab CE must give the
threads, notes and outcomes they give against ``gitlab-emu``; a difference is an emulator defect.

F-GATE-01 and F-GATE-04 are I-E2E-01 and I-E2E-02 (``test_e2e.py``): the first pipeline blocks with two
threads and the verdict; the fix resolves the SQL thread with "✅ Fixed in" and the pipeline passes. F-THR-05
(the bulk publish failing once) cannot be injected into a real GitLab; I-FAIL-03 is its counterpart (GitLab
gone while the review publishes, then a clean retry: no duplicate threads, no leftover drafts). F-THR-02 runs
here with the functional scenario and the functional test's own assertions."""

from collections.abc import Iterator

import pytest

from tests.fixtures.samples import BASE_FILES
from tests.functional.test_tier1_threads_scope import NOTHING_TO_TRIAGE
from tests.integration.harness import It, Mr
from tests.unit.engine.test_engine_with_emu import SCENARIO, finding, rule, tool, verdict, verdicts


@pytest.fixture
def llm(it: It) -> Iterator[It]:
    yield it
    it.llm_reset()


def _thread(it: It, mr: Mr, title: str) -> dict:  # type: ignore[type-arg]
    return next(t for t in it.threads(mr) if title in t["notes"][0]["body"])


@pytest.mark.parametrize("tier", ["tier1", "tier2"])
def test_i_par_01_f_thr_02_fixed_rewritten_away_and_new(it: It, llm: It, tier: str) -> None:
    it.scenario(SCENARIO)
    mr = it.mr(tier)
    assert it.jobs(mr, it.wait_pipeline(mr))["ai-review"]["status"] == "failed"
    new = finding(
        "critical", "services/pipeline/routes/report.py", 2, "eval of the request body", "eval(request.body)"
    )
    it.scenario({"rules": [
        rule("triage", NOTHING_TO_TRIAGE),
        rule("review", tool("submit_review", findings=[new], what_changed="Query fixed, report added.")),
        rule("verify", verdicts(verdict("C1", "confirmed", "critical", "Execution."),
                                rechecks=[{"id": "O1", "status": "fixed", "reason": "Parameterised."}])),
    ]})  # fmt: skip
    pushed = it.commit(
        mr,
        {
            "services/pipeline/db.py": BASE_FILES["services/pipeline/db.py"],  # fixed
            "services/pipeline/routes/exports.py": None,  # removed: the high finding no longer applies
            "services/pipeline/routes/report.py": "def report(request):\n    eval(request.body)\n",
        },
        "fix one, remove one, add one",
    )
    pipeline = it.wait_pipeline(mr, pushed)
    job = it.jobs(mr, pipeline)["ai-review"]
    log = it.job_log(mr, job)
    assert job["status"] == "failed" and "exit code 1" in log, log[-3000:]  # the new problem is critical
    sql = _thread(it, mr, "SQL built by concatenation")
    assert sql["notes"][-1]["body"].startswith("✅ Fixed in") and sql["notes"][0]["resolved"]
    gone = _thread(it, mr, "User id from the query string")
    assert gone["notes"][-1]["body"].startswith("No longer applies") and gone["notes"][0]["resolved"]
    assert len(it.threads(mr)) == 3  # one new thread, nothing else posted
    added = _thread(it, mr, "eval of the request body")
    assert added["notes"][0]["position"]["new_path"] == "services/pipeline/routes/report.py"
    assert added["notes"][0]["position"]["new_line"] == 2
