"""Step 2: triage — what are the essentials? (design §4.3 step 2; plan R3) — one call, no tools.

The model reads the change map (step 1), never the code, with the MR's title and description, the repository
and component maps, what the pipeline's analysers already reported and the open findings. It answers which
changes need close reading (focus, with their risk), what context they need, which files are trivial, which
components are affected, and what the MR does. It runs with ``model.triage_model`` (by default the review
model).

Code checks the answer before anything uses it, and records every correction:

- every changed file ends up in focus or trivial — a file the model left out goes to focus;
- a file may be trivial only if it cannot change behaviour (documentation, whitespace only, a pure rename, a
  test file, or only comments and blank lines changed); otherwise it goes to focus;
- focus names only changed files and their existing hunks; repeated entries for a file are merged;
- focus is ordered by risk — security, correctness, other — the model's order within each;
- components follow the rules of the component map, as the scope step did (``scope.merge``).
"""

from pathlib import PurePosixPath

from ai_review.application import prompts
from ai_review.application.steps import EngineContext
from ai_review.application.steps.components import component_map, direct_mapping, merge
from ai_review.application.steps.filter import change_map
from ai_review.application.steps.model import (
    RISK_ORDER,
    CompressedChange,
    ContextRequest,
    FileSummary,
    FocusData,
    PreparedReview,
    ScopeSubmission,
    TriageResult,
    TriageSubmission,
    TrivialData,
    UsageData,
)

TRIAGE_TURNS = 1  # no tools: a reply without the submit call gets one reminder
MR_TEXT_CHARS = 2_000  # the MR's title and description, cut
DOCUMENTATION_SUFFIXES = (".md", ".markdown", ".rst", ".txt", ".adoc")
DOCUMENTATION_NAMES = frozenset({"LICENSE", "LICENCE", "NOTICE", "CHANGELOG", "AUTHORS", "CODEOWNERS"})
COMMENT_PREFIXES = ("#", "//", "/*", "*", "*/", "--", "<!--", "-->", ";", '"""', "'''")


def _changed_lines(summary: FileSummary) -> list[str]:
    """The added and removed lines of a file's hunks, as the compressed diff shows them."""
    found = []
    for hunk in summary.hunks:
        for line in hunk.text.splitlines()[1:]:
            tag = line[6:7]
            if tag in ("+", "-"):
                found.append(line[8:])
    return found


def may_be_trivial(summary: FileSummary) -> bool:
    """Whether a file cannot change behaviour, so triage may leave it out of close reading."""
    pure = PurePosixPath(summary.path)
    if pure.suffix.lower() in DOCUMENTATION_SUFFIXES or pure.stem.upper() in DOCUMENTATION_NAMES:
        return True
    if summary.shown in ("whitespace_only", "renamed") or summary.test:
        return True
    if summary.shown != "diff" or not summary.hunks:
        return False
    if any("the same edit as" in h.text.splitlines()[0] for h in summary.hunks):
        return False  # a folded repeat: judged where it is shown
    return all(
        not text.strip() or text.strip().startswith(COMMENT_PREFIXES) for text in _changed_lines(summary)
    )


def _matches(path: str, pattern: str) -> bool:
    return path == pattern or PurePosixPath(path).full_match(pattern)


