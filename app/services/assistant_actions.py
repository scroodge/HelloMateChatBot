"""Action model and executor for the assistant heartbeat (WI-3.4).

Implements the state machine of docs/assistant/ARCHITECTURE.md section 5.2; its table is the
acceptance specification. The decider chooses *what* to send; this module owns *whether and
how*: pauses, blocked owners, quiet hours, the daily cap, leases with a token, the send with a
timeout, token-conditional confirmation, failure classification and the action log.

Delivery is at-least-once: lease, send, confirm. A failed send never consumes an attempt. A
rare duplicate (a crash between send and confirmation) is acceptable; a lost reminder is not.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy.exc import OperationalError
from telegram.error import BadRequest, Forbidden, RetryAfter

from app.database.repositories.assistant_action_log import AssistantActionLogRepository
from app.database.util import parse_utc_iso, utc_iso
from app.i18n import translate
from app.models.assistant_task import AssistantTask
from app.services.assistant_settings import AssistantSettings, Clock, SystemClock
from app.services.assistant_task_service import AssistantTaskService, next_occurrence
from app.services.assistant_time_grammar import format_local, local_to_utc

logger = logging.getLogger(__name__)

NotifyKind = Literal["due", "followup", "last", "digest"]
Button = tuple[str, str]  # (label, callback_data)


@dataclass(frozen=True, slots=True)
class NotifyOwner:
    kind: NotifyKind
    task_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class UpdateTask:
    task_id: int
    change: Literal["roll_forward"]


@dataclass(frozen=True, slots=True)
class NoOp:
    reason: str = ""


Action = NotifyOwner | UpdateTask | NoOp


@dataclass(frozen=True, slots=True)
class TickContext:
    """Everything one owner's tick needs. ``tasks`` are already selected and admitted."""

    owner_id: int
    now: datetime
    run_id: str
    lang: str
    tasks: tuple[AssistantTask, ...]

    def task(self, task_id: int) -> AssistantTask:
        return next(task for task in self.tasks if task.id == task_id)


class Notifier(Protocol):
    async def send(self, owner_id: int, text: str, buttons: list[list[Button]]) -> None:
        """Send one message to the owner. Raises telegram errors on failure."""


def is_locked(exc: BaseException) -> bool:
    """True for SQLite's ``database is locked`` (any other database error is a real error)."""

    return isinstance(exc, OperationalError) and "locked" in str(exc).lower()


