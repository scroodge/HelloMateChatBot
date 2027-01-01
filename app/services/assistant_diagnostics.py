"""Owner diagnostics for the assistant: ``/status`` (read-only) and ``/repair`` (WI-2.1).

``status`` reports whether the database, the model providers, the durable job queue, the
``JobQueue`` jobs and the heartbeat are healthy, plus the owner's reminder state. It only reads
(a provider probe uses cheap metadata requests, never generation,
and never trips a circuit breaker).

``repair`` applies safe, idempotent fixes only: it tidies expired task leases of this owner,
drops expired in-memory drafts and re-registers missing scheduled jobs. It never edits tasks,
messages or any other user data, and it never changes a schema (a schema that is behind is only
reported).

The service returns plain data (``Check``/``RepairAction`` with a message key and parameters);
handlers translate it, so the logic is testable with fakes and stays language-neutral.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import httpx

from app.database.util import parse_utc_iso
from app.services.assistant_settings import AssistantSettings, Clock, SystemClock
from app.services.assistant_task_capture import AssistantTaskCapture
from app.services.assistant_task_service import AssistantTaskService
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

Level = Literal["ok", "warn", "fail", "info"]
HEARTBEAT_STALE_SECONDS = 180  # the job runs every 60 s
PING_TIMEOUT_SECONDS = 5.0
STARTUP_GRACE_SECONDS = 120


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    level: Level
    key: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RepairAction:
    key: str
    params: dict[str, Any] = field(default_factory=dict)
    level: Level = "ok"


@dataclass(frozen=True, slots=True)
class ProviderInfo:
    """One model provider to ping. ``separate`` is False when the assistant inherits contacts."""

    pillar: str
    provider: object
    name: str
    model: str
    separate: bool = True
    # The Mini App can switch the Ollama model at runtime; the report shows the effective tag.
    model_resolver: Callable[[], str] | None = None

    @property
    def current_model(self) -> str:
        if self.model_resolver is None:
            return self.model
        try:
            return self.model_resolver() or self.model
        except Exception:
            return self.model


def describe_error(exc: BaseException) -> str:
    """A short, secret-free description: never the URL, headers or response body."""

    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return "timeout"
    return exc.__class__.__name__


class AssistantDiagnostics:
    def __init__(
        self,
        *,
        database: Any,
        providers: list[ProviderInfo],
        embedding_model: str,
        memory_service: Any,
        tasks: AssistantTaskService,
        settings: AssistantSettings,
        settings_service: SettingsService,
        capture: AssistantTaskCapture,
        expected_jobs: tuple[str, ...] = (),
        job_queue: Callable[[], Any] | None = None,
        register_jobs: Callable[[], None] | None = None,
        started_at: datetime | None = None,
        clock: Clock | None = None,
        ping_timeout: float = PING_TIMEOUT_SECONDS,
        budget_guard: Any | None = None,
    ) -> None:
        self.database = database
        self.providers = providers
        self.embedding_model = embedding_model
        self.memory_service = memory_service
        self.tasks = tasks
        self.settings = settings
        self.settings_service = settings_service
        self.capture = capture
        self.expected_jobs = expected_jobs
        self.job_queue = job_queue or (lambda: None)
        self.register_jobs = register_jobs
        self.clock = clock or SystemClock()
        self.started_at = started_at or self.clock.now()
        self.ping_timeout = ping_timeout
        self.budget_guard = budget_guard  # WI-2.3; None = no usage/budget section in /status

    # ------------------------------------------------------------------
    # /status
    # ------------------------------------------------------------------

    async def status(self, owner_id: int) -> list[Check]:
        checks = [self._database(), self._schema()]
        checks += await asyncio.gather(*(self._ping(info) for info in self.providers))
        checks += [
            self._embeddings(),
            self._background_jobs(),
            self._job_queue(),
            self._heartbeat(),
            self._reminders(owner_id),
            self._uptime(),
        ]
        checks += self._budget()
        return checks

    def _budget(self) -> list[Check]:
        """Cloud token usage this month per pillar, and whether a configured cap is crossed."""

        if self.budget_guard is None:
            return []
        checks = []
        for pillar in ("contacts", "assistant"):
            usage = self.budget_guard.usage_this_month(pillar)
            if usage.budget_tokens is None:
                key = "budget_usage_unlimited"
                params: dict[str, Any] = {"tokens": usage.total_tokens, "calls": usage.cloud_calls}
            else:
                key = "budget_usage_capped"
                params = {
                    "tokens": usage.total_tokens,
                    "budget": usage.budget_tokens,
                    "calls": usage.cloud_calls,
                }
            level: Level = "warn" if usage.over_budget else "info"
            checks.append(Check(f"budget_{pillar}", level, key, params))
        return checks

    def _database(self) -> Check:
        try:
            with self.database.engine.connect() as conn:
                conn.exec_driver_sql("SELECT 1")
                backend = self.database.engine.dialect.name
                journal = (
                    conn.exec_driver_sql("PRAGMA journal_mode").scalar()
                    if backend == "sqlite"
                    else "-"
                )
        except Exception as exc:
            return Check("db", "fail", "db_fail", {"error": describe_error(exc)})
        return Check("db", "ok", "db_ok", {"backend": backend, "journal": journal})

    def _schema(self) -> Check:
        try:
            from alembic.config import Config as AlembicConfig
            from alembic.runtime.migration import MigrationContext
            from alembic.script import ScriptDirectory

            cfg = AlembicConfig()
            cfg.set_main_option("script_location", "alembic")
            head = ScriptDirectory.from_config(cfg).get_current_head()
            with self.database.engine.connect() as conn:
                current = MigrationContext.configure(conn).get_current_revision()
        except Exception as exc:
            return Check("schema", "info", "schema_unknown", {"error": describe_error(exc)})
        if current == head:
            return Check("schema", "ok", "schema_ok", {"revision": current})
        return Check("schema", "warn", "schema_behind", {"current": current, "head": head})

    async def _ping(self, info: ProviderInfo) -> Check:
        name = f"llm_{info.pillar}"
        params = {"provider": info.name, "model": info.current_model}
        if info.pillar == "assistant" and not info.separate:
            return Check(name, "info", "llm_inherited", params)
        health = getattr(info.provider, "health", lambda: {})()
        if not health.get("available", True):
            return Check(name, "warn", "llm_circuit_open", params)
        ping = getattr(info.provider, "ping", None)
        if ping is None:
            return Check(name, "info", "llm_no_ping", params)

        async def probe() -> tuple[int, bool | None]:
            milliseconds = await ping()
            model_exists = getattr(info.provider, "model_exists", None)
            exists = await model_exists(params["model"]) if callable(model_exists) else None
            return milliseconds, exists

        try:
            milliseconds, exists = await asyncio.wait_for(probe(), timeout=self.ping_timeout)
        except Exception as exc:
            return Check(name, "fail", "llm_fail", {**params, "error": describe_error(exc)})
        if exists is False:
            return Check(name, "fail", "llm_model_missing", params)
        return Check(name, "ok", "llm_ok", {**params, "ms": milliseconds})

    def _embeddings(self) -> Check:
        try:
            indexed, _ = self.memory_service.recall_index_stats()
        except Exception as exc:
            return Check("embeddings", "warn", "embed_fail", {"error": describe_error(exc)})
        params = {"model": self.embedding_model, "indexed": indexed}
        return Check("embeddings", "info", "embed_info", params)

    def _background_jobs(self) -> Check:
        try:
            stats = self.database.background_jobs.stats()
        except Exception as exc:
            return Check("jobs", "fail", "jobs_fail", {"error": describe_error(exc)})
        summary = ", ".join(f"{key}={value}" for key, value in sorted(stats.items())) or "-"
        dead = stats.get("dead", stats.get("dead_letter", 0))
        if dead:
            return Check("jobs", "warn", "jobs_dead", {"stats": summary})
        return Check("jobs", "ok", "jobs_ok", {"stats": summary})

    def _job_queue(self) -> Check:
        queue = self.job_queue()
        if queue is None:
            return Check("scheduler", "fail", "scheduler_missing")
        missing = [name for name in self.expected_jobs if not queue.get_jobs_by_name(name)]
        if missing:
            params = {"names": ", ".join(missing)}
            return Check("scheduler", "fail", "scheduler_jobs_missing", params)
        return Check("scheduler", "ok", "scheduler_ok", {"names": ", ".join(self.expected_jobs)})

    def _heartbeat(self) -> Check:
        raw = self.settings_service.get_bot_setting("assistant_heartbeat_last_tick", "")
        if not raw:
            uptime = (self.clock.now() - self.started_at).total_seconds()
            if uptime < STARTUP_GRACE_SECONDS:  # the first tick comes about 10 s after start
                return Check("heartbeat", "info", "heartbeat_starting")
            return Check("heartbeat", "fail", "heartbeat_never")
        try:
            age = int((self.clock.now() - parse_utc_iso(raw)).total_seconds())
        except ValueError:
            return Check("heartbeat", "warn", "heartbeat_bad_value")
        if age > HEARTBEAT_STALE_SECONDS:
            return Check("heartbeat", "warn", "heartbeat_stale", {"age": age})
        return Check("heartbeat", "ok", "heartbeat_ok", {"age": age})

    def _reminders(self, owner_id: int) -> Check:
        now = self.clock.now()
        open_tasks = self.tasks.list_tasks(owner_id)
        overdue = sum(1 for task in open_tasks if task.due_at and task.due_at < now)
        params: dict[str, Any] = {
            "open": len(open_tasks),
            "overdue": overdue,
            "streak": self.settings.get_int("assistant_ignored_streak", owner_id),
        }
        if self.settings.get_bool("assistant_blocked", owner_id):
            return Check("reminders", "fail", "reminders_blocked", params)
        if self.settings.get_bool("assistant_auto_paused", owner_id):
            return Check("reminders", "warn", "reminders_auto_paused", params)
        until = self.settings.get_str("assistant_paused_until", owner_id).strip()
        try:
            if until and parse_utc_iso(until) > now:
                return Check("reminders", "warn", "reminders_paused", params)
        except ValueError:
            pass
        if not self.settings.get_bool("assistant_heartbeat_enabled", owner_id):
            return Check("reminders", "warn", "reminders_disabled", params)
        return Check("reminders", "ok", "reminders_active", params)

    def _uptime(self) -> Check:
        seconds = int((self.clock.now() - self.started_at).total_seconds())
        return Check("uptime", "info", "uptime", {"minutes": seconds // 60})

    # ------------------------------------------------------------------
    # /repair
    # ------------------------------------------------------------------

    def repair(self, owner_id: int) -> list[RepairAction]:
        """Safe, idempotent fixes. Never touches tasks, messages or other user data."""

        actions: list[RepairAction] = []
        now = self.clock.now()

        cleared = self.tasks.repository.clear_expired_leases(owner_id, now)
        if cleared:
            actions.append(RepairAction("repair_leases", {"count": cleared}))

        purged = self.capture.store.purge_expired(owner_id)
        if purged:
            actions.append(RepairAction("repair_drafts", {"count": purged}))

        queue = self.job_queue()
        if queue is None:
            actions.append(RepairAction("repair_scheduler_unavailable", level="fail"))
        else:
            missing = [name for name in self.expected_jobs if not queue.get_jobs_by_name(name)]
            if missing and self.register_jobs is not None:
                try:
                    self.register_jobs()
                    actions.append(RepairAction("repair_jobs", {"names": ", ".join(missing)}))
                except Exception:
                    logger.exception("Could not re-register scheduled jobs")
                    actions.append(RepairAction("repair_jobs_failed", level="fail"))

        schema = self._schema()
        if schema.level == "warn":
            actions.append(RepairAction("repair_schema_behind", schema.params, level="warn"))

        return actions or [RepairAction("repair_nothing")]
