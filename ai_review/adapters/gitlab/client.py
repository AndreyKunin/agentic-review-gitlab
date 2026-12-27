"""GitLab REST client (design §4.5): the only code with GitLab write access.

Behaviour recorded from GitLab 19.6 (tests/unit/gitlab/recordings, decision Q36):

- A review is published like a human reviewer's batch: leftover drafts of the bot are deleted first, then one
  draft per item (a new thread, or a reply that may resolve its thread in the same draft — recorded to work),
  then one bulk publish. Drafts cannot reopen a thread, so a reopen is a PUT right after the publish (Q37).
- Bulk publish answers 204 even when it skips a draft it cannot place (a line outside the diff): the draft is
  simply left behind. So drafts are listed again after publishing; a line thread left behind is posted again
  as a thread on the MR itself, and anything still left is a ``publish_incomplete`` error, never silence.
- The reviewer's own comments are recognised by their author being the bot **and** their hidden marker: anyone
  can paste a marker into a comment, so a person's note is never taken for the bot's.
- Tier 3 (design §4.13): with the installation's ``signer``, ``list_bot_threads`` reads the attribution marker
  of each of the bot's notes into ``requested_by``. A marker is trusted only in the bot's note and only with a
  valid signature; a bot note whose marker does not verify was edited, which is logged. Without a signer
  (Tiers 1 and 2) nothing is read.
- While nothing is open the summary note is deleted and the state kept in a draft note of the bot: GitLab
  shows a draft to its author only (other users list neither the draft nor a note), and a draft can be
  edited in place (``PUT draft_notes/:id``).

``read_only(project_id, *also)`` gives review processes a client that refuses every write and every other
project (``also``: the project its pipeline ran in, for the analyser reports of a fork MR).
"""

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx

from ai_review.domain.fingerprints import FindingId
from ai_review.domain.review_state import (
    SUMMARY_MARKER,
    NoteKind,
    Requester,
    ReviewState,
    decode_state_block,
    encode_state_block,
    find_finding_markers,
    has_attribution_marker,
    read_attribution,
)
from ai_review.domain.secrets import SecretValue
from ai_review.domain.signing import Signer
from ai_review.ports.clock import Clock
from ai_review.ports.gitlab import (
    BotThread,
    DiffRefs,
    GitLabError,
    GitLabErrorKind,
    GitLabUser,
    LinePosition,
    MrDiscussion,
    MrNote,
    MrRef,
    MrSnapshot,
    NewThread,
    NoteRef,
    PipelineJob,
    PipelineRef,
    ProjectInfo,
    PublishedReview,
    Reply,
    ReportTooLarge,
    ReviewItem,
    SummaryNote,
    ThreadNote,
    TokenInfo,
    TreeEntry,
)

PER_PAGE = 100
MAX_REPORT_BYTES = 5 * 1024 * 1024  # one analyser report (design §5.3)
MAX_ATTEMPTS = 3  # for reads and idempotent writes on 429 / 5xx / network errors
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_TRANSIENT = frozenset(
    {GitLabErrorKind.UNAVAILABLE, GitLabErrorKind.RATE_LIMITED}
)  # what _RETRY_STATUSES give
log = logging.getLogger(__name__)


def _kind(status: int) -> GitLabErrorKind:
    if status == 401:
        return GitLabErrorKind.AUTH
    if status == 403:
        return GitLabErrorKind.FORBIDDEN
    if status == 404:
        return GitLabErrorKind.NOT_FOUND
    if status == 429:
        return GitLabErrorKind.RATE_LIMITED
    if status >= 500:
        return GitLabErrorKind.UNAVAILABLE
    return GitLabErrorKind.INVALID


def _retry_after_ms(headers: Mapping[str, str]) -> int | None:
    raw = headers.get("retry-after")
    try:
        return int(float(raw) * 1000) if raw is not None else None
    except ValueError:
        return None


