"""The seed defaults.yaml at start (design §9.1): applied at first start and whenever ITS content changes — a
restart with an unchanged seed never undoes a change made through the API (F-CFG-07). The defect this test
was written for (the seed compared with the active revision) was fixed red → green; the check now lives in
``application.reconfigure.plan_start``."""

from pathlib import Path

from ai_review.adapters.config.store import ConfigFiles, digest
from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.application.reconfigure import plan_start, start_succeeded
from ai_review.ports.state import ConfigStatus, NewConfigRevision

SEED = b"version: 1\n# the seed\n"
API = b"version: 1\n# changed through the API\n"


async def test_an_unchanged_seed_leaves_an_api_change_active(tmp_path: Path) -> None:
    files = ConfigFiles(tmp_path)
    async with SqliteStateStore(tmp_path / "db") as store:
        first = await plan_start(store, files, SEED)
        await start_succeeded(store, first)
        api = await store.add_config_revision(
            NewConfigRevision(content_sha256=digest(API), submitted_by="ops")
        )
        files.write(api, API)
        await store.activate_config_revision(api)
        again = await plan_start(store, files, SEED)  # a restart, the seed unchanged
        statuses = {r.revision: r.status for r in await store.config_revisions()}
    assert first.revision == 1 and (again.revision, again.content, again.pending) == (api, API, False)
    assert statuses == {1: ConfigStatus.SUPERSEDED, api: ConfigStatus.ACTIVE}
