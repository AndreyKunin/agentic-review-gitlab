"""Escaping of model text in GitLab notes (design §3.7), checked against a real GitLab by the recorder.

``tests/recording/record_gitlab.py`` posts escaped text next to unescaped controls and records what GitLab
did.
Until the recording has been made with that check, the recorded test is skipped; the recorder's own logic is
tested here against a fake GitLab.
"""

import html
import json
import re
from typing import Any

import httpx
import pytest

from ai_review.application.steps.publish import safe_text
from tests.recording import record_gitlab
from tests.unit.gitlab.replay import EXCHANGES, FINDINGS

KEYS = (
    "escape_inputs",
    "escape_control_quick_action_ran",
    "escape_escaped_quick_action_ran",
    "escape_control_mention_linked",
    "escape_escaped_mention_linked",
    "escape_escaped_text_shows",
)


@pytest.mark.skipif(
    not all(k in FINDINGS for k in KEYS),
    reason="re-run tests/recording/record_gitlab.py against GitLab to record the escaping check",
)
def test_gitlab_runs_no_quick_action_and_links_no_mention_from_escaped_text() -> None:
    # The controls prove the check means something: unescaped, GitLab ran the quick action and linked a user.
    assert FINDINGS["escape_control_quick_action_ran"] and FINDINGS["escape_control_mention_linked"]
    assert not FINDINGS["escape_escaped_quick_action_ran"]
    assert not FINDINGS["escape_escaped_mention_linked"]
    # Readers still see "/label …" and "@…": judged from the recorded HTML (tags dropped, entities decoded,
    # zero-width spaces invisible). A label that exists is drawn as a badge without its "~".
    rendered = EXCHANGES["escape_markdown_escaped"]["response"]["body"]["html"]
    shown = html.unescape(re.sub(r"<[^>]+>", "", rendered)).replace("​", "")
    assert "Ping @developer-user about this." in shown
    assert "\n/label " in "\n" + shown
    for original, escaped in FINDINGS["escape_inputs"].items():  # the recording is of today's escaping
        assert (
            safe_text(original.replace("developer-user", "test_dev")).replace("test_dev", "developer-user")
            == escaped
        )


class FakeGitLab:
    """Answers the recorder's escaping calls like GitLab — or, with ``unsafe``, as if escaping failed."""

    def __init__(self, *, unsafe: bool) -> None:
        self.unsafe = unsafe
        self.labels: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body: dict[str, Any] = json.loads(request.content) if request.content else {}
        if path == "/api/v4/markdown":
            text = body["text"]
            shown = text.replace("&#47;", "/").replace("&#64;", "@")
            # like GitLab: entities are decoded before mentions are found; "unsafe" also ignores the space
            linked = "@test_dev" in (shown.replace("\u200b", "") if self.unsafe else shown)
            html = f'<p><a data-reference-type="user">{shown}</a></p>' if linked else f"<p>{shown}</p>"
            return httpx.Response(201, json={"html": html})
        if path.endswith("/notes"):
            note = body["body"]
            for word in note.split():
                if word.startswith("~") and (
                    note.startswith("/label") or (self.unsafe and note.startswith("&#47;label"))
                ):
                    self.labels.add(word[1:])
            return httpx.Response(201, json={"id": 1})
        if path.endswith("/labels"):
            return httpx.Response(201, json={})
        if request.method == "PUT":
            self.labels -= set(body.get("remove_labels", "").split(","))
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"labels": sorted(self.labels)})


def _check(unsafe: bool, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr("tests.recording.record_gitlab.time.sleep", lambda seconds: None)
    fake = FakeGitLab(unsafe=unsafe)
    with httpx.Client(transport=httpx.MockTransport(fake.handler), base_url="http://gitlab") as client:
        rec = record_gitlab.Recorder(client)
        record_gitlab._check_escaping(rec, 1, "/projects/1/merge_requests/1", "me/scratch")
    return rec.findings


def test_the_recorder_reports_safe_escaping(monkeypatch: pytest.MonkeyPatch) -> None:
    findings = _check(False, monkeypatch)
    assert findings["escape_control_quick_action_ran"] and findings["escape_control_mention_linked"]
    assert not findings["escape_escaped_quick_action_ran"] and not findings["escape_escaped_mention_linked"]
    assert findings["escape_escaped_text_shows"]
    assert findings["escape_inputs"]["/label ~ai-review-escape-check"] == "&#47;label ~ai-review-escape-check"


def test_the_recorder_notices_escaping_that_does_not_work(monkeypatch: pytest.MonkeyPatch) -> None:
    findings = _check(True, monkeypatch)
    assert findings["escape_escaped_quick_action_ran"] and findings["escape_escaped_mention_linked"]
