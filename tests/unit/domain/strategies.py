"""Hypothesis strategies for domain values (test plan §3: property tests)."""

from hypothesis import strategies as st

from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.fingerprints import FindingId, fingerprint
from ai_review.domain.review_state import GateState, ReviewState, TrackedFinding

_SEGMENT_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-."

segments = st.text(alphabet=_SEGMENT_CHARS, min_size=1, max_size=12).filter(lambda s: s not in {".", ".."})

clean_paths = st.lists(segments, min_size=1, max_size=5).map("/".join)

shas = st.text(alphabet="0123456789abcdef", min_size=7, max_size=40)

# Evidence: code-like text that is not empty once whitespace is removed.
evidence_texts = st.text(min_size=1, max_size=200).filter(lambda s: "".join(s.split()) != "")

keys = st.text(alphabet="abcdefghijklmnopqrstuvwxyz-_0123456789", min_size=1, max_size=30)

# Free text as people and models write it: anything, including comment delimiters and newlines.
free_texts = st.text(min_size=1, max_size=120).filter(lambda s: s.strip() != "")


@st.composite
def tracked_findings(draw: st.DrawFn) -> tuple[FindingId, TrackedFinding]:
    file = draw(clean_paths)
    key = draw(keys)
    evidence = draw(evidence_texts)
    state = draw(st.sampled_from(FindingState))
    has_thread = True if state is FindingState.ACCEPTED else draw(st.booleans())
    finding = TrackedFinding(
        severity=draw(st.sampled_from(Severity)),
        state=state,
        file=file,
        line=draw(st.none() | st.integers(min_value=1, max_value=100_000)),
        title=draw(free_texts),
        key=key,
        evidence=evidence,
        has_thread=has_thread,
        state_changed_sha=None if state is FindingState.OPEN else draw(st.none() | shas),
        # one line of anything, or none: findings posted before briefs existed
        brief=draw(st.just("") | free_texts.map(lambda s: " ".join(s.split())).filter(bool)),
    )
    return fingerprint(file, key, evidence), finding


@st.composite
def review_states(draw: st.DrawFn) -> ReviewState:
    gate = draw(st.sampled_from(GateState))
    gate_sha = None if gate is GateState.NONE else draw(shas)
    findings = dict(draw(st.lists(tracked_findings(), max_size=6)))
    return ReviewState(
        gate=gate,
        gate_sha=gate_sha,
        last_reviewed_sha=draw(st.none() | shas),
        findings=findings,
        unread=tuple(draw(st.lists(clean_paths, max_size=4, unique=True))),
    )
