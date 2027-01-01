"""/status and /repair (WI-2.1): fake services, owner-only, and repair never edits user data."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.database.db import Database
from app.database.util import utc_iso
from app.handlers import status as status_handlers
from app.services.assistant_diagnostics import (
    AssistantDiagnostics,
    ProviderInfo,
    describe_error,
)
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_capture import AssistantTaskCapture, TaskCaptureStore
from app.services.assistant_task_service import AssistantTaskService
from app.services.llm.anthropic_provider import AnthropicProvider
from app.services.llm.http_client import ResilientHttpClient
from app.services.llm.ollama_provider import OllamaProvider
from app.services.llm.openai_provider import OpenAIProvider
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock, FakeProfiles
from tests.test_task_handlers import make_update, reply_of

OWNER = 100000001
SECOND = 100000002
STRANGER = 100000009
MINSK = ZoneInfo("Europe/Minsk")
NOW = datetime(2026, 9, 26, 14, 0, tzinfo=MINSK).astimezone(UTC)
ROOT = Path(__file__).resolve().parent.parent


# -- fakes -------------------------------------------------------------------------------


class FakeProvider:
    def __init__(self, ping=None, available=True) -> None:
        self.ping = ping if ping is not None else AsyncMock(return_value=12)
        self._available = available

    def health(self) -> dict:
        return {"available": self._available}


class FakeQueue:
    def __init__(self, names) -> None:
        self.names = set(names)

    def get_jobs_by_name(self, name):
        return [object()] if name in self.names else []


class FakeMemory:
    def __init__(self, stats=(120, 3), error=None) -> None:
        self.stats, self.error = stats, error

    def recall_index_stats(self):
        if self.error:
            raise self.error
        return self.stats


@pytest.fixture()
def env(tmp_path: Path):
    with Database(f"sqlite:///{tmp_path / 'diag.db'}") as db:
        settings_service = SettingsService(db.settings, "ru", 9)
        settings = AssistantSettings(settings_service)
        clock = FakeClock(NOW)
        tasks = AssistantTaskService(
            repository=db.assistant_tasks,
            settings=settings,
            profile_service=FakeProfiles(),
            clock=clock,
        )
        capture = AssistantTaskCapture(
            store=TaskCaptureStore(clock), tasks=tasks, settings=settings
        )
        queue = FakeQueue({"assistant_heartbeat"})
        registered: list[int] = []

        def register() -> None:
            registered.append(1)
            queue.names.add("assistant_heartbeat")

        contacts, assistant = FakeProvider(), FakeProvider()
        tick = utc_iso(NOW - timedelta(seconds=30))
        settings_service.set_bot_setting("assistant_heartbeat_last_tick", tick)
        diag = AssistantDiagnostics(
            database=db,
            providers=[
                ProviderInfo("contacts", contacts, "ollama", "contact-model"),
                ProviderInfo("assistant", assistant, "anthropic", "claude-x", separate=True),
            ],
            embedding_model="bge-m3",
            memory_service=FakeMemory(),
            tasks=tasks,
            settings=settings,
            settings_service=settings_service,
            capture=capture,
            expected_jobs=("assistant_heartbeat",),
            job_queue=lambda: queue,
            register_jobs=register,
            started_at=NOW - timedelta(minutes=90),
            clock=clock,
        )
        yield SimpleNamespace(
            db=db,
            diag=diag,
            tasks=tasks,
            clock=clock,
            settings=settings,
            settings_service=settings_service,
            capture=capture,
            queue=queue,
            registered=registered,
        )


def by_name(checks):
    return {c.name: c for c in checks}


# -- /status -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_healthy_system_reports_ok_everywhere(env) -> None:
    checks = by_name(await env.diag.status(OWNER))
    assert (checks["db"].level, checks["db"].key) == ("ok", "db_ok")
    assert checks["db"].params == {"backend": "sqlite", "journal": "wal"}
    assert checks["schema"].level == "ok"
    for pillar in ("llm_contacts", "llm_assistant"):
        assert (checks[pillar].level, checks[pillar].params["ms"]) == ("ok", 12)
    assert checks["embeddings"].params == {"model": "bge-m3", "indexed": 120}
    assert checks["jobs"].level == "ok" and checks["scheduler"].level == "ok"
    assert (checks["heartbeat"].level, checks["heartbeat"].params["age"]) == ("ok", 30)
    assert checks["reminders"].key == "reminders_active"
    assert checks["uptime"].params == {"minutes": 90}


@pytest.mark.asyncio
async def test_with_no_budget_guard_configured_there_is_no_budget_section(env) -> None:
    checks = by_name(await env.diag.status(OWNER))
    assert "budget_contacts" not in checks
    assert "budget_assistant" not in checks


@pytest.mark.asyncio
async def test_budget_section_reports_unlimited_usage_by_default(env) -> None:
    from app.services.budget_guard_service import BudgetGuardService

    env.diag.budget_guard = BudgetGuardService(
        feedback_repository=env.db.feedback, settings_service=env.settings_service, clock=env.clock
    )
    checks = by_name(await env.diag.status(OWNER))
    assert checks["budget_contacts"].level == "info"
    assert checks["budget_contacts"].key == "budget_usage_unlimited"
    assert checks["budget_contacts"].params == {"tokens": 0, "calls": 0}
    assert checks["budget_assistant"].key == "budget_usage_unlimited"


@pytest.mark.asyncio
async def test_budget_section_warns_when_a_configured_cap_is_crossed(env) -> None:
    from app.services.budget_guard_service import BUDGET_SETTING, BudgetGuardService

    env.settings_service.set_bot_setting(BUDGET_SETTING["contacts"], "100")
    env.db.feedback.add_generation_run(
        {
            "trace_id": "t1",
            "user_id": 555000001,
            "suggestion_id": None,
            "purpose": "reply",
            "provider": "openai",
            "model": "gpt",
            "prompt_version": "v1",
            "context_policy_version": "v1",
            "response_id": None,
            "input_tokens": 90,
            "output_tokens": 20,
            "cached_tokens": None,
            "latency_ms": 100,
            "finish_reason": "stop",
            "error_code": None,
            "fallback_chain": None,
            "created_at": env.clock.now().isoformat(),
        }
    )
    env.diag.budget_guard = BudgetGuardService(
        feedback_repository=env.db.feedback, settings_service=env.settings_service, clock=env.clock
    )
    checks = by_name(await env.diag.status(OWNER))
    assert checks["budget_contacts"].level == "warn"
    assert checks["budget_contacts"].key == "budget_usage_capped"
    assert checks["budget_contacts"].params == {"tokens": 110, "budget": 100, "calls": 1}


@pytest.mark.asyncio
async def test_a_broken_database_is_a_failure_not_a_crash(env) -> None:
    class Broken:
        class engine:
            @staticmethod
            def connect():
                raise RuntimeError("secret-dsn-should-not-leak")

    env.diag.database = Broken()
    checks = by_name(await env.diag.status(OWNER))
    assert checks["db"].level == "fail" and checks["db"].params == {"error": "RuntimeError"}
    assert "secret" not in str(checks["db"])


@pytest.mark.asyncio
async def test_a_schema_that_is_behind_is_reported_and_never_changed(env) -> None:
    with env.db.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE alembic_version SET version_num = '99aabbccdde0'")
    schema = by_name(await env.diag.status(OWNER))["schema"]
    assert (schema.level, schema.key) == ("warn", "schema_behind")
    assert schema.params["current"] == "99aabbccdde0"

    actions = env.diag.repair(OWNER)
    assert [a.key for a in actions] == ["repair_schema_behind"] and actions[0].level == "warn"
    with env.db.engine.connect() as conn:
        version = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
    assert version == "99aabbccdde0"  # /repair only reports it


@pytest.mark.asyncio
async def test_provider_failures_are_described_without_secrets(env) -> None:
    request = httpx.Request("GET", "https://api.example.test/v1/models?key=SECRET-KEY")
    response = httpx.Response(401, request=request)
    env.diag.providers[0].provider.ping = AsyncMock(
        side_effect=httpx.HTTPStatusError("boom SECRET-KEY", request=request, response=response)
    )
    env.diag.providers[1].provider.ping = AsyncMock(side_effect=ConnectionError("SECRET-KEY"))
    checks = by_name(await env.diag.status(OWNER))
    assert checks["llm_contacts"].level == "fail"
    assert checks["llm_contacts"].params["error"] == "HTTP 401"
    assert checks["llm_assistant"].params["error"] == "ConnectionError"
    assert "SECRET-KEY" not in str(checks)


@pytest.mark.asyncio
async def test_reachable_ollama_checks_effective_model_and_reports_missing(env) -> None:
    provider = env.diag.providers[0].provider
    provider.model_exists = AsyncMock(return_value=False)
    env.diag.providers[0] = ProviderInfo(
        "contacts", provider, "ollama", "old-tag", model_resolver=lambda: "missing-tag"
    )
    check = by_name(await env.diag.status(OWNER))["llm_contacts"]
    assert (check.level, check.key) == ("fail", "llm_model_missing")
    assert check.params["model"] == "missing-tag"
    provider.model_exists.assert_awaited_once_with("missing-tag")
    provider.model_exists.return_value = True
    check = by_name(await env.diag.status(OWNER))["llm_contacts"]
    assert check.level == "ok"


@pytest.mark.asyncio
async def test_model_metadata_probe_failure_is_not_missing_or_ok(env) -> None:
    provider = env.diag.providers[0].provider
    provider.model_exists = AsyncMock(side_effect=ConnectionError("private endpoint"))
    check = by_name(await env.diag.status(OWNER))["llm_contacts"]
    assert (check.level, check.key) == ("fail", "llm_fail")
    assert check.params["error"] == "ConnectionError"
    assert "private endpoint" not in str(check)


@pytest.mark.asyncio
async def test_a_slow_provider_times_out_and_the_others_still_report(env) -> None:
    async def slow():
        await asyncio.sleep(1)

    env.diag.providers[0].provider.ping = slow
    env.diag.ping_timeout = 0.05
    checks = by_name(await env.diag.status(OWNER))
    assert checks["llm_contacts"].params["error"] == "timeout"
    assert checks["llm_assistant"].level == "ok"


@pytest.mark.asyncio
async def test_circuit_open_and_missing_ping_and_inherited_group(env) -> None:
    env.diag.providers[0] = ProviderInfo("contacts", FakeProvider(available=False), "ollama", "m")
    env.diag.providers[1] = ProviderInfo("assistant", object(), "ollama", "m")  # no ping
    checks = by_name(await env.diag.status(OWNER))
    assert (checks["llm_contacts"].key, checks["llm_contacts"].level) == (
        "llm_circuit_open",
        "warn",
    )
    assert (checks["llm_assistant"].key, checks["llm_assistant"].level) == ("llm_no_ping", "info")

    inherited = FakeProvider()
    env.diag.providers[1] = ProviderInfo("assistant", inherited, "ollama", "m", separate=False)
    checks = by_name(await env.diag.status(OWNER))
    assert checks["llm_assistant"].key == "llm_inherited"
    inherited.ping.assert_not_awaited()  # not pinged twice when it is the same group


@pytest.mark.asyncio
async def test_embedding_index_and_background_job_states(env) -> None:
    env.diag.memory_service = FakeMemory(error=RuntimeError("x"))
    assert by_name(await env.diag.status(OWNER))["embeddings"].level == "warn"

    env.db.background_jobs.stats = lambda: {"pending": 1, "dead": 2}
    jobs = by_name(await env.diag.status(OWNER))["jobs"]
    assert (jobs.level, jobs.key) == ("warn", "jobs_dead") and "dead=2" in jobs.params["stats"]

    env.db.background_jobs.stats = MagicMock(side_effect=RuntimeError("db"))
    assert by_name(await env.diag.status(OWNER))["jobs"].level == "fail"


@pytest.mark.asyncio
async def test_scheduler_states(env) -> None:
    env.diag.job_queue = lambda: None
    assert by_name(await env.diag.status(OWNER))["scheduler"].key == "scheduler_missing"
    env.diag.job_queue = lambda: FakeQueue(set())
    scheduler = by_name(await env.diag.status(OWNER))["scheduler"]
    assert (scheduler.level, scheduler.params["names"]) == ("fail", "assistant_heartbeat")


@pytest.mark.asyncio
async def test_heartbeat_states(env) -> None:
    def set_tick(value: str) -> None:
        env.settings_service.set_bot_setting("assistant_heartbeat_last_tick", value)

    set_tick(utc_iso(NOW - timedelta(seconds=400)))
    stale = by_name(await env.diag.status(OWNER))["heartbeat"]
    assert (stale.level, stale.key, stale.params["age"]) == ("warn", "heartbeat_stale", 400)
    set_tick("")
    assert by_name(await env.diag.status(OWNER))["heartbeat"].key == "heartbeat_never"
    env.diag.started_at = NOW - timedelta(seconds=30)  # just started: not a failure yet
    starting = by_name(await env.diag.status(OWNER))["heartbeat"]
    assert (starting.level, starting.key) == ("info", "heartbeat_starting")
    env.diag.started_at = NOW - timedelta(minutes=90)
    set_tick("garbage")
    assert by_name(await env.diag.status(OWNER))["heartbeat"].key == "heartbeat_bad_value"


@pytest.mark.asyncio
async def test_reminder_states_and_counts(env) -> None:
    env.tasks.create(OWNER, "просроченная", NOW + timedelta(hours=1), False, None, "command")
    env.tasks.create(OWNER, "будущая", NOW + timedelta(days=1), False, None, "command")
    env.tasks.create(SECOND, "чужая", NOW + timedelta(hours=1), False, None, "command")
    env.clock.set(NOW + timedelta(hours=2))  # the first one is overdue now

    reminders = by_name(await env.diag.status(OWNER))["reminders"]
    assert reminders.params == {"open": 2, "overdue": 1, "streak": 0}  # only this owner's tasks

    cases = [
        ("assistant_heartbeat_enabled", "0", "reminders_disabled", "warn"),
        ("assistant_paused_until", utc_iso(NOW + timedelta(hours=9)), "reminders_paused", "warn"),
        ("assistant_auto_paused", "1", "reminders_auto_paused", "warn"),
        ("assistant_blocked", "1", "reminders_blocked", "fail"),
    ]
    for key, value, expected, level in cases:
        env.settings.set(key, OWNER, value)
        check = by_name(await env.diag.status(OWNER))["reminders"]
        assert (check.key, check.level) == (expected, level), key
    env.settings.set("assistant_paused_until", OWNER, "garbage")  # unreadable: not a pause
    env.settings.set("assistant_blocked", OWNER, "0")
    env.settings.set("assistant_auto_paused", OWNER, "0")
    env.settings.set("assistant_heartbeat_enabled", OWNER, "1")
    assert by_name(await env.diag.status(OWNER))["reminders"].key == "reminders_active"


def test_describe_error_never_exposes_urls_or_bodies() -> None:
    request = httpx.Request("GET", "https://x.test/?token=SECRET")
    response = httpx.Response(503, request=request)
    error = httpx.HTTPStatusError("SECRET", request=request, response=response)
    assert describe_error(error) == "HTTP 503"
    assert describe_error(httpx.ReadTimeout("SECRET")) == "timeout"
    assert describe_error(TimeoutError("SECRET")) == "timeout"
    assert describe_error(ValueError("SECRET")) == "ValueError"


# -- /repair -----------------------------------------------------------------------------


def snapshot(env, owner):
    return [
        (t.id, t.title, t.status, t.due_at, t.next_check_at, t.attempts)
        for t in env.tasks.list_tasks(owner, include_closed=True)
    ]


def lease(env, task, until):
    repo = env.db.assistant_tasks
    assert repo.try_lease(task.id, task.next_check_at, NOW, until, "abcd1234") == 1


def test_repair_releases_only_expired_leases_of_this_owner(env) -> None:
    overdue = NOW - timedelta(hours=1)
    mine = env.tasks.create(OWNER, "моя", overdue, False, None, "command")
    live = env.tasks.create(OWNER, "живая", overdue, False, None, "command")
    theirs = env.tasks.create(SECOND, "чужая", overdue, False, None, "command")
    lease(env, mine, NOW + timedelta(seconds=120))
    lease(env, live, NOW + timedelta(hours=3))
    lease(env, theirs, NOW + timedelta(seconds=120))
    env.clock.set(NOW + timedelta(minutes=10))  # the two short leases have expired

    before = snapshot(env, OWNER)
    actions = env.diag.repair(OWNER)
    assert [(a.key, a.params) for a in actions] == [("repair_leases", {"count": 1})]
    assert env.db.assistant_tasks.get(mine.id).lease_token is None
    assert env.db.assistant_tasks.get(live.id).lease_token == "abcd1234"  # still live: kept
    assert env.db.assistant_tasks.get(theirs.id).lease_token == "abcd1234"  # another owner
    assert snapshot(env, OWNER) == before  # no task content was touched

    assert [a.key for a in env.diag.repair(OWNER)] == ["repair_nothing"]  # idempotent


def test_repair_drops_only_expired_drafts(env) -> None:
    env.capture.start(OWNER, "завтра в 10 старый", "command")
    env.clock.set(NOW + timedelta(minutes=9))
    fresh = env.capture.start(OWNER, "завтра в 11 свежий", "command")
    env.clock.set(NOW + timedelta(minutes=11))  # the first draft is 11 minutes old, the second 2
    actions = env.diag.repair(OWNER)
    assert [(a.key, a.params) for a in actions] == [("repair_drafts", {"count": 1})]
    assert env.capture.store.get_draft(OWNER, fresh.draft.draft_id) is not None


def test_repair_drops_an_expired_question_but_not_a_live_one(env) -> None:
    env.capture.start(OWNER, "купить хлеб", "command")  # waiting for "when?"
    env.clock.set(NOW + timedelta(minutes=6))  # the question lives 5 minutes, the draft 10
    actions = env.diag.repair(OWNER)
    assert [(a.key, a.params) for a in actions] == [("repair_drafts", {"count": 1})]
    assert not env.capture.has_pending(OWNER)

    env.capture.start(OWNER, "купить молоко", "command")
    assert env.diag.repair(OWNER)[0].key == "repair_nothing"  # a live question stays
    assert env.capture.has_pending(OWNER)


def test_repair_reregisters_missing_jobs_and_reports_failures(env) -> None:
    env.queue.names.clear()
    actions = env.diag.repair(OWNER)
    expected = [("repair_jobs", {"names": "assistant_heartbeat"})]
    assert [(a.key, a.params) for a in actions] == expected
    assert env.registered == [1]
    assert [a.key for a in env.diag.repair(OWNER)] == ["repair_nothing"]  # idempotent

    env.queue.names.clear()
    env.diag.register_jobs = MagicMock(side_effect=RuntimeError("no scheduler"))
    failed = env.diag.repair(OWNER)
    assert [(a.key, a.level) for a in failed] == [("repair_jobs_failed", "fail")]

    env.diag.job_queue = lambda: None
    assert env.diag.repair(OWNER)[0].key == "repair_scheduler_unavailable"


def test_repair_never_edits_tasks_or_settings_of_the_owner(env) -> None:
    env.tasks.create(OWNER, "важная", NOW + timedelta(hours=5), False, "daily", "command")
    env.settings.set("assistant_paused_until", OWNER, utc_iso(NOW + timedelta(days=1)))
    env.queue.names.clear()
    before_tasks = snapshot(env, OWNER)
    before_setting = env.settings.get_str("assistant_paused_until", OWNER)
    env.diag.repair(OWNER)
    assert snapshot(env, OWNER) == before_tasks
    assert env.settings.get_str("assistant_paused_until", OWNER) == before_setting


# -- provider pings ----------------------------------------------------------------------


def fake_http(monkeypatch, status=200):
    seen = {"calls": 0}

    class Client:
        async def get(self, url, headers=None, **kwargs):
            seen.update(url=url, headers=headers)
            seen["calls"] += 1
            return httpx.Response(status, request=httpx.Request("GET", url), json={})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: Client())
    return seen


@pytest.mark.asyncio
async def test_each_provider_pings_its_own_cheap_endpoint(monkeypatch) -> None:
    seen = fake_http(monkeypatch)
    assert await OllamaProvider("http://o:1/", "m", 10).ping() >= 0
    assert seen["url"] == "http://o:1/api/tags"
    await OpenAIProvider("https://api.openai.com", "m", "sk-x", 10).ping()
    assert seen["url"] == "https://api.openai.com/v1/models"
    assert seen["headers"] == {"Authorization": "Bearer sk-x"}
    await AnthropicProvider("https://api.anthropic.com", "m", "sk-a", 10).ping()
    assert seen["url"] == "https://api.anthropic.com/v1/models"
    assert seen["headers"] == {"x-api-key": "sk-a", "anthropic-version": "2023-06-01"}


@pytest.mark.asyncio
async def test_a_failed_ping_raises_without_retry_and_never_trips_the_breaker(
    monkeypatch,
) -> None:
    seen = fake_http(monkeypatch, status=500)
    client = ResilientHttpClient(max_retries=3, failure_threshold=1)
    for _ in range(3):
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_once("http://x.test/health")
    assert seen["calls"] == 3  # one request per ping: no retries
    assert client.health()["available"] is True  # pings never open the circuit


# -- handlers ----------------------------------------------------------------------------


def context_for(env):
    context = MagicMock()
    context.bot_data = {
        "settings_service": env.settings_service,
        "admin_user_ids": {OWNER},
        "assistant_diagnostics": env.diag,
    }
    return context


@pytest.mark.asyncio
async def test_status_command_renders_every_line_with_icons(env) -> None:
    update = make_update(OWNER, "/status")
    await status_handlers.status_command(update, context_for(env))
    text = reply_of(update)[0]
    assert text.startswith("🩺 Состояние")
    assert "✅ База данных: доступна (sqlite, режим журнала: wal)" in text
    assert "✅ Модель ассистента: anthropic · claude-x · отвечает за 12 мс" in text
    assert "ℹ️ Эмбеддинги: bge-m3, проиндексировано сообщений: 120" in text
    assert "✅ Твои напоминания: работают; открытых задач: 0, просрочено: 0" in text
    assert "{" not in text  # every placeholder was filled


@pytest.mark.asyncio
async def test_status_command_in_english(env) -> None:
    env.settings_service.set_language(OWNER, "en")
    update = make_update(OWNER, "/status")
    await status_handlers.status_command(update, context_for(env))
    text = reply_of(update)[0]
    assert "🩺 Status" in text and "Database: reachable" in text


@pytest.mark.asyncio
async def test_repair_command_renders_actions(env) -> None:
    env.queue.names.clear()
    update = make_update(OWNER, "/repair")
    await status_handlers.repair_command(update, context_for(env))
    text = reply_of(update)[0]
    assert text.startswith("🔧 Ремонт") and "заново запланировано: assistant_heartbeat" in text
    again = make_update(OWNER, "/repair")
    await status_handlers.repair_command(again, context_for(env))
    assert "чинить нечего" in reply_of(again)[0]


@pytest.mark.asyncio
async def test_both_commands_are_owner_only_and_ignore_business_updates(env) -> None:
    env.diag.status = AsyncMock(return_value=[])
    env.diag.repair = MagicMock(return_value=[])
    handlers = (
        (status_handlers.status_command, "/status"),
        (status_handlers.repair_command, "/repair"),
    )
    for handler, text in handlers:
        await handler(make_update(STRANGER, text), context_for(env))
        business = make_update(OWNER, text)
        business.effective_message.business_connection_id = "connection"
        await handler(business, context_for(env))
        business.effective_message.reply_text.assert_not_awaited()
    env.diag.status.assert_not_awaited()
    env.diag.repair.assert_not_called()


@pytest.mark.asyncio
async def test_missing_service_and_internal_errors_answer_politely(env) -> None:
    context = context_for(env)
    context.bot_data.pop("assistant_diagnostics")
    update = make_update(OWNER, "/status")
    await status_handlers.status_command(update, context)
    assert "не сконфигурированы" in reply_of(update)[0]

    env.diag.status = AsyncMock(side_effect=RuntimeError("boom"))
    env.diag.repair = MagicMock(side_effect=RuntimeError("boom"))
    handlers = (
        (status_handlers.status_command, "/status"),
        (status_handlers.repair_command, "/repair"),
    )
    for handler, text in handlers:
        failing = make_update(OWNER, text)
        await handler(failing, context_for(env))
        assert "Не удалось собрать отчёт" in reply_of(failing)[0]


# -- locales -----------------------------------------------------------------------------


def test_every_key_the_service_can_produce_exists_in_both_locales() -> None:
    source = (ROOT / "app" / "services" / "assistant_diagnostics.py").read_text(encoding="utf-8")
    labels = set(re.findall(r'Check\(\s*"(\w+)"', source)) | {"llm_contacts", "llm_assistant"}
    details = set(re.findall(r'Check\(\s*"\w+",\s*"\w+",\s*"(\w+)"', source))
    details |= set(re.findall(r'RepairAction\(\s*"(\w+)"', source))
    assert len(details) >= 30 and len(labels) >= 9
    locales = {}
    for lang in ("ru", "en"):
        path = ROOT / "app" / "i18n" / "locales" / f"{lang}.json"
        locales[lang] = json.loads(path.read_text(encoding="utf-8"))
    for lang, data in locales.items():
        for label in labels:
            assert f"assistant.status.label.{label}" in data, (lang, label)
        for key in details:
            assert f"assistant.status.detail.{key}" in data, (lang, key)
    for key, ru_text in locales["ru"].items():
        if key.startswith("assistant.status."):
            assert key in locales["en"], key
            en_fields = re.findall(r"\{(\w+)\}", locales["en"][key])
            assert sorted(re.findall(r"\{(\w+)\}", ru_text)) == sorted(en_fields), key
    assert "/status" in locales["ru"]["help_message"]
    assert "/status" in locales["en"]["help_message"]
