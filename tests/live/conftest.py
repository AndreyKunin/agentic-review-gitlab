"""Live smoke tests (plan step 4): one adapter against its real provider. Never part of an automated run.

Run them by hand with ``make test-live``, after setting ``AI_REVIEW_LIVE=1``, ``AI_REVIEW_LIVE_DEFAULTS_FILE``
(a defaults.yaml for the adapter) and the credentials it names. They cost a few hundred tokens.
"""

import os

import pytest

from tests.support.levels import live_skip_reason


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    reason = live_skip_reason(dict(os.environ))
    if reason is not None:
        for item in items:
            item.add_marker(pytest.mark.skip(reason=reason))
