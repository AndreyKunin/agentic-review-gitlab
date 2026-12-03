"""Analyser reports of a review's pipeline, read from GitLab when an attempt starts (design §3.7, §5.3).

GitLab keeps the reports as job artifacts (``artifacts:reports``); it is the reliable copy. The Tier 2 service
neither receives nor stores them: each attempt — the first, one that waited for its turn, one resumed after a
restart — downloads them again, and they live only in the memory of the review process. So the secret values
in the secret-detection report never reach the database or its backups.

- No pipeline, a pipeline the bot cannot see (a fork's), or one without a secret-detection job: the review
  runs, and its summary note says secret detection did not run (§3.7).
- The pipeline **has** a secret-detection report but it cannot be read (expired, too large, not JSON): the
  review fails with ``analyser_reports_unavailable`` rather than send code the pipeline found secrets in.
- Other reports (SAST, dependency scanning, Code Quality) are advisory: one that cannot be read is left out.
- GitLab not answering raises ``GitLabError``, which fails the attempt like any GitLab outage (retryable).
"""

import json
import logging
from dataclasses import dataclass

from ai_review.domain.failures import Failure, FailureKind
from ai_review.ports.gitlab import GitLabError, GitLabErrorKind, GitLabPort, PipelineRef, ReportTooLarge
from ai_review.ports.tools import AnalyserReport

log = logging.getLogger("ai_review.reports")

SECRET_DETECTION = "secret_detection"
# GitLab's report artifact types (``artifacts[].file_type``) the reviewer reads, in this order.
REPORT_TYPES = (SECRET_DETECTION, "sast", "dependency_scanning", "codequality")


class ReportsUnavailable(Exception):
    """The pipeline's secret-detection report exists but cannot be used."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.failure = Failure(kind=FailureKind.ANALYSER_REPORTS_UNAVAILABLE, detail=detail)


@dataclass(frozen=True)
class PipelineReports:
    reports: tuple[AnalyserReport, ...] = ()
    secret_report: AnalyserReport | None = None


def parse_report(content: bytes, fallback_kind: str) -> AnalyserReport:
    """A report's JSON: GitLab's security reports name their scan type; Code Quality is a list."""
    data = json.loads(content)
    if isinstance(data, list):
        return AnalyserReport(kind="code_quality", format="gitlab-code-quality", content=data)
    scan = data.get("scan", {}) if isinstance(data, dict) else {}
    kind = str(scan.get("type") or fallback_kind) if isinstance(scan, dict) else fallback_kind
    return AnalyserReport(kind=kind, format="gitlab-" + kind.replace("_", "-"), content=data)


async def fetch_reports(gitlab: GitLabPort, pipeline: PipelineRef | None) -> PipelineReports:
    """The reports the pipeline's jobs uploaded; for a type uploaded by several jobs, the latest job's."""
    if pipeline is None:
        return PipelineReports()
    try:
        jobs = await gitlab.list_pipeline_jobs(pipeline)
    except GitLabError as error:
        if error.kind not in (GitLabErrorKind.NOT_FOUND, GitLabErrorKind.FORBIDDEN):
            raise
        # the bot cannot see the pipeline (a fork's, or deleted): whether secret detection ran is unknown,
        # as when no report was passed — the review runs and its summary note warns (§3.7)
        log.warning("pipeline %s of project %s cannot be read: %s", pipeline.pipeline_id, pipeline.project_id,
                    error.kind.value)  # fmt: skip
        return PipelineReports()
    latest: dict[str, int] = {}
    for job in sorted(jobs, key=lambda j: j.id):
        for kind in job.report_types:
            if kind in REPORT_TYPES:
                latest[kind] = job.id
    reports: list[AnalyserReport] = []
    secret: AnalyserReport | None = None
    for kind in REPORT_TYPES:
        if kind not in latest:
            continue
        report = await _download(gitlab, pipeline.project_id, latest[kind], kind)
        if report is None:
            continue
        reports.append(report)
        if kind == SECRET_DETECTION:
            secret = report
    return PipelineReports(reports=tuple(reports), secret_report=secret)


async def _download(gitlab: GitLabPort, project_id: int, job_id: int, kind: str) -> AnalyserReport | None:
    problem: str
    try:
        content = await gitlab.download_job_report(project_id, job_id, kind)
        if content is None:
            problem = f"the {kind} report of job {job_id} is no longer available in GitLab (expired?)"
        else:
            return parse_report(content, kind)
    except ReportTooLarge as error:
        problem = f"the {kind} report of job {job_id} is larger than {error.max_bytes} bytes"
    except ValueError:
        problem = f"the {kind} report of job {job_id} is not valid JSON"
    if kind == SECRET_DETECTION:
        raise ReportsUnavailable(problem)
    log.warning("analyser report left out: %s", problem)
    return None
