"""Task capture dialog: parse, ask, confirm (docs/assistant/ARCHITECTURE.md section 5.1).

Nothing is stored until the owner confirms. A parse becomes a draft; anything the grammar
cannot resolve becomes a question ("ask") instead of a guess. Drafts and the pending question
live in memory: a restart expires them and the owner is told to send the text again.

Limits: a draft lives 10 minutes (at most 20 per owner); a pending input lives 5 minutes.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

from app.models.assistant_task import AssistantTask
from app.services.assistant_settings import AssistantSettings, Clock, SystemClock
from app.services.assistant_task_service import MAX_TITLE_CHARS, AssistantTaskService, TaskError
from app.services.assistant_time_grammar import (
    ASK_PAST,
    ASK_TITLE,
    ASK_WHEN,
    TimeParse,
    format_local,
    format_recurrence,
    local_to_utc,
    parse_task_text,
    prepare_answer,
)

DRAFT_TTL = timedelta(minutes=10)
PENDING_TTL = timedelta(minutes=5)
MAX_DRAFTS_PER_OWNER = 20

PendingKind = Literal["ask_when", "ask_title", "edit_draft"]
ViewKind = Literal["confirm", "ask_when", "ask_title", "expired", "nothing_pending"]

# Extra ask reason that does not come from the grammar.
ASK_TITLE_TOO_LONG = "title_too_long"


@dataclass(frozen=True, slots=True)
class TaskDraft:
    draft_id: str
    owner_id: int
    title: str
    due: datetime | None  # aware UTC; None until the owner gives a time or chooses "no due date"
    source: str
    untimed: bool
    expires_at: datetime
    recurrence: str | None = None  # daily | weekdays | weekly:MON


@dataclass(frozen=True, slots=True)
class PendingInput:
    owner_id: int
    kind: PendingKind
    draft_id: str
    reason: str | None
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class CaptureView:
    """What the handler should show next."""

    kind: ViewKind
    draft: TaskDraft | None = None
    reason: str | None = None  # why we ask (an ``ASK_*`` value from the grammar)
    rolled_to_tomorrow: bool = False


class TaskCaptureStore:
    """In-memory drafts and pending inputs, keyed by owner."""

    def __init__(self, clock: Clock | None = None) -> None:
        self.clock = clock or SystemClock()
        self._drafts: dict[int, dict[str, TaskDraft]] = {}
        self._pending: dict[int, PendingInput] = {}

    def add_draft(
        self,
        owner_id: int,
        title: str,
        due: datetime | None,
        source: str,
        *,
        untimed: bool = False,
        recurrence: str | None = None,
    ) -> TaskDraft:
        drafts = self._live_drafts(owner_id)
        while len(drafts) >= MAX_DRAFTS_PER_OWNER:
            oldest = min(drafts.values(), key=lambda draft: draft.expires_at)
            drafts.pop(oldest.draft_id)
        draft = TaskDraft(
            draft_id=secrets.token_hex(4),
            owner_id=owner_id,
            title=title,
            due=due,
            source=source,
            untimed=untimed,
            expires_at=self.clock.now() + DRAFT_TTL,
            recurrence=recurrence,
        )
        drafts[draft.draft_id] = draft
        return draft

    def get_draft(self, owner_id: int, draft_id: str) -> TaskDraft | None:
        return self._live_drafts(owner_id).get(draft_id)

    def replace_draft(self, draft: TaskDraft, **changes: object) -> TaskDraft:
        updated = replace(draft, expires_at=self.clock.now() + DRAFT_TTL, **changes)
        self._drafts.setdefault(draft.owner_id, {})[draft.draft_id] = updated
        return updated

    def discard_draft(self, owner_id: int, draft_id: str) -> None:
        self._drafts.get(owner_id, {}).pop(draft_id, None)

    def set_pending(
        self, owner_id: int, kind: PendingKind, draft_id: str, reason: str | None = None
    ) -> PendingInput:
        pending = PendingInput(owner_id, kind, draft_id, reason, self.clock.now() + PENDING_TTL)
        self._pending[owner_id] = pending
        return pending

    def get_pending(self, owner_id: int) -> PendingInput | None:
        pending = self._pending.get(owner_id)
        if pending is not None and pending.expires_at <= self.clock.now():
            del self._pending[owner_id]
            return None
        return pending

    def clear_pending(self, owner_id: int) -> None:
        self._pending.pop(owner_id, None)

    def purge_expired(self, owner_id: int) -> int:
        """Drop expired drafts and an expired question for one owner. Returns how many."""

        now = self.clock.now()
        drafts = self._drafts.get(owner_id, {})
        expired = [key for key, draft in drafts.items() if draft.expires_at <= now]
        for key in expired:
            del drafts[key]
        pending = self._pending.get(owner_id)
        if pending is not None and pending.expires_at <= now:
            del self._pending[owner_id]
            expired.append("pending")
        return len(expired)

    def _live_drafts(self, owner_id: int) -> dict[str, TaskDraft]:
        now = self.clock.now()
        drafts = self._drafts.setdefault(owner_id, {})
        for draft_id in [key for key, draft in drafts.items() if draft.expires_at <= now]:
            del drafts[draft_id]
        return drafts


class AssistantTaskCapture:
    """The capture dialog for one bot. Handlers stay thin and only render :class:`CaptureView`."""

    def __init__(
        self,
        *,
        store: TaskCaptureStore,
        tasks: AssistantTaskService,
        settings: AssistantSettings,
    ) -> None:
        self.store = store
        self.tasks = tasks
        self.settings = settings

    # -- entry points --------------------------------------------------------------------

    def start(self, owner_id: int, text: str, source: str) -> CaptureView:
        """Parse a new task phrase (``/task add`` or a trigger phrase)."""

        result = self._parse(owner_id, text)
        if result.status == "ok":
            draft = self.store.add_draft(
                owner_id, result.title, result.due, source, recurrence=result.recurrence
            )
            return self._advance(draft, None, result.rolled_to_tomorrow)
        if result.ask == ASK_TITLE:
            draft = self.store.add_draft(
                owner_id, "", result.due, source, recurrence=result.recurrence
            )
            return self._advance(draft, None, result.rolled_to_tomorrow)
        draft = self.store.add_draft(owner_id, result.title, None, source)
        return self._advance(draft, result.ask or ASK_WHEN, False)

    def reply(self, owner_id: int, text: str) -> CaptureView:
        """Consume the owner's next message when a question is pending."""

        pending = self.store.get_pending(owner_id)
        if pending is None:
            return CaptureView("nothing_pending")
        draft = self.store.get_draft(owner_id, pending.draft_id)
        if draft is None:
            self.store.clear_pending(owner_id)
            return CaptureView("expired")

        text = text.strip()
        if pending.kind == "ask_title":
            if not text or len(text) > MAX_TITLE_CHARS:
                return self._ask(draft, "ask_title", ASK_TITLE_TOO_LONG)
            return self._advance(self.store.replace_draft(draft, title=text), None, False)

        answer = prepare_answer(text)  # "нет, 12" -> "в 12"
        result = self._parse(owner_id, answer)
        if result.due is None:
            if pending.kind == "edit_draft":
                # "Изменить" with no time in the text: the text is a new title, the time stays.
                if not answer or len(answer) > MAX_TITLE_CHARS:
                    return self._ask(draft, "edit_draft", ASK_TITLE_TOO_LONG)
                return self._advance(self.store.replace_draft(draft, title=answer), None, False)
            return self._ask(draft, "ask_when", result.ask or ASK_WHEN)

        due, rolled = result.due, result.rolled_to_tomorrow
        if draft.due is not None and result.local_time is not None and not result.date_given:
            # A bare time ("в 12:00") changes the time and keeps the draft's day.
            zone = self.tasks.owner_zone(owner_id)
            due = local_to_utc(draft.due.astimezone(zone).date(), result.local_time, zone)
            rolled = False
            if due <= self.tasks.clock.now():
                return self._ask(draft, pending.kind, ASK_PAST)
        title = result.title or draft.title
        # A phrase that names a day or a series replaces the recurrence ("завтра в 10" makes a
        # one-off task); a bare time keeps what the draft had.
        recurrence = (
            result.recurrence if (result.date_given or result.recurrence) else draft.recurrence
        )
        updated = self.store.replace_draft(
            draft, title=title, due=due, untimed=False, recurrence=recurrence
        )
        return self._advance(updated, None, rolled)

    def edit(self, owner_id: int, draft_id: str) -> CaptureView:
        draft = self.store.get_draft(owner_id, draft_id)
        if draft is None:
            return CaptureView("expired")
        return self._ask(draft, "edit_draft", None)

    def no_due(self, owner_id: int, draft_id: str) -> CaptureView:
        """The "Без срока" button: keep the task without a time."""

        draft = self.store.get_draft(owner_id, draft_id)
        if draft is None:
            return CaptureView("expired")
        return self._advance(self.store.replace_draft(draft, due=None, untimed=True), None, False)

    def confirm(self, owner_id: int, draft_id: str) -> AssistantTask | None:
        """Create the task from a draft. ``None`` when the draft expired or is incomplete."""

        draft = self.store.get_draft(owner_id, draft_id)
        if draft is None or not draft.title or (draft.due is None and not draft.untimed):
            return None
        try:
            task = self.tasks.create(
                owner_id, draft.title, draft.due, False, draft.recurrence, draft.source
            )
        except TaskError:
            return None
        self.store.discard_draft(owner_id, draft_id)
        pending = self.store.get_pending(owner_id)
        if pending is not None and pending.draft_id == draft_id:
            self.store.clear_pending(owner_id)
        return task

    def cancel(self, owner_id: int, draft_id: str | None = None) -> bool:
        """Drop one draft, or (no id) the pending question and its draft. True if anything went."""

        pending = self.store.get_pending(owner_id)
        target = draft_id or (pending.draft_id if pending else None)
        had_something = pending is not None or (
            target is not None and self.store.get_draft(owner_id, target) is not None
        )
        if target is not None:
            self.store.discard_draft(owner_id, target)
        if pending is not None and (draft_id is None or pending.draft_id == draft_id):
            self.store.clear_pending(owner_id)
        return had_something

    def has_pending(self, owner_id: int) -> bool:
        return self.store.get_pending(owner_id) is not None

    @staticmethod
    def format_recurrence(rule: str, lang: str) -> str:
        return format_recurrence(rule, lang)

    def format_due(self, owner_id: int, due: datetime, lang: str) -> str:
        zone = self.tasks.owner_zone(owner_id)
        return format_local(due, zone, lang, self.tasks.clock.now())

    def parse_when(self, owner_id: int, text: str) -> TimeParse:
        """Parse a time expression for ``/task edit`` (no draft, no dialog)."""

        return self._parse(owner_id, text)

    # -- internals -----------------------------------------------------------------------

    def _parse(self, owner_id: int, text: str) -> TimeParse:
        default_time = self.settings.get_time("assistant_default_time", owner_id)
        return parse_task_text(
            text, self.tasks.clock.now(), self.tasks.owner_zone(owner_id), default_time
        )

    def _ask(self, draft: TaskDraft, kind: PendingKind, reason: str | None) -> CaptureView:
        self.store.set_pending(draft.owner_id, kind, draft.draft_id, reason)
        view_kind: ViewKind = "ask_title" if kind == "ask_title" else "ask_when"
        return CaptureView(view_kind, draft, reason)

    def _advance(self, draft: TaskDraft, reason: str | None, rolled: bool) -> CaptureView:
        """Ask for what is missing (title first, then time), or show the confirmation."""

        if not draft.title:
            return self._ask(draft, "ask_title", reason)
        if draft.due is None and not draft.untimed:
            return self._ask(draft, "ask_when", reason or ASK_WHEN)
        self.store.clear_pending(draft.owner_id)
        return CaptureView("confirm", draft, None, rolled)
