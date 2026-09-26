"""Heartbeat tick: pick due tasks per owner, decide, execute (WI-3.5).

``JobQueue`` calls :meth:`AssistantHeartbeatService.tick` every 60 seconds. The tick is
deterministic and calls no model: a :class:`RuleDecider` maps each selected task to an action
by its ``attempts``. Pauses, quiet hours, caps, leases and delivery belong to the executor.

A failure in one task or one owner never stops the others. NoOp ticks write nothing to the
action log; each tick stores its time and simple counters.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import Protocol

from app.database.util import utc_iso
from app.models.assistant_task import AssistantTask
from app.services.assistant_actions import (
    Action,
    ActionExecutor,
    NoOp,
    NotifyOwner,
    TickContext,
    UpdateTask,
)
from app.services.assistant_settings import AssistantSettings, Clock, SystemClock
from app.services.assistant_task_service import AssistantTaskService
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

STORM_THRESHOLD = 5  # more due tasks than this for one owner become one digest


class Decider(Protocol):
    def decide(self, ctx: TickContext) -> list[Action]: ...


class RuleDecider:
    """Version 1: fixed rules, no model. Later deciders can use the same seam."""

    def __init__(self, tasks: AssistantTaskService) -> None:
        self.tasks = tasks

    def kind_for(self, task: AssistantTask) -> str:
        """Wording by attempt: due, then follow-ups, then "last reminder"."""

        number = task.attempts + 1
        maximum = self.tasks.effective_max_attempts(task)
        if maximum == 1:
            return "last"  # a single message, worded as the last reminder
        if number == 1:
            return "due"
        return "followup" if number < maximum else "last"

    def decide(self, ctx: TickContext) -> list[Action]:
        rolled = [t for t in ctx.tasks if t.gave_up_at is not None]
        # First reminders go before follow-ups, so the daily cap never starves a new task.
        pending = sorted(
            (t for t in ctx.tasks if t.gave_up_at is None),
            key=lambda t: (t.attempts, t.next_check_at, t.id),
        )
        actions: list[Action] = [UpdateTask(t.id, "roll_forward") for t in rolled]
        if len(pending) > STORM_THRESHOLD:
            actions.append(NotifyOwner("digest", tuple(t.id for t in pending)))
        else:
            actions.extend(NotifyOwner(self.kind_for(t), (t.id,)) for t in pending)
        return actions or [NoOp()]


class AssistantHeartbeatService:
    def __init__(
        self,
        *,
        tasks: AssistantTaskService,
        executor: ActionExecutor,
        decider: Decider,
        settings: AssistantSettings,
        settings_service: SettingsService,
        admin_user_ids: set[int],
        clock: Clock | None = None,
    ) -> None:
        self.tasks = tasks
        self.executor = executor
        self.decider = decider
        self.settings = settings
        self.settings_service = settings_service
        self.admin_user_ids = admin_user_ids
        self.clock = clock or SystemClock()
        self.counters = {"ticks": 0, "owners": 0, "actions": 0, "errors": 0}

    async def tick(self) -> None:
        now = self.clock.now()
        run_id = uuid.uuid4().hex
        self.counters["ticks"] += 1
        try:
            due_owners = self.tasks.repository.owners_with_due(now)
        except Exception:
            self.counters["errors"] += 1
            logger.exception("Heartbeat could not list owners with due tasks")
            return
        for owner_id in sorted(set(due_owners) & self.admin_user_ids):
            try:
                await self._tick_owner(owner_id, run_id)
            except Exception:
                self.counters["errors"] += 1
                logger.exception("Heartbeat failed for an owner; continuing with the others")
        for owner_id in sorted(self.admin_user_ids):
            try:
                await self._evening_digest(owner_id, run_id)
            except Exception:
                self.counters["errors"] += 1
                logger.exception("Evening digest failed for an owner; continuing")
        self.settings_service.set_bot_setting("assistant_heartbeat_last_tick", utc_iso(now))

    async def _tick_owner(self, owner_id: int, run_id: str) -> None:
        if not self.settings.get_bool("assistant_heartbeat_enabled", owner_id):
            return
        now = self.clock.now()
        selected = self.tasks.repository.select_due(owner_id, now)
        admitted = self.executor.admit(owner_id, now, selected, run_id)
        if not admitted:
            return
        self.counters["owners"] += 1
        ctx = TickContext(
            owner_id=owner_id,
            now=now,
            run_id=run_id,
            lang=self.settings_service.get_language(owner_id),
            tasks=tuple(admitted),
        )
        for action in self.decider.decide(ctx):
            if isinstance(action, NoOp):
                continue
            try:
                await self.executor.execute(action, ctx)
                self.counters["actions"] += 1
            except Exception:
                self.counters["errors"] += 1
                logger.exception("Heartbeat action failed; continuing with the others")

    async def _evening_digest(self, owner_id: int, run_id: str) -> None:
        """Once per owner-local day, from ``assistant_digest_time`` on (WI-3.14).

        Its own selector, because gave-up tasks have no ``next_check_at`` and would never put
        their owner into the tick's owner set. "Overdue" means gave up, or due more than a day
        ago; tasks still being followed up are not included, so nobody is nudged twice.
        """

        if not self.settings.get_bool("assistant_heartbeat_enabled", owner_id):
            return
        now = self.clock.now()
        zone = self.tasks.owner_zone(owner_id)
        local = now.astimezone(zone)
        if local.time() < self.settings.get_time("assistant_digest_time", owner_id):
            return
        today = local.date().isoformat()
        if self.settings.get_str("assistant_last_digest_date", owner_id) == today:
            return
        if self.settings.get_bool("assistant_blocked", owner_id):
            return
        if self.executor.paused(owner_id, now) or self.executor.quiet_hours_active(owner_id, now):
            return
        overdue = [t for t in self.tasks.list_tasks(owner_id) if self._is_overdue(t, now)]
        if not overdue or self.executor.cap_reached(owner_id, now):
            return
        overdue.sort(key=lambda t: (t.due_at is None, t.due_at, t.id))
        lang = self.settings_service.get_language(owner_id)
        if await self.executor.send_evening_digest(owner_id, overdue, run_id, lang):
            self.settings.set("assistant_last_digest_date", owner_id, today)  # after the send

    @staticmethod
    def _is_overdue(task: AssistantTask, now: datetime) -> bool:
        if task.gave_up_at is not None:
            return True
        return task.due_at is not None and now - task.due_at > timedelta(days=1)
