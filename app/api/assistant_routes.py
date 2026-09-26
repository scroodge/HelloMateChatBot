"""Mini App API for the personal assistant: tasks, settings, pause and the action log (WI-3.6).

Every endpoint is owner-only and scoped to the caller. Unlike the older admin router, an empty
``admin_user_ids`` does **not** open these routes to any authenticated Telegram user: task data
is personal, so the caller must be listed explicitly. Settings are limited to a whitelist and
validated by type; the generic ``PUT /admin/settings/{key}`` is never used for assistant state.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel

from app.api.auth import validate_init_data
from app.database.repositories.assistant_action_log import AssistantActionLogRepository
from app.database.util import utc_iso
from app.models.assistant_task import AssistantTask
from app.services.assistant_pause_service import AssistantPauseService
from app.services.assistant_settings import DEFAULTS, AssistantSettings, parse_hhmm
from app.services.assistant_task_service import AssistantTaskService, TaskError
from app.services.assistant_time_grammar import local_to_utc
from app.services.settings_service import SettingsService

MAX_ACTIVITY_PAGE = 200

# key -> (type, minimum, maximum). Only these keys can be written through the API.
SETTING_SPECS: dict[str, tuple[str, int, int]] = {
    "assistant_heartbeat_enabled": ("bool", 0, 1),
    "assistant_task_triggers_enabled": ("bool", 0, 1),
    "assistant_task_extraction_enabled": ("bool", 0, 1),
    "assistant_quiet_hours": ("range", 0, 0),
    "assistant_quiet_hours_allow_due": ("bool", 0, 1),
    "assistant_followup_interval_min": ("int", 1, 1440),
    "assistant_followup_max_attempts": ("int", 1, 10),
    "assistant_daily_notification_cap": ("int", 1, 200),
    "assistant_backoff_factor": ("int", 1, 5),
    "assistant_pause_after_ignored": ("int", 1, 10),
    "assistant_default_time": ("time", 0, 0),
    "assistant_digest_time": ("time", 0, 0),
}


class TaskCreate(BaseModel):
    title: str
    due_local: str | None = None  # "YYYY-MM-DDTHH:MM" in the owner's zone (a datetime-local input)
    recurrence: str | None = None


class TaskUpdate(BaseModel):
    title: str | None = None
    due_local: str | None = None


class SnoozeBody(BaseModel):
    minutes: int


class ValueBody(BaseModel):
    value: str


def validate_setting(key: str, raw: str) -> str:
    """Return the normalized value for a whitelisted key, or raise ``ValueError``."""

    kind, low, high = SETTING_SPECS[key]
    value = raw.strip()
    if kind == "bool":
        if value not in ("0", "1"):
            raise ValueError("Ожидается 0 или 1.")
        return value
    if kind == "int":
        if not value.isdigit() or not low <= int(value) <= high:
            raise ValueError(f"Ожидается число от {low} до {high}.")
        return str(int(value))
    if kind == "time":
        try:
            return f"{parse_hhmm(value):%H:%M}"
        except ValueError:
            raise ValueError("Ожидается время ЧЧ:ММ.") from None
    if not value:  # a range: empty switches quiet hours off
        return ""
    try:
        start, end = value.split("-")
        return f"{parse_hhmm(start):%H:%M}-{parse_hhmm(end):%H:%M}"
    except ValueError:
        raise ValueError("Ожидается ЧЧ:ММ-ЧЧ:ММ или пустое значение.") from None


def create_assistant_router(
    *,
    bot_token: str,
    admin_user_ids: set[int],
    tasks: AssistantTaskService,
    pause: AssistantPauseService,
    settings: AssistantSettings,
    settings_service: SettingsService,
    action_log: AssistantActionLogRepository,
    mini_app_dev: bool = False,
    dev_user_id: int | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/admin/assistant", tags=["assistant"])

    def owner_id_dependency(x_telegram_init_data: str | None = Header(default=None)) -> int:
        parsed = validate_init_data(x_telegram_init_data or "", bot_token)
        if parsed is not None and "user_id" in parsed:
            caller_id = int(parsed["user_id"])
        elif mini_app_dev and dev_user_id is not None:
            caller_id = dev_user_id
        else:
            raise HTTPException(status_code=401, detail="Invalid Telegram init data")
        if caller_id not in admin_user_ids:  # strict: an empty set admits nobody
            raise HTTPException(status_code=403, detail="Owner access required")
        return caller_id

    Owner = Depends(owner_id_dependency)

    def task_json(task: AssistantTask, zone: ZoneInfo) -> dict[str, Any]:
        def local_text(moment: datetime | None) -> str | None:
            return moment.astimezone(zone).strftime("%Y-%m-%dT%H:%M") if moment else None

        return {
            "id": task.id,
            "title": task.title,
            "notes": task.notes,
            "status": task.status,
            "source": task.source,
            "recurrence": task.recurrence,
            "due_at": utc_iso(task.due_at) if task.due_at else None,
            "due_local": local_text(task.due_at),
            "next_check_local": local_text(task.next_check_at),
            "attempts": task.attempts,
            "max_attempts": tasks.effective_max_attempts(task),
            "gave_up": task.gave_up_at is not None,
            "overdue": bool(
                task.status == "open" and task.due_at and task.due_at < tasks.clock.now()
            ),
        }

    def parse_due_local(owner_id: int, raw: str) -> datetime:
        zone = tasks.owner_zone(owner_id)
        try:
            naive = datetime.fromisoformat(raw)
        except ValueError:
            raise HTTPException(status_code=422, detail="Некорректная дата и время.") from None
        if naive.tzinfo is not None:
            raise HTTPException(status_code=422, detail="Время указывается по часам владельца.")
        due = local_to_utc(naive.date(), naive.time(), zone)
        if due <= tasks.clock.now():
            raise HTTPException(status_code=422, detail="Это время уже прошло.")
        return due

    def owned(owner_id: int, task_id: int) -> AssistantTask:
        task = tasks.get(owner_id, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Задача не найдена.")
        return task

    def changed(owner_id: int, task_id: int, ok: bool) -> dict[str, Any]:
        if not ok:
            raise HTTPException(status_code=409, detail="Уже изменено.")
        return {"ok": True, "task": task_json(owned(owner_id, task_id), tasks.owner_zone(owner_id))}

    # -- tasks ---------------------------------------------------------------------------

    @router.get("/tasks")
    async def list_tasks(scope: str = "open", caller_id: int = Owner) -> dict[str, Any]:
        """``scope``: open (default), today, overdue or all (includes done and dropped)."""

        zone = tasks.owner_zone(caller_id)
        listed = tasks.list_tasks(caller_id, include_closed=(scope == "all"))
        now = tasks.clock.now()
        if scope == "today":
            today = now.astimezone(zone).date()
            listed = [t for t in listed if t.due_at and t.due_at.astimezone(zone).date() == today]
        elif scope == "overdue":
            listed = [t for t in listed if t.due_at and t.due_at < now]
        return {"tasks": [task_json(t, zone) for t in listed], "timezone": zone.key}

    @router.post("/tasks", status_code=201)
    async def create_task(body: TaskCreate, caller_id: int = Owner) -> dict[str, Any]:
        due = parse_due_local(caller_id, body.due_local) if body.due_local else None
        try:
            task = tasks.create(caller_id, body.title, due, False, body.recurrence, "miniapp")
        except TaskError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return {"ok": True, "task": task_json(task, tasks.owner_zone(caller_id))}

    @router.put("/tasks/{task_id}")
    async def update_task(task_id: int, body: TaskUpdate, caller_id: int = Owner) -> dict[str, Any]:
        owned(caller_id, task_id)
        due = parse_due_local(caller_id, body.due_local) if body.due_local else None
        try:
            ok = tasks.update(caller_id, task_id, title=body.title, due_utc=due)
        except TaskError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return changed(caller_id, task_id, ok)

    @router.post("/tasks/{task_id}/complete")
    async def complete_task(task_id: int, caller_id: int = Owner) -> dict[str, Any]:
        owned(caller_id, task_id)
        return changed(caller_id, task_id, tasks.complete(caller_id, task_id))

    @router.post("/tasks/{task_id}/snooze")
    async def snooze_task(task_id: int, body: SnoozeBody, caller_id: int = Owner) -> dict[str, Any]:
        owned(caller_id, task_id)
        if not 1 <= body.minutes <= 60 * 24 * 30:
            raise HTTPException(status_code=422, detail="От 1 минуты до 30 дней.")
        return changed(caller_id, task_id, tasks.snooze(caller_id, task_id, body.minutes))

    @router.post("/tasks/{task_id}/tomorrow")
    async def tomorrow_task(task_id: int, caller_id: int = Owner) -> dict[str, Any]:
        owned(caller_id, task_id)
        return changed(caller_id, task_id, tasks.postpone_to_tomorrow(caller_id, task_id))

    @router.post("/tasks/{task_id}/drop")
    async def drop_task(task_id: int, caller_id: int = Owner) -> dict[str, Any]:
        owned(caller_id, task_id)
        return changed(caller_id, task_id, tasks.drop(caller_id, task_id))

    # -- settings and pause --------------------------------------------------------------

    @router.get("/settings")
    async def get_settings(caller_id: int = Owner) -> dict[str, Any]:
        paused_until = pause.paused_until(caller_id)
        return {
            "settings": {
                key: {
                    "value": settings.get_str(key, caller_id),
                    "default": DEFAULTS[key],
                    "type": kind,
                }
                for key, (kind, _low, _high) in SETTING_SPECS.items()
            },
            "status": {
                "paused_until": utc_iso(paused_until) if paused_until else None,
                "auto_paused": pause.auto_paused(caller_id),
                "blocked": settings.get_bool("assistant_blocked", caller_id),
                "ignored_streak": settings.get_int("assistant_ignored_streak", caller_id),
                "last_tick": settings_service.get_bot_setting("assistant_heartbeat_last_tick", ""),
                "timezone": tasks.owner_zone(caller_id).key,
            },
        }

    @router.put("/settings/{key}")
    async def put_setting(key: str, body: ValueBody, caller_id: int = Owner) -> dict[str, str]:
        if key not in SETTING_SPECS:
            raise HTTPException(status_code=404, detail="Неизвестная настройка.")
        try:
            value = validate_setting(key, body.value)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        settings.set(key, caller_id, value)
        return {"key": key, "value": value}

    @router.post("/pause")
    async def pause_reminders(body: ValueBody, caller_id: int = Owner) -> dict[str, Any]:
        until = pause.pause(caller_id, body.value)
        if until is None:
            raise HTTPException(
                status_code=422, detail="Пример: 30m, 2h, 1d или until 22:00 (не больше 30 дней)."
            )
        return {"ok": True, "paused_until": utc_iso(until)}

    @router.post("/resume")
    async def resume_reminders(caller_id: int = Owner) -> dict[str, bool]:
        pause.resume(caller_id)
        return {"ok": True}

    # -- action log ----------------------------------------------------------------------

    @router.get("/activity")
    async def get_activity(
        limit: int = Query(50, ge=1, le=MAX_ACTIVITY_PAGE),
        offset: int = Query(0, ge=0),
        caller_id: int = Owner,
    ) -> dict[str, Any]:
        entries = action_log.list_for_owner(caller_id, limit=limit + 1, offset=offset)
        titles: dict[int, str | None] = {}
        items = []
        for entry in entries[:limit]:
            if entry.task_id is not None and entry.task_id not in titles:
                task = tasks.get(caller_id, entry.task_id)
                titles[entry.task_id] = task.title if task else None
            items.append(
                {
                    "id": entry.id,
                    "created_at": utc_iso(entry.created_at),
                    "action": entry.action_type,
                    "outcome": entry.outcome,
                    "task_id": entry.task_id,
                    "task_title": titles.get(entry.task_id) if entry.task_id else None,
                    "payload": entry.payload,
                    "error": entry.error,
                }
            )
        return {"items": items, "has_more": len(entries) > limit}

    return router