class ActionExecutor:
    LEASE = timedelta(seconds=120)
    SEND_TIMEOUT = 10.0  # shorter than the lease
    CONFIRM_RETRIES = 3
    CONFIRM_DELAY = 0.2
    NETWORK_BACKOFF = (30, 120, 600, 1800)  # seconds, by consecutive failure count
    BAD_REQUEST_LIMIT = 5
    BLOCKED_PROBE = timedelta(hours=6)
    DIGEST_SHOWN = 10
    SNOOZE_MINUTES = (15, 60, 180)

    def __init__(
        self,
        *,
        tasks: AssistantTaskService,
        action_log: AssistantActionLogRepository,
        notifier: Notifier,
        settings: AssistantSettings,
        clock: Clock | None = None,
        on_followup_sent: Callable[[int], Awaitable[None] | None] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        weather_service: Any | None = None,
    ) -> None:
        self.tasks = tasks
        self.repository = tasks.repository
        self.action_log = action_log
        self.notifier = notifier
        self.settings = settings
        self.clock = clock or SystemClock()
        self.on_followup_sent = on_followup_sent
        self._sleep = sleep
        self.weather_service = weather_service  # WI-3.13; None = no weather line in the digest

    # ------------------------------------------------------------------
    # Admission: pause, blocked, quiet hours, cap
    # ------------------------------------------------------------------

    def admit(
        self, owner_id: int, now: datetime, tasks: list[AssistantTask], run_id: str
    ) -> list[AssistantTask]:
        """Return the tasks that may be processed this tick; defer or skip the others.

        A paused owner is skipped with nothing leased and nothing logged. Quiet hours and the
        daily cap move ``next_check_at`` in one batch UPDATE (leased rows are skipped) and write
        one aggregated log row per owner and window.
        """

        if not tasks or self._paused(owner_id, now):
            return []
        zone = self.tasks.owner_zone(owner_id)

        if self.settings.get_bool("assistant_blocked", owner_id):
            last_probe = self.settings.get_str("assistant_last_probe", owner_id)
            if last_probe and now - parse_utc_iso(last_probe) < self.BLOCKED_PROBE:
                return []
            self.settings.set("assistant_last_probe", owner_id, utc_iso(now))
            tasks = tasks[:1]  # one probe message; any update from the owner clears the flag

        window_end = self._quiet_window_end(owner_id, now, zone)
        if window_end is not None:
            keep: list[AssistantTask] = []
            if self.settings.get_bool("assistant_quiet_hours_allow_due", owner_id):
                keep = [t for t in tasks if t.attempts == 0 and t.next_check_at == t.due_at]
            deferred = [t for t in tasks if t not in keep]
            self._defer(owner_id, deferred, window_end, "quiet_hours", run_id, now)
            tasks = keep

        if tasks and self._cap_reached(owner_id, now, zone):
            midnight = local_to_utc(now.astimezone(zone).date() + timedelta(days=1), time(0), zone)
            self._defer(owner_id, tasks, midnight, "cap", run_id, now)
            return []
        return tasks

    def paused(self, owner_id: int, now: datetime) -> bool:
        return self._paused(owner_id, now)

    def quiet_hours_active(self, owner_id: int, now: datetime) -> bool:
        zone = self.tasks.owner_zone(owner_id)
        return self._quiet_window_end(owner_id, now, zone) is not None

    def cap_reached(self, owner_id: int, now: datetime) -> bool:
        return self._cap_reached(owner_id, now, self.tasks.owner_zone(owner_id))

    def _paused(self, owner_id: int, now: datetime) -> bool:
        if self.settings.get_bool("assistant_auto_paused", owner_id):
            return True
        until = self.settings.get_str("assistant_paused_until", owner_id).strip()
        if not until:
            return False
        try:
            return parse_utc_iso(until) > now
        except ValueError:
            return False

    def _quiet_window_end(self, owner_id: int, now: datetime, zone: ZoneInfo) -> datetime | None:
        window = self.settings.get_time_range("assistant_quiet_hours", owner_id)
        if window is None or window[0] == window[1]:
            return None
        start, end = window
        local = now.astimezone(zone)
        moment = local.time()
        if start < end:
            inside, end_day = start <= moment < end, local.date()
        else:
            inside = moment >= start or moment < end
            end_day = local.date() if moment < end else local.date() + timedelta(days=1)
        return local_to_utc(end_day, end, zone) if inside else None

    def _cap_reached(self, owner_id: int, now: datetime, zone: ZoneInfo) -> bool:
        cap = self.settings.get_int("assistant_daily_notification_cap", owner_id, minimum=1)
        midnight = local_to_utc(now.astimezone(zone).date(), time(0), zone)
        return self.action_log.count_executed(owner_id, "NotifyOwner", midnight) >= cap

    def _defer(
        self,
        owner_id: int,
        tasks: list[AssistantTask],
        until: datetime,
        reason: str,
        run_id: str,
        now: datetime,
    ) -> None:
        if not tasks:
            return
        changed = self.repository.defer_many([t.id for t in tasks], until, now)
        marker = f"{reason}:{utc_iso(until)}"
        if changed and self.settings.get_str("assistant_last_deferral", owner_id) != marker:
            self.settings.set("assistant_last_deferral", owner_id, marker)
            self.action_log.add(
                owner_id=owner_id,
                run_id=run_id,
                kind="heartbeat",
                action_type="Defer",
                outcome=f"deferred:{reason}",
                now=now,
                payload={"count": changed, "until": utc_iso(until)},
            )

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    async def execute(self, action: Action, ctx: TickContext) -> None:
        if isinstance(action, UpdateTask):
            self._roll_forward(action, ctx)
        elif isinstance(action, NotifyOwner):
            await self._notify(action, ctx)

    def _roll_forward(self, action: UpdateTask, ctx: TickContext) -> None:
        """A recurring task that gave up is selectable again at its next occurrence."""

        task = ctx.task(action.task_id)
        rows = self.repository.update_where(
            task.id,
            {"status": "open", "gave_up_at": task.gave_up_at, "next_check_at": task.next_check_at},
            {
                "due_at": task.next_check_at,
                "attempts": 0,
                "failure_count": 0,
                "gave_up_at": None,
                "lease_until": None,
                "lease_token": None,
            },
            now=ctx.now,
        )
        if rows:
            payload = {"change": "roll_forward"}
            self._log(ctx, "UpdateTask", "executed", task_id=task.id, payload=payload)

    async def _notify(self, action: NotifyOwner, ctx: TickContext) -> None:
        zone = self.tasks.owner_zone(ctx.owner_id)
        if self._cap_reached(ctx.owner_id, ctx.now, zone):
            payload = {"task_ids": list(action.task_ids)}
            self._log(ctx, "NotifyOwner", "suppressed:cap", payload=payload)
            return

        leased: list[tuple[AssistantTask, str]] = []
        for task_id in action.task_ids:
            task = ctx.task(task_id)
            token = secrets.token_hex(4)
            try:
                rows = self.repository.try_lease(
                    task.id, task.next_check_at, ctx.now, ctx.now + self.LEASE, token
                )
            except OperationalError as exc:
                if is_locked(exc):
                    continue  # a locked database at lease time: skip, change nothing
                raise
            if rows == 1:
                leased.append((task, token))
            else:
                self._log(ctx, "NotifyOwner", "suppressed:lease_lost", task_id=task.id)
        if not leased:
            return

        text, buttons = self._render(action.kind, [task for task, _ in leased], ctx)
        try:
            await asyncio.wait_for(
                self.notifier.send(ctx.owner_id, text, buttons), timeout=self.SEND_TIMEOUT
            )
        except Exception as exc:
            self._on_send_failure(exc, leased, ctx)
            return

        payload: dict[str, object] = {"kind": action.kind}
        if action.kind == "digest":
            payload["task_ids"] = [task.id for task, _ in leased]
        self._log(
            ctx,
            "NotifyOwner",
            "executed",
            task_id=leased[0][0].id if action.kind != "digest" else None,
            payload=payload,
        )
        await self._confirm(leased, ctx)

    async def send_evening_digest(
        self, owner_id: int, tasks: list[AssistantTask], run_id: str, lang: str
    ) -> bool:
        """Send the end-of-day digest (WI-3.14). True once it was delivered.

        No lease and no attempt is involved: the digest only reads tasks. It counts as one
        notification against the daily cap, and the "sent today" date is written by the caller
        only after this returns True, so a failed send is retried on the next tick.
        """

        now = self.clock.now()
        ctx = TickContext(owner_id, now, run_id, lang, tuple(tasks))
        weather = None
        if self.weather_service is not None:
            try:
                weather = await self.weather_service.current_summary(lang)
            except Exception:
                logger.exception("Evening digest weather lookup failed for owner %s", owner_id)
        text, buttons = self._render_evening(tasks, owner_id, lang, weather)
        try:
            await asyncio.wait_for(
                self.notifier.send(owner_id, text, buttons), timeout=self.SEND_TIMEOUT
            )
        except Forbidden as exc:
            if not self.settings.get_bool("assistant_blocked", owner_id):
                self.settings.set("assistant_blocked", owner_id, "1")
                self.settings.set("assistant_last_probe", owner_id, utc_iso(now))
                self._log(ctx, "NotifyOwner", "failed:forbidden", error=repr(exc)[:300])
            return False
        except Exception as exc:
            self._log(ctx, "NotifyOwner", "failed:network", error=repr(exc)[:300])
            return False
        payload = {"kind": "evening_digest", "task_ids": [t.id for t in tasks]}
        self._log(ctx, "NotifyOwner", "executed", payload=payload)
        return True

    def _render_evening(
        self,
        tasks: list[AssistantTask],
        owner_id: int,
        lang: str,
        weather: str | None = None,
    ) -> tuple[str, list[list[Button]]]:
        zone = self.tasks.owner_zone(owner_id)
        now = self.clock.now()
        shown = tasks[: self.DIGEST_SHOWN]
        lines = [translate("assistant.task.evening_header", lang, count=len(tasks))]
        if weather:
            lines.append(translate("assistant.task.evening_weather", lang, weather=weather))
        for task in shown:
            when = format_local(task.due_at, zone, lang, now) if task.due_at else ""
            lines.append(
                translate(
                    "assistant.task.evening_line", lang, id=task.id, when=when, title=task.title
                )
            )
        if len(tasks) > len(shown):
            more = len(tasks) - len(shown)
            lines.append(translate("assistant.task.digest_more", lang, count=more))
        lines.append(translate("assistant.task.evening_legend", lang))
        buttons = [
            [
                (f"✅ {t.id}", f"task:done:{t.id}"),
                (f"➡️ {t.id}", f"task:tomorrow:{t.id}"),
                (f"🗑 {t.id}", f"task:drop:{t.id}"),
            ]
            for t in shown
        ]
        return "\n".join(lines), buttons

    # ------------------------------------------------------------------
    # Confirmation and failures
    # ------------------------------------------------------------------

    async def _confirm(self, leased: list[tuple[AssistantTask, str]], ctx: TickContext) -> None:
        now = self.clock.now()
        owner_id = ctx.owner_id
        interval = self.settings.get_int("assistant_followup_interval_min", owner_id, minimum=1)
        factor = self.settings.get_int("assistant_backoff_factor", owner_id, minimum=1)
        streak = self.settings.get_int("assistant_ignored_streak", owner_id)
        for task, token in leased:
            attempts = task.attempts + 1
            values: dict[str, object] = {
                "attempts": attempts,
                "failure_count": 0,
                "last_notified_at": now,
                "lease_until": None,
                "lease_token": None,
            }
            if attempts < self.tasks.effective_max_attempts(task):
                wait = timedelta(minutes=interval * factor ** min(streak, 3))
                values["next_check_at"] = now + wait
            else:
                values["gave_up_at"] = now
                values["next_check_at"] = self._next_occurrence(task, owner_id, now)
            await self._confirm_one(task, token, values, ctx)
        # One message is one "ignored" candidate, however many tasks it lists (a digest).
        if self.on_followup_sent is not None and any(t.attempts >= 1 for t, _ in leased):
            outcome = self.on_followup_sent(owner_id)
            if inspect.isawaitable(outcome):
                await outcome

    def _next_occurrence(
        self, task: AssistantTask, owner_id: int, now: datetime
    ) -> datetime | None:
        if not task.recurrence or task.due_at is None:
            return None
        zone = self.tasks.owner_zone(owner_id)
        at = task.due_at.astimezone(zone).timetz().replace(tzinfo=None)
        return next_occurrence(task.recurrence, max(now, task.due_at), at, zone)

    async def _confirm_one(
        self, task: AssistantTask, token: str, values: dict[str, object], ctx: TickContext
    ) -> None:
        for attempt in range(self.CONFIRM_RETRIES):
            try:
                rows = self.repository.update_where(
                    task.id,
                    {"status": "open", "lease_token": token},
                    values,
                    now=self.clock.now(),
                )
            except OperationalError as exc:
                if not is_locked(exc):
                    raise
                if attempt < self.CONFIRM_RETRIES - 1:
                    await self._sleep(self.CONFIRM_DELAY)
                continue
            if rows == 0:  # the owner acted (or the lease was lost): nothing changes
                self._log(ctx, "NotifyOwner", "suppressed:lease_lost", task_id=task.id)
            elif "gave_up_at" in values and task.recurrence and task.due_at is not None:
                # WI-3.12: giving up on one occurrence of a recurring task would otherwise leave
                # no trace once the series later rolls past it; log the miss for the history/stats.
                if self.tasks.runs is not None:
                    self.tasks.runs.add(
                        task_id=task.id,
                        owner_id=task.owner_id,
                        due_at=task.due_at,
                        status="missed",
                        completed_at=values["gave_up_at"],  # type: ignore[arg-type]
                    )
            return
        # Still locked: the lease expires by itself and the task is selected again (one
        # duplicate at worst). A locked confirmation is never a failed send.
        self._log(ctx, "NotifyOwner", "failed:confirm", task_id=task.id)

    def _on_send_failure(
        self, exc: Exception, leased: list[tuple[AssistantTask, str]], ctx: TickContext
    ) -> None:
        now = self.clock.now()
        owner_id = ctx.owner_id
        for task, token in leased:
            failures = task.failure_count + 1
            values: dict[str, object] = {"lease_until": None, "lease_token": None}
            outcome = "failed:network"
            if isinstance(exc, Forbidden):
                outcome = "failed:forbidden"
                if self.settings.get_bool("assistant_blocked", owner_id):
                    outcome = ""  # already logged once for this blocked period
                else:
                    self.settings.set("assistant_blocked", owner_id, "1")
                    self.settings.set("assistant_last_probe", owner_id, utc_iso(now))
            else:
                values["failure_count"] = failures
                if isinstance(exc, RetryAfter):
                    seconds = getattr(exc.retry_after, "total_seconds", lambda: exc.retry_after)()
                    values["next_check_at"] = now + timedelta(seconds=int(seconds) + 1)
                    outcome = "failed:retry_after"
                elif isinstance(exc, BadRequest):
                    minutes = self.settings.get_int(
                        "assistant_followup_interval_min", owner_id, minimum=1
                    )
                    values["next_check_at"] = now + timedelta(minutes=minutes)
                    outcome = "failed:bad_request"
                    if failures >= self.BAD_REQUEST_LIMIT:
                        values["next_check_at"] = None
                        outcome = "failed:giving_up"
                else:
                    delay = self.NETWORK_BACKOFF[min(failures, len(self.NETWORK_BACKOFF)) - 1]
                    values["next_check_at"] = now + timedelta(seconds=delay)
            try:
                self.repository.update_where(
                    task.id, {"status": "open", "lease_token": token}, values, now=now
                )
            except OperationalError as db_error:
                if not is_locked(db_error):
                    raise  # a locked database: the lease simply expires
            if outcome:
                self._log(ctx, "NotifyOwner", outcome, task_id=task.id, error=repr(exc)[:300])

    # ------------------------------------------------------------------
    # Rendering and logging
    # ------------------------------------------------------------------

    def _render(
        self, kind: NotifyKind, tasks: list[AssistantTask], ctx: TickContext
    ) -> tuple[str, list[list[Button]]]:
        lang = ctx.lang
        if kind == "digest":
            lines = [translate("assistant.task.digest_header", lang, count=len(tasks))]
            for task in tasks[: self.DIGEST_SHOWN]:
                line = translate("assistant.task.digest_line", lang, id=task.id, title=task.title)
                lines.append(line)
            if len(tasks) > self.DIGEST_SHOWN:
                more = len(tasks) - self.DIGEST_SHOWN
                lines.append(translate("assistant.task.digest_more", lang, count=more))
            return "\n".join(lines), []
        task = tasks[0]
        text = translate(f"assistant.task.{kind}", lang, id=task.id, title=task.title)
        snooze = [
            (
                translate(f"assistant.task.btn_snooze_{minutes}", lang),
                f"task:snooze:{task.id}:{minutes}",
            )
            for minutes in self.SNOOZE_MINUTES
        ]
        buttons = [
            [
                (translate("task_btn_done", lang), f"task:done:{task.id}"),
                (translate("task_btn_drop", lang), f"task:drop:{task.id}"),
            ],
            snooze,
        ]
        return text, buttons

    def _log(
        self,
        ctx: TickContext,
        action_type: str,
        outcome: str,
        *,
        task_id: int | None = None,
        payload: dict[str, object] | None = None,
        error: str | None = None,
    ) -> None:
        try:
            self.action_log.add(
                owner_id=ctx.owner_id,
                run_id=ctx.run_id,
                kind="heartbeat",
                action_type=action_type,
                outcome=outcome,
                now=self.clock.now(),
                task_id=task_id,
                payload=payload,
                error=error,
            )
        except Exception:  # the log must never break delivery
            logger.exception("Could not write the assistant action log")