def _position(position: LinePosition, refs: DiffRefs) -> dict[str, Any]:
    body: dict[str, Any] = {
        "position_type": "text",
        "base_sha": refs.base_sha,
        "start_sha": refs.start_sha,
        "head_sha": refs.head_sha,
        "new_path": position.new_path,
        "old_path": position.old_path,
    }
    if position.new_line is not None:
        body["new_line"] = position.new_line
    if position.old_line is not None:
        body["old_line"] = position.old_line
    return body


def _project_path(data: Mapping[str, Any]) -> str:
    """The target project's path from ``references.full`` ("group/project!iid"); "" when GitLab omits it."""
    full = str((data.get("references") or {}).get("full") or "")
    path, separator, _ = full.rpartition("!")
    return path if separator else ""


def _time(value: object) -> datetime | None:
    """GitLab's ISO time (``2026-11-30T07:29:52.338Z``); None when missing or unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _note(data: Mapping[str, Any]) -> MrNote:
    author = data.get("author") or {}
    return MrNote(
        note_id=int(data["id"]),
        body=str(data.get("body") or ""),
        author_id=int(author.get("id") or 0),
        author_username=str(author.get("username") or ""),
        system=bool(data.get("system")),
        created_at=_time(data.get("created_at")),
        updated_at=str(data.get("updated_at") or ""),
        resolved=bool(data.get("resolved")),
        resolved_by_id=int((data.get("resolved_by") or {}).get("id") or 0) or None,
    )


def _head_pipeline(data: Mapping[str, Any]) -> PipelineRef | None:
    """The MR's ``head_pipeline`` when it ran for the MR's head commit (GitLab may still show an older
    one)."""
    pipeline = data.get("head_pipeline") or {}
    if not pipeline.get("id") or not pipeline.get("project_id") or pipeline.get("sha") != data.get("sha"):
        return None
    return PipelineRef(project_id=int(pipeline["project_id"]), pipeline_id=int(pipeline["id"]))


class GitLabClient:
    def __init__(
        self,
        *,
        base_url: str,
        token: SecretValue,
        http: httpx.AsyncClient,
        clock: Clock,
        allowed_projects: frozenset[int] | None = None,
        signer: Signer | None = None,
        after_call: Callable[[], Awaitable[object]] | None = None,
    ) -> None:
        self._api = base_url.rstrip("/") + "/api/v4"
        self._signer = signer  # Tier 3: reads the attribution markers (design §4.13)
        self._after_call = after_call
        self.wrote = False  # a request other than GET was sent: GitLab may have changed (watched())
        self._token = token
        self._http = http
        self._clock = clock
        self._allowed = allowed_projects  # set: read-only client for these projects
        self._bot: GitLabUser | None = None

    # ── plumbing ─────────────────────────────────────────────────────────────

    def read_only(self, project_id: int, *also: int) -> GitLabClient:
        """A client for a review process: reads of ``project_id`` (and ``also``) only, no writes (§4.7)."""
        return GitLabClient(
            base_url=self._api.removesuffix("/api/v4"),
            token=self._token,
            http=self._http,
            clock=self._clock,
            allowed_projects=frozenset((project_id, *also)),
        )

    def watched(self, after_call: Callable[[], Awaitable[object]]) -> GitLabClient:
        """A client for one Tier 3 publish (design §4.7, step 4): ``after_call`` runs after each request to
        GitLab, to refresh the MR's lease, and ``wrote`` tells whether any request other than GET was sent."""
        client = GitLabClient(
            base_url=self._api.removesuffix("/api/v4"),
            token=self._token,
            http=self._http,
            clock=self._clock,
            signer=self._signer,
            after_call=after_call,
        )
        client._bot = self._bot
        return client

    def _check_project(self, project_id: int) -> None:
        if self._allowed is not None and project_id not in self._allowed:
            raise GitLabError(GitLabErrorKind.NOT_ALLOWED)

    def _check_write(self) -> None:
        if self._allowed is not None:
            raise GitLabError(GitLabErrorKind.NOT_ALLOWED)

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        token: SecretValue | None = None,
        retry: bool = True,
        bearer: bool = False,
        api: bool = True,
    ) -> httpx.Response:
        """``bearer``: the token goes as ``Authorization: Bearer`` (an OAuth token: GitLab refuses one in
        ``PRIVATE-TOKEN``, recorded on 19.6.2). ``api=False``: ``path`` is outside ``/api/v4``, such as
        ``/oauth/token/info``."""
        if method != "GET":
            self.wrote = True  # before sending: a request that fails may still have changed something
        try:
            return await self._request(method, path, params, json, token, retry, bearer, api)
        finally:
            if self._after_call is not None:
                await self._after_call()

    async def _request(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None,
        json: Any,
        token: SecretValue | None,
        retry: bool,
        bearer: bool,
        api: bool,
    ) -> httpx.Response:
        attempts = MAX_ATTEMPTS if retry else 1
        secret = (token or self._token).reveal()
        headers = {"Authorization": f"Bearer {secret}"} if bearer else {"PRIVATE-TOKEN": secret}
        url = (self._api if api else self._api.removesuffix("/api/v4")) + path
        for attempt in range(1, attempts + 1):
            try:
                response = await self._http.request(method, url, params=params, json=json, headers=headers)
            except httpx.HTTPError:
                if attempt == attempts:
                    raise GitLabError(GitLabErrorKind.UNAVAILABLE) from None
                await self._clock.sleep(attempt)
                continue
            if response.status_code in _RETRY_STATUSES and attempt < attempts:
                await self._clock.sleep((_retry_after_ms(response.headers) or attempt * 1000) / 1000)
                continue
            if response.status_code >= 400:
                raise GitLabError(
                    _kind(response.status_code),
                    status=response.status_code,
                    retry_after_ms=_retry_after_ms(response.headers),
                )
            return response
        raise AssertionError("unreachable")  # pragma: no cover

    async def _pages(self, path: str, params: Mapping[str, Any] | None = None) -> list[Any]:
        """Every item of a paginated collection, following x-next-page."""
        items: list[Any] = []
        page: str | None = "1"
        while page:
            response = await self._send(
                "GET", path, params={**(params or {}), "per_page": PER_PAGE, "page": page}
            )
            items.extend(response.json())
            page = response.headers.get("x-next-page") or None
        return items

    @staticmethod
    def _mr_path(mr: MrRef) -> str:
        return f"/projects/{mr.project_id}/merge_requests/{mr.mr_iid}"

    async def bot(self) -> GitLabUser:
        """The user the client's token belongs to: the reviewer bot."""
        if self._bot is None:
            self._bot = await self.get_user(self._token)
        return self._bot

    # ── reading ──────────────────────────────────────────────────────────────

    async def get_merge_request(self, mr: MrRef) -> MrSnapshot:
        self._check_project(mr.project_id)
        data = (await self._send("GET", self._mr_path(mr))).json()
        refs = data.get("diff_refs") or {}
        # GitLab shows diff_refs before it has written the diff ("preparing"), and refuses positions on them
        # until then: they count as missing while it prepares
        preparing = data.get("detailed_merge_status") == "preparing"
        diff_refs = (
            DiffRefs(base_sha=refs["base_sha"], start_sha=refs["start_sha"], head_sha=refs["head_sha"])
            if refs.get("base_sha") and refs.get("head_sha") and refs.get("start_sha") and not preparing
            else None
        )
        return MrSnapshot(
            ref=mr,
            title=data.get("title", ""),
            source_project_id=data["source_project_id"],
            target_project_id=data["target_project_id"],
            source_branch=data["source_branch"],
            target_branch=data["target_branch"],
            head_sha=data["sha"],
            diff_refs=diff_refs,
            state=data.get("state", ""),
            author_username=(data.get("author") or {}).get("username", ""),
            web_url=data.get("web_url", ""),
            target_project_path=_project_path(data),
            head_pipeline=_head_pipeline(data),
            description=data.get("description") or "",
        )

    async def project_id(self, path_or_id: str) -> int:
        if path_or_id.isdigit():
            return int(path_or_id)
        data = (await self._send("GET", f"/projects/{quote(path_or_id, safe='')}")).json()
        self._check_project(data["id"])
        return int(data["id"])

    async def read_repository_file(self, project_id: int, path: str, ref: str) -> bytes | None:
        """The file's bytes at ``ref``, or None when it does not exist there."""
        self._check_project(project_id)
        try:
            response = await self._send(
                "GET",
                f"/projects/{project_id}/repository/files/{quote(path, safe='')}/raw",
                params={"ref": ref},
            )
        except GitLabError as error:
            if error.kind is GitLabErrorKind.NOT_FOUND:
                return None
            raise
        return response.content

    async def get_repository_tree(self, project_id: int, ref: str, depth: int) -> list[TreeEntry]:
        """Files and directories at most ``depth`` levels deep (design §4.3, repository map)."""
        self._check_project(project_id)
        items = await self._pages(
            f"/projects/{project_id}/repository/tree", {"ref": ref, "recursive": "true"}
        )
        return [
            TreeEntry(path=item["path"], kind="tree" if item["type"] == "tree" else "blob")
            for item in items
            if item["path"].count("/") < depth
        ]

    async def get_member_access_level(self, project_id: int, user_id: int) -> int:
        """The user's access level in the project, inherited ones included; 0 when not a member."""
        self._check_project(project_id)
        try:
            response = await self._send("GET", f"/projects/{project_id}/members/all/{user_id}")
        except GitLabError as error:
            if error.kind is GitLabErrorKind.NOT_FOUND:
                return 0
            raise
        return int(response.json()["access_level"])

    async def get_user(self, token: SecretValue, *, bearer: bool = False) -> GitLabUser:
        """Who ``token`` belongs to (Tier 2: identify an admin caller by their own token). ``bearer``: an
        OAuth token, which GitLab takes only as ``Authorization: Bearer`` (Tier 3, design §5.9)."""
        data = (await self._send("GET", "/user", token=token, bearer=bearer)).json()
        return GitLabUser(
            id=int(data["id"]),
            username=data["username"],
            bot=bool(data.get("bot")),
            state=str(data.get("state") or "active"),
        )

    async def find_summary_note(self, mr: MrRef) -> SummaryNote | None:
        """The reviewer's summary note: written by the bot and carrying the summary marker, the newest when a
        save stopped between posting the new note and deleting the old one; else the bot's draft that keeps
        the state while nothing is open (``hidden``)."""
        self._check_project(mr.project_id)
        notes = await self._summary_notes(mr)
        if notes:
            body = notes[-1].get("body", "")
            return SummaryNote(note_id=int(notes[-1]["id"]), body=body, state=decode_state_block(body))
        draft = await self._state_draft(mr)
        if draft is not None:
            body = str(draft.get("note") or "")
            state = decode_state_block(body)
            return SummaryNote(note_id=int(draft["id"]), body=body, state=state, hidden=True)
        return None

    async def _summary_notes(self, mr: MrRef) -> list[dict[str, Any]]:
        """The bot's visible summary notes, oldest first: one, or two after an interrupted save."""
        bot = await self.bot()
        notes = await self._pages(self._mr_path(mr) + "/notes", {"sort": "asc", "order_by": "created_at"})
        return [
            note
            for note in notes
            if not note.get("system")
            and (note.get("author") or {}).get("username") == bot.username
            and SUMMARY_MARKER in note.get("body", "")
        ]

    async def _retire_notes(self, mr: MrRef, notes: list[dict[str, Any]], newest: int | None) -> None:
        """Take earlier summary notes away: delete them, but a note that people replied under becomes one
        line pointing at the newest summary note (``newest``; None: nothing is open), without the marker and
        the state, and its thread is resolved. GitLab 19.6.2 keeps the replies of a deleted note as an
        unresolved thread, which holds the merge back where all threads must be resolved (probed
        2026-12-25); the stub keeps what they answered. The thread is resolved before the note is rewritten:
        a note rewritten first and then left unresolved has no marker, so no later save would find it."""
        if not notes:
            return
        discussions = await self._pages(self._mr_path(mr) + "/discussions")
        by_note = {int(n["id"]): d for d in discussions for n in d.get("notes") or []}
        stub: str | None = None
        for note in notes:
            note_id = int(note["id"])
            discussion = by_note.get(note_id)
            replied = discussion is not None and any(
                int(n["id"]) != note_id and not n.get("system") for n in discussion.get("notes") or []
            )
            if not replied:
                try:
                    await self._send("DELETE", self._mr_path(mr) + f"/notes/{note_id}")
                except GitLabError as error:
                    if error.kind is not GitLabErrorKind.NOT_FOUND:  # gone already: what deleting wants
                        raise
                continue
            assert discussion is not None
            if discussion.get("resolved") is False:
                await self.resolve_discussion(mr, str(discussion["id"]))
            if stub is None:
                stub = await self._stub_text(mr, newest)
            await self._send("PUT", self._mr_path(mr) + f"/notes/{note_id}", json={"body": stub})

    async def _stub_text(self, mr: MrRef, newest: int | None) -> str:
        if newest is None:
            return "<sub>🤖 AI review: nothing is open now, so there is no summary note.</sub>"
        web_url = (await self.get_merge_request(mr)).web_url
        link = f"[the newest summary note]({web_url}#note_{newest})"
        return f"<sub>🤖 AI review: the summary moved to {link}.</sub>"

    async def _state_draft(self, mr: MrRef) -> dict[str, Any] | None:
        """The bot's draft holding the state. Only its author sees a draft (recorded from GitLab 19.6)."""
        for draft in await self._bot_drafts(mr):
            if SUMMARY_MARKER in str(draft.get("note") or "") and not draft.get("discussion_id"):
                return draft
        return None

    async def list_bot_threads(self, mr: MrRef) -> list[BotThread]:
        """The reviewer's finding threads, with whether (and by whom) each was resolved."""
        self._check_project(mr.project_id)
        bot = await self.bot()
        threads: list[BotThread] = []
        for discussion in await self._pages(self._mr_path(mr) + "/discussions"):
            notes = discussion.get("notes") or []
            if not notes:
                continue
            first = notes[0]
            if first.get("system") or (first.get("author") or {}).get("username") != bot.username:
                continue
            markers = find_finding_markers(first.get("body", ""))
            if not markers:
                continue
            resolved = bool(first.get("resolved"))
            resolved_by = (first.get("resolved_by") or {}).get("username") if resolved else None
            finding_id = markers[0]
            threads.append(
                BotThread(
                    discussion_id=discussion["id"],
                    first_note_id=int(first["id"]),
                    finding_id=finding_id,
                    resolved=resolved,
                    resolved_by=resolved_by,
                    has_position=bool(first.get("position")),
                    resolved_by_bot=resolved and resolved_by == bot.username,
                    body=str(first.get("body") or ""),
                    replies=tuple(
                        self._thread_note(mr, note, bot.username, finding_id)
                        for note in notes[1:]
                        if not note.get("system")
                    ),
                    requested_by=self._requester(mr, first, NoteKind.THREAD, finding_id),
                )
            )
        return threads

    def _thread_note(
        self, mr: MrRef, note: Mapping[str, Any], bot_username: str, finding_id: FindingId
    ) -> ThreadNote:
        author = str((note.get("author") or {}).get("username") or "")
        by_bot = author == bot_username
        return ThreadNote(
            author=author,
            body=str(note.get("body") or ""),
            by_bot=by_bot,  # a person's note is never read for a marker: anyone can paste one
            requested_by=self._requester(mr, note, NoteKind.REPLY, finding_id) if by_bot else None,
        )

    def _requester(
        self, mr: MrRef, note: Mapping[str, Any], kind: NoteKind, finding_id: FindingId
    ) -> Requester | None:
        """The attribution of one of the bot's notes (design §4.13); None without a signer or a valid marker.
        A marker that does not verify in the bot's own note means the note was edited: logged, ignored."""
        body = str(note.get("body") or "")
        if self._signer is None or not has_attribution_marker(body):
            return None
        requester = read_attribution(self._signer, body, kind, finding_id)
        if requester is None:
            log.warning(
                "the attribution marker in the bot's note %s of MR %s!%s does not verify; it is ignored",
                note.get("id"), mr.project_id, mr.mr_iid,
            )  # fmt: skip
        return requester

    # ── writing ──────────────────────────────────────────────────────────────

    async def upsert_summary_note(
        self, mr: MrRef, body_md: str, state: ReviewState, *, shown: bool = True
    ) -> NoteRef:
        """Post the summary note at the end of the MR and delete the one before (design §3.6; user decision
        2026-12-25: it was edited in place, and GitLab's pagination hid it among many threads). The new note
        is posted first, so a save that stops in between leaves two notes and the newest is read; the next
        save takes both away. An earlier note with replies becomes a resolved stub (``_retire_notes``).
        ``shown=False``: nothing is open, so the note is taken away and the state kept in the
        bot's draft, which only the bot sees; shown again, the note is posted anew and the draft deleted (user
        decision 2026-12-09)."""
        self._check_write()
        body = f"{SUMMARY_MARKER}\n{encode_state_block(state)}\n{body_md}"
        self._check_project(mr.project_id)
        visible = await self._summary_notes(mr)
        draft = await self._state_draft(mr)  # with a visible note: left by a run stopped between two writes
        if not shown:
            if draft is None:
                data = await self._create_draft(mr, {"note": body})
            else:
                path = self._mr_path(mr) + f"/draft_notes/{draft['id']}"
                data = (await self._send("PUT", path, json={"note": body})).json()
            await self._retire_notes(mr, visible, None)  # after the state is safe in the draft
            return NoteRef(note_id=int(data["id"]))
        data = await self._post_summary(mr, body, {int(n["id"]) for n in visible})
        try:  # the state is safe in the new note: what is left over, the next save takes away
            await self._retire_notes(mr, visible, int(data["id"]))
            if draft is not None:
                await self._delete_drafts(mr, [draft])
        except GitLabError as error:
            log.warning(
                "the earlier summary note of MR %s!%s was not taken away (%s); the next save takes it away",
                mr.project_id, mr.mr_iid, error,
            )  # fmt: skip
        return NoteRef(note_id=int(data["id"]))

    async def _post_summary(self, mr: MrRef, body: str, before: set[int]) -> dict[str, Any]:
        """Post the summary note, retried like an idempotent write: a POST is not one, so after a failure the
        notes are read first, and a note GitLab posted although its answer was lost is taken, not posted
        twice."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = await self._send(
                    "POST", self._mr_path(mr) + "/notes", json={"body": body}, retry=False
                )
                result: dict[str, Any] = response.json()
                return result
            except GitLabError as error:
                if error.kind not in _TRANSIENT or attempt == MAX_ATTEMPTS:
                    raise
            posted = [
                note
                for note in await self._summary_notes(mr)
                if int(note["id"]) not in before and str(note.get("body") or "").strip() == body.strip()
            ]
            if posted:
                return posted[-1]
            await self._clock.sleep(attempt)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _bot_drafts(self, mr: MrRef) -> list[dict[str, Any]]:
        bot = await self.bot()
        drafts = await self._pages(self._mr_path(mr) + "/draft_notes")
        return [d for d in drafts if d.get("author_id") == bot.id]

    async def _delete_drafts(self, mr: MrRef, drafts: list[dict[str, Any]]) -> None:
        for draft in drafts:
            await self._send("DELETE", self._mr_path(mr) + f"/draft_notes/{draft['id']}")

    async def _create_draft(self, mr: MrRef, body: dict[str, Any]) -> dict[str, Any]:
        response = await self._send("POST", self._mr_path(mr) + "/draft_notes", json=body, retry=False)
        result: dict[str, Any] = response.json()
        return result

    async def publish_review(
        self, mr: MrRef, diff_refs: DiffRefs, items: Sequence[ReviewItem]
    ) -> PublishedReview:
        """Publish ``items`` as one batch review; safe to repeat after a failure (design §4.7, step 7).

        Bulk publish would post every draft of the bot, so the state's draft is deleted with the leftovers:
        the caller has read the state already and saves it right after."""
        self._check_write()
        await self._delete_drafts(mr, await self._bot_drafts(mr))
        line_threads: dict[int, NewThread] = {}
        threads = replies = 0
        for item in items:
            if isinstance(item, NewThread):
                body: dict[str, Any] = {"note": item.body}
                if item.position is not None:
                    body["position"] = _position(item.position, diff_refs)
                draft = await self._create_draft(mr, body)
                if item.position is not None:
                    line_threads[int(draft["id"])] = item
                threads += 1
            else:
                body = {"note": item.body, "in_reply_to_discussion_id": item.discussion_id}
                if item.resolve:
                    body["resolve_discussion"] = True
                await self._create_draft(mr, body)
                replies += 1
        moved: list[FindingId] = []
        if items:
            await self._send("POST", self._mr_path(mr) + "/draft_notes/bulk_publish", retry=False)
            left = await self._bot_drafts(mr)
            unplaced = [line_threads[int(d["id"])] for d in left if int(d["id"]) in line_threads]
            if unplaced:
                # GitLab would not place these lines: post them as threads on the MR itself (design §3.6).
                await self._delete_drafts(mr, [d for d in left if int(d["id"]) in line_threads])
                for thread in unplaced:
                    await self._create_draft(mr, {"note": thread.body})
                    moved.append(thread.finding_id)
                await self._send("POST", self._mr_path(mr) + "/draft_notes/bulk_publish", retry=False)
                left = await self._bot_drafts(mr)
            if left:
                raise GitLabError(GitLabErrorKind.PUBLISH_INCOMPLETE)
        reopened = []
        for item in items:
            if isinstance(item, Reply) and item.reopen:
                await self._send(
                    "PUT",
                    self._mr_path(mr) + f"/discussions/{item.discussion_id}",
                    params={"resolved": "false"},
                )
                reopened.append(item.discussion_id)
        return PublishedReview(
            threads=threads, replies=replies, reopened=tuple(reopened), moved_to_mr=tuple(moved)
        )

    async def reply_in_discussion(self, mr: MrRef, discussion_id: str, body_md: str) -> NoteRef:
        """A reply in a thread outside a batch: answers to questions (design §3.4, flow 3)."""
        self._check_write()
        response = await self._send(
            "POST",
            self._mr_path(mr) + f"/discussions/{discussion_id}/notes",
            json={"body": body_md},
            retry=False,
        )
        return NoteRef(note_id=int(response.json()["id"]), discussion_id=discussion_id)

    async def create_note(self, mr: MrRef, body_md: str) -> NoteRef:
        """A comment of its own on the MR: the answer to a comment outside the reviewer's own threads, which
        the reviewer never writes into (user decision 2026-12-20)."""
        self._check_write()
        response = await self._send("POST", self._mr_path(mr) + "/notes", json={"body": body_md}, retry=False)
        return NoteRef(note_id=int(response.json()["id"]))

    async def resolve_discussion(self, mr: MrRef, discussion_id: str) -> None:
        """Resolve a thread: the one a reply to a plain comment made (design §5.3); setting a state, so
        repeating it changes nothing."""
        self._check_write()
        await self._send(
            "PUT", self._mr_path(mr) + f"/discussions/{discussion_id}", params={"resolved": "true"}
        )

    async def get_note(self, mr: MrRef, note_id: int) -> MrNote | None:
        """One comment of the MR as it is now; None when it was deleted (a command is read from GitLab)."""
        self._check_project(mr.project_id)
        try:
            data = (await self._send("GET", self._mr_path(mr) + f"/notes/{note_id}")).json()
        except GitLabError as error:
            if error.kind is GitLabErrorKind.NOT_FOUND:
                return None
            raise
        return _note(data)

    async def list_discussions(self, mr: MrRef) -> list[MrDiscussion]:
        """Every discussion of the MR with all its notes: the conversation a question is answered from, and
        whether a question has its answer yet (design §5.3; GitLab is the store, §4.8)."""
        self._check_project(mr.project_id)
        return [
            MrDiscussion(
                discussion_id=str(item["id"]),
                individual=bool(item.get("individual_note")),
                notes=tuple(_note(n) for n in item.get("notes") or ()),
            )
            for item in await self._pages(self._mr_path(mr) + "/discussions")
        ]

    # ── pipelines: analyser reports (design §3.7, §5.3) ─────────────────────

    async def list_pipeline_jobs(self, pipeline: PipelineRef) -> list[PipelineJob]:
        """The pipeline's jobs (retried jobs included) and the report artifacts each uploaded."""
        self._check_project(pipeline.project_id)
        items = await self._pages(
            f"/projects/{pipeline.project_id}/pipelines/{pipeline.pipeline_id}/jobs",
            {"include_retried": "true"},
        )
        return [
            PipelineJob(
                id=int(item["id"]),
                name=str(item.get("name") or ""),
                report_types=tuple(
                    str(a["file_type"]) for a in item.get("artifacts") or () if a.get("file_type")
                ),
            )
            for item in items
        ]

    async def download_job_report(
        self, project_id: int, job_id: int, report_type: str, max_bytes: int = MAX_REPORT_BYTES
    ) -> bytes | None:
        """One report artifact of a job (``file_type``, GitLab 19.4+); None when it is gone (expired).

        GitLab may answer with a redirect to object storage: it is followed **without** the token, which must
        never reach another host. More than ``max_bytes`` raises ``ReportTooLarge``."""
        self._check_project(project_id)
        url = self._api + f"/projects/{project_id}/jobs/{job_id}/artifacts"
        api = httpx.URL(self._api)
        headers: dict[str, str] = {"PRIVATE-TOKEN": self._token.reveal()}
        params: dict[str, str] | None = {"file_type": report_type}
        for attempt in range(1, MAX_ATTEMPTS + 2):
            try:
                async with self._http.stream("GET", url, params=params, headers=headers) as response:
                    if response.is_redirect and "location" in response.headers and attempt <= MAX_ATTEMPTS:
                        target = response.url.join(response.headers["location"])
                        if (target.scheme, target.host, target.port) != (api.scheme, api.host, api.port):
                            headers = {}  # another host (object storage): never the token
                        url, params = str(target), None
                        continue
                    if response.status_code == 404:
                        return None
                    if response.status_code >= 400:
                        raise GitLabError(_kind(response.status_code), status=response.status_code)
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > max_bytes:
                            raise ReportTooLarge(max_bytes)
                    return bytes(body)
            except httpx.HTTPError:
                raise GitLabError(GitLabErrorKind.UNAVAILABLE) from None
        raise GitLabError(GitLabErrorKind.INVALID)  # redirected again and again

    # ── Tier 3 (design §5.9, §4.12) ─────────────────────────────────────────────

    async def token_info(self, token: SecretValue) -> TokenInfo | None:
        """What GitLab says about a person's OAuth token; None when GitLab does not take it (unknown, expired,
        revoked, or a personal access token: ``401``). Asked with that token itself, never the bot's."""
        try:
            response = await self._send("GET", "/oauth/token/info", token=token, bearer=True, api=False)
        except GitLabError as error:
            if error.status == 401:
                return None
            raise
        data = response.json()
        expires = data.get("expires_in_seconds")
        return TokenInfo(
            user_id=int(data["resource_owner_id"]),
            application_uid=str((data.get("application") or {}).get("uid") or ""),
            scopes=tuple(str(scope) for scope in data.get("scopes") or ()),
            expires_in_seconds=int(expires) if expires is not None else None,
        )

    async def get_project(self, project_id: int) -> ProjectInfo:
        """The project's path, clone addresses and default branch."""
        self._check_project(project_id)
        data = (await self._send("GET", f"/projects/{project_id}")).json()
        return ProjectInfo(
            id=int(data["id"]),
            path=str(data["path_with_namespace"]),
            http_url=str(data.get("http_url_to_repo") or ""),
            ssh_url=str(data.get("ssh_url_to_repo") or ""),
            default_branch=str(data.get("default_branch") or ""),
        )
