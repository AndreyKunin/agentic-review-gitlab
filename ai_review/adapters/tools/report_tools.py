"""analyser_reports tool (design §4.3): results of linters, SAST and secret detection passed in by the CI job.

Readable formats: GitLab's security reports (``gitlab-sast``, ``gitlab-secret-detection``,
``gitlab-dependency-scanning``: ``vulnerabilities[]`` with ``location.file`` / ``start_line``) and GitLab Code
Quality (``gitlab-code-quality``: a list of issues with ``location.path`` and ``lines.begin`` or
``positions.begin.line``). Each entry becomes one line ``path:line [severity] rule — message``; only entries
for files in the review scope are shown. A secret-detection entry shows its rule only — never the matched
text, which is the secret.
"""

from pydantic import Field

from ai_review.adapters.tools import Arguments, ReadOnlyTool, cap
from ai_review.domain.reports import ReportEntry, entries_of, entry_line
from ai_review.ports.llm import ToolSpec
from ai_review.ports.tools import Tool, ToolContext, ToolOutput

__all__ = ["ReportEntry", "entries_of", "tools"]  # the parsing lives in domain/reports.py


class ReportArguments(Arguments):
    kind: str | None = Field(default=None, max_length=100)


REPORTS = ToolSpec(
    name="analyser_reports",
    description=(
        "Results of analysers that ran in the pipeline before the review (linters, SAST, secret detection), "
        "for files in the review scope. `kind` selects one report kind, e.g. `sast`."
    ),
    input_schema={
        "type": "object",
        "properties": {"kind": {"type": "string", "description": "Report kind; omit for all."}},
    },
)


async def analyser_reports(context: ToolContext, args: ReportArguments) -> ToolOutput:
    reports = list(context.reports)
    if not reports:
        return ToolOutput("No analyser reports were passed to this review.")
    kinds = sorted({r.kind for r in reports})
    if args.kind is not None:
        reports = [r for r in reports if r.kind == args.kind]
        if not reports:
            return ToolOutput(
                f"No report of kind {args.kind!r}. Available: {', '.join(kinds)}.", is_error=True
            )
    sections = []
    for report in reports:
        entries = entries_of(report.format, report.content)
        if entries is None:
            sections.append(f"## {report.kind}\nFormat {report.format!r} cannot be read by the reviewer.")
            continue
        shown = [e for e in entries if context.scope.allows(e.path)]
        lines = [entry_line(e) for e in shown]
        outside = len(entries) - len(shown)
        tail = f"\n({outside} entries for files outside the review scope not shown)" if outside else ""
        sections.append(
            f"## {report.kind}\n" + ("\n".join(lines) if lines else "No entries in scope.") + tail
        )
    return ToolOutput(cap("\n\n".join(sections), context.output_cap, "ask for one kind"))


def tools(context: ToolContext) -> list[Tool]:
    return [ReadOnlyTool(REPORTS, ReportArguments, analyser_reports, context)]