def check(
    submitted: TriageSubmission, change: CompressedChange
) -> tuple[tuple[FocusData, ...], tuple[TrivialData, ...], tuple[str, ...]]:
    """Code's checks of the model's focus and trivial lists (see the module text); returns them with the
    corrections made."""
    files = {f.path: f for f in change.files}
    corrections: list[str] = []
    trivial: dict[str, TrivialData] = {}
    for item in submitted.trivial:
        hits = [p for p in files if _matches(p, item.file)]
        if not hits:
            corrections.append(f"{item.file}: marked trivial but matches no changed file")
        for path in hits:
            if may_be_trivial(files[path]):
                trivial.setdefault(path, TrivialData(file=path, why=item.why.strip()))
            else:
                corrections.append(f"{path}: marked trivial but changes code — read closely")
    focus: dict[str, FocusData] = {}
    for entry in submitted.focus:
        if entry.file not in files:
            corrections.append(f"{entry.file}: in focus but not a changed file — left out")
            continue
        existing = {h.number for h in files[entry.file].hunks}
        named = [n for n in entry.hunks if n in existing]
        if len(named) < len(entry.hunks):
            corrections.append(f"{entry.file}: hunk numbers that do not exist were dropped")
        hunks = tuple(sorted(named)) if named else tuple(sorted(existing))
        if entry.file in focus:
            before = focus[entry.file]
            risk = min(before.risk, entry.risk, key=RISK_ORDER.__getitem__)
            focus[entry.file] = FocusData(
                file=entry.file,
                hunks=tuple(sorted(set(before.hunks) | set(hunks))),
                risk=risk,
                why=before.why,
            )
        else:
            focus[entry.file] = FocusData(
                file=entry.file, hunks=hunks, risk=entry.risk, why=entry.why.strip()
            )
        trivial.pop(entry.file, None)  # focus wins
    refused = {p for p in files for item in submitted.trivial if _matches(p, item.file)} - set(trivial)
    for path, summary in files.items():
        if path in focus or path in trivial:
            continue
        hunks = tuple(h.number for h in summary.hunks)
        if path in refused:  # its correction is already recorded
            focus[path] = FocusData(file=path, hunks=hunks, risk="other", why="changes code")
        else:
            focus[path] = FocusData(file=path, hunks=hunks, risk="other", why="not classified by triage")
            corrections.append(f"{path}: not classified by triage — read closely")
    ordered = sorted(focus.values(), key=lambda f: RISK_ORDER[f.risk])  # stable: the model's order within
    return tuple(ordered), tuple(trivial.values()), tuple(corrections)


def _open_findings(prepared: PreparedReview) -> str:
    return "\n".join(
        f"- {f.id} [{f.severity}] {f.file}:{f.line or '-'} {f.title}" for f in prepared.open_findings
    )


async def triage(
    context: EngineContext,
    prepared: PreparedReview,
    change: CompressedChange,
    *,
    mr_text: str = "",
    already_reported: str = "",
) -> TriageResult:
    """Step 2 over the compressed change of step 1; ``mr_text``: the MR's title and description."""
    paths = tuple(f.path for f in change.files)
    components = context.config.components
    mapped = direct_mapping(list(paths), components)
    if not paths:
        scope = merge(ScopeSubmission(affected=[], excluded=[]), components, mapped, paths, UsageData())
        return TriageResult(scope=scope, focus=(), context=(), trivial=(), summary="No changes to review.")
    result = await context.converse(
        system=prompts.triage_system(context.config.focus, context.config.instructions),
        message=prompts.triage_message(
            change_map=change_map(change),
            mr_text=mr_text[:MR_TEXT_CHARS],
            repository_map=prepared.repository_map,
            component_map=component_map(components),
            already_reported=already_reported,
            open_findings=_open_findings(prepared),
        ),
        submission=context.submission(
            "submit_triage",
            "Submit the focus, context, trivial files, components and summary.",
            TriageSubmission,
        ),
        limits=context.limits(max_turns=TRIAGE_TURNS),
        model=context.config.triage_model,
    )
    submitted = result.output
    usage = UsageData.of(result.usage)
    scope = merge(
        ScopeSubmission(affected=submitted.affected, excluded=submitted.excluded),
        components,
        mapped,
        paths,
        usage,
    )
    focus, trivial, corrections = check(submitted, change)
    return TriageResult(
        scope=scope,
        focus=focus,
        context=tuple(
            ContextRequest(
                need=c.need,
                symbol=(c.symbol or "").strip() or None,
                file=c.file,
                from_line=c.from_line,
                to_line=c.to_line,
                why=c.why.strip(),
            )
            for c in submitted.context
        ),
        trivial=trivial,
        summary=submitted.summary.strip(),
        corrections=corrections,
        usage=usage,
    )
