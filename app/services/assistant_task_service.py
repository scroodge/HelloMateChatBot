"""Owner task lifecycle for the personal assistant (no sending, no scheduling loop).

``TaskService`` owns the state transitions of docs/assistant/ARCHITECTURE.md section 5.2 that
belong to the service: create, edit, done, snooze, drop and recurring roll-forward. The
heartbeat executor (WI-3.4) owns leases and sends. Every change is one conditional UPDATE, so
a button pressed during a send is never overwritten by a stale write.

Times: callers pass aware datetimes; storage is UTC text. Local wall-clock arithmetic (the next
occurrence, the default time of a date-only task) is done with ``zoneinfo`` in the owner's zone
and never by adding a ``timedelta`` to an aware local datetime.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.database.repositories.assistant_task_runs import AssistantTaskRunsRepository
from app.database.repositories.assistant_tasks import AssistantTasksRepository
from app.models.assistant_task import TASK_SOURCES, AssistantTask
from app.models.assistant_task_run import AssistantTaskRun
from app.services.assistant_settings import AssistantSettings, Clock, SystemClock
from app.services.assistant_time_grammar import local_to_utc

if TYPE_CHECKING:
    from app.services.profile_service import ProfileService

logger = logging.getLogger(__name__)

MAX_TITLE_CHARS = 200
WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")

# Fields cleared whenever a task is rescheduled by the owner (edit, snooze, recurring done).
_RESET = {
    "attempts": 0,
    "failure_count": 0,
    "gave_up_at": None,
    "lease_until": None,
    "lease_token": None,
}


class TaskError(ValueError):
    """A user-correctable problem (bad title, bad recurrence). The message is shown as is."""


class _TimezoneSource(Protocol):
    default_timezone: str

    def effective_timezone(self, user_id: int) -> str: ...


def normalize_recurrence(value: str | None) -> str | None:
    """Return the canonical recurrence (``daily``, ``weekdays``, ``weekly:MON``) or ``None``."""

    if value is None or not value.strip():
        return None
    text = value.strip().lower()
    if text in ("daily", "weekdays"):
        return text
    if text.startswith("weekly:") and text[7:].upper() in WEEKDAYS:
        return f"weekly:{text[7:].upper()}"
    raise TaskError("Повтор: daily, weekdays или weekly:MON…SUN.")


def next_occurrence(recurrence: str, after: datetime, at: time, zone: ZoneInfo) -> datetime:
    """Return the first occurrence strictly after ``after`` at local time ``at``, as UTC."""

    rule = normalize_recurrence(recurrence)
    if rule is None:
        raise TaskError("Нет правила повтора.")
    day = after.astimezone(zone).date()
    for _ in range(370):
        if rule == "daily":
            fits = True
        elif rule == "weekdays":
            fits = day.weekday() < 5
        else:
            fits = day.weekday() == WEEKDAYS.index(rule[7:])
        candidate = local_to_utc(day, at, zone)
        if fits and candidate > after:
            return candidate
        day += timedelta(days=1)
    raise TaskError("Не удалось найти следующее время повтора.")


class AssistantTaskService:
    def __init__(
        self,
        *,
        repository: AssistantTasksRepository,
        settings: AssistantSettings,
        profile_service: ProfileService | _TimezoneSource,
        clock: Clock | None = None,
        runs: AssistantTaskRunsRepository | None = None,
    ) -> None:
        self.repository = repository
        self.settings = settings
        self.profile_service = profile_service
        self.clock = clock or SystemClock()
        self.runs = runs
        self._warned_zones: set[str] = set()

    # ------------------------------------------------------------------
    # Time helpers
    # ------------------------------------------------------------------

    def owner_zone(self, owner_id: int) -> ZoneInfo:
        """Owner's zone; an invalid stored value falls back to the default (logged once)."""

        name = self.profile_service.effective_timezone(owner_id)
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            if name not in self._warned_zones:
                self._warned_zones.add(name)
                logger.warning("Invalid timezone %r for an assistant owner; using default", name)
            return ZoneInfo(self.profile_service.default_timezone)

    def effective_max_attempts(self, task: AssistantTask) -> int:
        if task.max_attempts is not None:
            return max(1, task.max_attempts)
        return max(
            1,
            self.settings.get_int("assistant_followup_max_attempts", task.owner_id, minimum=1),
        )

    # ------------------------------------------------------------------
    # Create and read
    # ------------------------------------------------------------------

    def create(
        self,
        owner_id: int,
        title: str,
        due_utc: datetime | None,
        date_only: bool,
        recurrence: str | None,
        source: str,
        *,
        notes: str | None = None,
        profile_id: int | None = None,
        origin_ref: str | None = None,
        max_attempts: int | None = None,
    ) -> AssistantTask:
        """Create an open task.

        ``due_utc`` must be aware. With ``date_only`` only its owner-local date counts and
        the time becomes ``assistant_default_time``. An untimed task (``due_utc=None``) is
        never pushed; a recurring task needs a due time.
        """

        title = title.strip()
        if not title:
            raise TaskError("Название задачи не может быть пустым.")
        if len(title) > MAX_TITLE_CHARS:
            raise TaskError(f"Название длиннее {MAX_TITLE_CHARS} символов, сократите его.")
        if source not in TASK_SOURCES:
            raise TaskError(f"Неизвестный источник задачи: {source}")
        if max_attempts is not None and max_attempts < 1:
            raise TaskError("max_attempts должен быть не меньше 1.")
        rule = normalize_recurrence(recurrence)
        if rule and due_utc is None:
            raise TaskError("Для повторяющейся задачи нужно время.")
        if due_utc is not None:
            if due_utc.tzinfo is None:
                raise TaskError("Время задачи должно быть с часовым поясом.")
            if date_only:
                zone = self.owner_zone(owner_id)
                default_time = self.settings.get_time("assistant_default_time", owner_id)
                due_utc = local_to_utc(due_utc.astimezone(zone).date(), default_time, zone)
            else:
                due_utc = due_utc.astimezone(UTC).replace(microsecond=0)

        now = self.clock.now()
        task_id = self.repository.insert(
            {
                "owner_id": owner_id,
                "profile_id": profile_id,
                "title": title,
                "notes": notes,
                "origin_ref": origin_ref,
                "due_at": due_utc,
                "recurrence": rule,
                "status": "open",
                "next_check_at": due_utc,
                "max_attempts": max_attempts,
                "source": source,
            },
            now=now,
        )
        task = self.repository.get(task_id)
        assert task is not None
        return task

    def get(self, owner_id: int, task_id: int) -> AssistantTask | None:
        """Return the task only if it belongs to ``owner_id`` (owner isolation)."""

        task = self.repository.get(task_id)
        return task if task is not None and task.owner_id == owner_id else None

    def list_tasks(self, owner_id: int, *, include_closed: bool = False) -> list[AssistantTask]:
        statuses = None if include_closed else ("open",)
        return self.repository.list_for_owner(owner_id, statuses=statuses)

    def run_history(
        self, owner_id: int, task_id: int
    ) -> tuple[dict[str, int], list[AssistantTaskRun]]:
        """WI-3.12: (done/missed counts, most recent runs) for a recurring task's series."""

        if self.runs is None:
            return {"done": 0, "missed": 0}, []
        stats = self.runs.stats_for_task(owner_id, task_id)
        recent = self.runs.list_for_task(owner_id, task_id, limit=10)
        return stats, recent

    # ------------------------------------------------------------------
    # Transitions. Each returns True when a row changed, False for "already changed".
    # ------------------------------------------------------------------

    def _apply(self, owner_id: int, task_id: int, values: dict) -> bool:
        task = self.get(owner_id, task_id)
        if task is None or task.status != "open":
            return False
        changed = self.repository.update_where(
            task_id,
            {"status": "open", "owner_id": owner_id},
            {**values, "lease_until": None, "lease_token": None},
            now=self.clock.now(),
        )
        return changed == 1

    def update(
        self,
        owner_id: int,
        task_id: int,
        *,
        title: str | None = None,
        due_utc: datetime | None = None,
    ) -> bool:
        """Edit an open task. A new ``due_utc`` reschedules it and restarts follow-ups."""

        values: dict = {}
        if title is not None:
            title = title.strip()
            if not title or len(title) > MAX_TITLE_CHARS:
                raise TaskError(f"Название: от 1 до {MAX_TITLE_CHARS} символов.")
            values["title"] = title
        if due_utc is not None:
            if due_utc.tzinfo is None:
                raise TaskError("Время задачи должно быть с часовым поясом.")
            due = due_utc.astimezone(UTC).replace(microsecond=0)
            values.update({"due_at": due, "next_check_at": due, **_RESET})
        return bool(values) and self._apply(owner_id, task_id, values)

    def complete(self, owner_id: int, task_id: int) -> bool:
        """Done. A recurring task rolls to its next occurrence instead of closing."""

        task = self.get(owner_id, task_id)
        if task is None or task.status != "open":
            return False
        now = self.clock.now()
        if task.recurrence and task.due_at is not None:
            zone = self.owner_zone(owner_id)
            at = task.due_at.astimezone(zone).timetz().replace(tzinfo=None)
            following = next_occurrence(task.recurrence, max(now, task.due_at), at, zone)
            changed = self._apply(
                owner_id,
                task_id,
                {"due_at": following, "next_check_at": following, **_RESET},
            )
            if changed and self.runs is not None:
                self.runs.add(
                    task_id=task_id,
                    owner_id=owner_id,
                    due_at=task.due_at,
                    status="done",
                    completed_at=now,
                )
            return changed
        return self._apply(
            owner_id,
            task_id,
            {"status": "done", "completed_at": now, "next_check_at": None},
        )

    def snooze(self, owner_id: int, task_id: int, minutes: int) -> bool:
        if minutes < 1:
            raise TaskError("Отложить можно минимум на 1 минуту.")
        resume = (self.clock.now() + timedelta(minutes=minutes)).replace(microsecond=0)
        return self._apply(owner_id, task_id, {"next_check_at": resume, **_RESET})

    def postpone_to_tomorrow(self, owner_id: int, task_id: int) -> bool:
        """The digest's "Tomorrow" button: next check at tomorrow's default time, attempts reset."""

        zone = self.owner_zone(owner_id)
        tomorrow = self.clock.now().astimezone(zone).date() + timedelta(days=1)
        at = self.settings.get_time("assistant_default_time", owner_id)
        return self._apply(
            owner_id,
            task_id,
            {"next_check_at": local_to_utc(tomorrow, at, zone), **_RESET},
        )

    def drop(self, owner_id: int, task_id: int) -> bool:
        return self._apply(owner_id, task_id, {"status": "dropped", "next_check_at": None})

    def reopen(self, owner_id: int, task_id: int) -> bool:
        """Undo a done or dropped task (a stray tap, or "верни статус как нужно выполнить").

        Back to "open" with the original due time (so an overdue one is due again right away,
        matching how a freshly created overdue task behaves); attempts, the give-up mark and any
        lease are cleared, same as every other transition.
        """

        task = self.get(owner_id, task_id)
        if task is None or task.status not in ("done", "dropped"):
            return False
        changed = self.repository.update_where(
            task_id,
            {"status": task.status, "owner_id": owner_id},
            {
                "status": "open",
                "next_check_at": task.due_at,
                "completed_at": None,
                **_RESET,
            },
            now=self.clock.now(),
        )
        return changed == 1
