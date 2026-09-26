"""Mini App assistant API (WI-3.6): auth, owner scoping, validation, settings whitelist."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.assistant_routes import SETTING_SPECS, create_assistant_router, validate_setting
from app.database.db import Database
from app.services.assistant_pause_service import AssistantPauseService
from app.services.assistant_settings import DEFAULTS, AssistantSettings
from app.services.assistant_task_service import AssistantTaskService
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock, FakeProfiles

BOT_TOKEN = "123456:ABC"
OWNER = 100000001
SECOND = 100000002
STRANGER = 100000009
MINSK = ZoneInfo("Europe/Minsk")


def local(y, mo, d, h, mi=0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=MINSK).astimezone(UTC)


NOW = local(2026, 9, 26, 14, 0)


def init_data(user_id: int) -> str:
    payload = {
        "user": json.dumps({"id": user_id, "first_name": "Test"}),
        "auth_date": "1710000000",
    }
    check = "\n".join(f"{key}={value}" for key, value in sorted(payload.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    payload["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(payload)


def headers(user_id: int) -> dict[str, str]:
    return {"X-Telegram-Init-Data": init_data(user_id)}


class Env:
    def __init__(self, db, client, tasks, pause, settings, clock) -> None:
        self.db, self.client, self.tasks = db, client, tasks
        self.pause, self.settings, self.clock = pause, settings, clock

    def call(self, method, path, user=OWNER, **kwargs):
        return self.client.request(
            method, f"/admin/assistant{path}", headers=headers(user), **kwargs
        )

    def create(self, title="задача", due="2026-09-27T18:00", user=OWNER, **extra):
        body = {"title": title, "due_local": due, **extra}
        response = self.call("POST", "/tasks", user=user, json=body)
        assert response.status_code == 201, response.text
        return response.json()["task"]


def build(db, admin_ids, *, dev=False, dev_user=None) -> Env:
    settings_service = SettingsService(db.settings, default_language="ru", default_greeting_hour=9)
    settings = AssistantSettings(settings_service)
    clock = FakeClock(NOW)
    tasks = AssistantTaskService(
        repository=db.assistant_tasks,
        settings=settings,
        profile_service=FakeProfiles(),
        clock=clock,
    )
    pause = AssistantPauseService(
        settings=settings, settings_service=settings_service, tasks=tasks, clock=clock
    )
    app = FastAPI()
    app.include_router(
        create_assistant_router(
            bot_token=BOT_TOKEN,
            admin_user_ids=admin_ids,
            tasks=tasks,
            pause=pause,
            settings=settings,
            settings_service=settings_service,
            action_log=db.assistant_action_log,
            mini_app_dev=dev,
            dev_user_id=dev_user,
        )
    )
    return Env(db, TestClient(app), tasks, pause, settings, clock)


@pytest.fixture()
def env(tmp_path: Path):
    with Database(f"sqlite:///{tmp_path / 'api.db'}") as db:
        yield build(db, {OWNER, SECOND})


# -- authentication ----------------------------------------------------------------------

ENDPOINTS = [
    ("GET", "/tasks"),
    ("POST", "/tasks"),
    ("GET", "/settings"),
    ("PUT", "/settings/assistant_digest_time"),
    ("POST", "/pause"),
    ("POST", "/resume"),
    ("GET", "/activity"),
]


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_every_endpoint_requires_valid_init_data(env, method, path) -> None:
    for header in ({}, {"X-Telegram-Init-Data": "user=%7B%7D&hash=deadbeef"}):
        response = env.client.request(method, f"/admin/assistant{path}", headers=header, json={})
        assert response.status_code == 401


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_a_valid_telegram_user_who_is_not_an_owner_is_refused(env, method, path) -> None:
    response = env.call(method, path, user=STRANGER, json={})
    assert response.status_code == 403


def test_an_empty_admin_list_admits_nobody(tmp_path) -> None:
    """Unlike the older admin router, an empty list must not open personal task data."""

    with Database(f"sqlite:///{tmp_path / 'empty.db'}") as db:
        strict = build(db, set())
        assert strict.call("GET", "/tasks", user=OWNER).status_code == 403


def test_dev_mode_uses_the_configured_owner_only(tmp_path) -> None:
    with Database(f"sqlite:///{tmp_path / 'dev.db'}") as db:
        dev = build(db, {OWNER}, dev=True, dev_user=OWNER)
        assert dev.client.get("/admin/assistant/tasks").status_code == 200  # no initData
        not_listed = build(db, {SECOND}, dev=True, dev_user=OWNER)
        assert not_listed.client.get("/admin/assistant/tasks").status_code == 403
        production = build(db, {OWNER}, dev=False, dev_user=OWNER)
        assert production.client.get("/admin/assistant/tasks").status_code == 401


# -- tasks -------------------------------------------------------------------------------


def test_create_converts_local_time_and_lists_it_back(env) -> None:
    task = env.create("позвонить маме", "2026-09-27T18:00", recurrence="daily")
    assert task["due_local"] == "2026-09-27T18:00" and task["recurrence"] == "daily"
    assert task["due_at"] == "2026-09-27T15:00:00+00:00"  # Minsk is UTC+3
    assert task["source"] == "miniapp" and task["status"] == "open" and not task["overdue"]

    body = env.call("GET", "/tasks").json()
    assert [t["title"] for t in body["tasks"]] == ["позвонить маме"]
    assert body["timezone"] == "Europe/Minsk"
    stored = env.tasks.get(OWNER, task["id"])
    assert stored.next_check_at == stored.due_at  # scheduled like any other task


def test_an_untimed_task_can_be_created(env) -> None:
    response = env.call("POST", "/tasks", json={"title": "когда-нибудь"})
    assert response.status_code == 201 and response.json()["task"]["due_at"] is None


@pytest.mark.parametrize(
    "body",
    [
        {"title": ""},
        {"title": "   "},
        {"title": "x" * 201},
        {"title": "ok", "due_local": "not a date"},
        {"title": "ok", "due_local": "2026-09-26T09:00"},  # already past (it is 14:00)
        {"title": "ok", "due_local": "2026-09-27T09:00+03:00"},  # owner-local, not aware
        {"title": "ok", "due_local": "2026-09-27T09:00", "recurrence": "monthly"},
        {"title": "ok", "recurrence": "daily"},  # a recurring task needs a time
    ],
)
def test_create_validation(env, body) -> None:
    response = env.call("POST", "/tasks", json=body)
    assert response.status_code == 422 and env.tasks.list_tasks(OWNER) == []


def test_scopes_today_overdue_and_all(env) -> None:
    env.create("сегодня", "2026-09-26T20:00")
    tomorrow = env.create("завтра", "2026-09-27T10:00")
    env.clock.set(local(2026, 9, 26, 21, 0))
    env.call("POST", f"/tasks/{tomorrow['id']}/complete")

    def titles(scope):
        return [t["title"] for t in env.call("GET", f"/tasks?scope={scope}").json()["tasks"]]

    assert titles("open") == ["сегодня"] and titles("today") == ["сегодня"]
    assert titles("overdue") == ["сегодня"]
    assert titles("all") == ["сегодня", "завтра"]  # by due time, closed ones included
    assert env.call("GET", "/tasks").json()["tasks"][0]["overdue"] is True


def test_edit_title_and_time(env) -> None:
    task = env.create("старое", "2026-09-27T18:00")
    body = {"title": "новое", "due_local": "2026-09-28T09:30"}
    response = env.call("PUT", f"/tasks/{task['id']}", json=body)
    assert response.status_code == 200
    edited = response.json()["task"]
    assert (edited["title"], edited["due_local"]) == ("новое", "2026-09-28T09:30")
    bad = env.call("PUT", f"/tasks/{task['id']}", json={"due_local": "2026-09-01T09:00"})
    assert bad.status_code == 422
    assert env.call("PUT", f"/tasks/{task['id']}", json={"title": ""}).status_code == 422


def test_complete_snooze_tomorrow_drop_and_already_changed(env) -> None:
    done = env.create("готово")
    assert env.call("POST", f"/tasks/{done['id']}/complete").json()["task"]["status"] == "done"
    assert env.call("POST", f"/tasks/{done['id']}/complete").status_code == 409

    snoozed = env.create("отложить")
    path = f"/tasks/{snoozed['id']}/snooze"
    response = env.call("POST", path, json={"minutes": 90})
    assert response.json()["task"]["next_check_local"] == "2026-09-26T15:30"
    assert env.call("POST", path, json={"minutes": 0}).status_code == 422
    assert env.call("POST", path, json={"minutes": 99999}).status_code == 422

    later = env.create("на завтра")
    moved = env.call("POST", f"/tasks/{later['id']}/tomorrow").json()["task"]
    assert moved["next_check_local"] == "2026-09-27T09:00"

    dropped = env.create("удалить")
    assert env.call("POST", f"/tasks/{dropped['id']}/drop").json()["task"]["status"] == "dropped"
    closed = env.call("POST", f"/tasks/{dropped['id']}/snooze", json={"minutes": 10})
    assert closed.status_code == 409


def test_recurring_done_rolls_forward_instead_of_closing(env) -> None:
    task = env.create("зарядка", "2026-09-27T07:00", recurrence="daily")
    env.clock.set(local(2026, 9, 27, 7, 30))
    result = env.call("POST", f"/tasks/{task['id']}/complete").json()["task"]
    assert result["status"] == "open" and result["due_local"] == "2026-09-28T07:00"


def test_owners_cannot_see_or_change_each_others_tasks(env) -> None:
    mine = env.create("моя", user=OWNER)
    env.create("чужая", user=SECOND)
    listed = env.call("GET", "/tasks", user=SECOND).json()["tasks"]
    assert [t["title"] for t in listed] == ["чужая"]
    for method, path, body in (
        ("PUT", f"/tasks/{mine['id']}", {"title": "взлом"}),
        ("POST", f"/tasks/{mine['id']}/complete", None),
        ("POST", f"/tasks/{mine['id']}/snooze", {"minutes": 5}),
        ("POST", f"/tasks/{mine['id']}/tomorrow", None),
        ("POST", f"/tasks/{mine['id']}/drop", None),
    ):
        response = env.call(method, path, user=SECOND, json=body)
        assert response.status_code == 404, (method, path)
    assert env.tasks.get(OWNER, mine["id"]).status == "open"
    assert env.tasks.get(OWNER, mine["id"]).title == "моя"
    assert env.call("POST", "/tasks/9999/complete").status_code == 404


# -- settings and pause ------------------------------------------------------------------


def test_settings_lists_every_whitelisted_key_with_defaults_and_status(env) -> None:
    body = env.call("GET", "/settings").json()
    assert set(body["settings"]) == set(SETTING_SPECS)
    assert body["settings"]["assistant_quiet_hours"] == {
        "value": "22:00-08:00",
        "default": "22:00-08:00",
        "type": "range",
    }
    assert body["status"]["paused_until"] is None and body["status"]["timezone"] == "Europe/Minsk"
    assert body["status"]["blocked"] is False and body["status"]["ignored_streak"] == 0


@pytest.mark.parametrize(
    ("key", "value", "stored"),
    [
        ("assistant_quiet_hours", "23:00-07:30", "23:00-07:30"),
        ("assistant_quiet_hours", "", ""),
        ("assistant_quiet_hours", " 9:00-10:00 ", "09:00-10:00"),
        ("assistant_digest_time", "21:15", "21:15"),
        ("assistant_default_time", "8:05", "08:05"),
        ("assistant_daily_notification_cap", "50", "50"),
        ("assistant_followup_interval_min", "007", "7"),
        ("assistant_heartbeat_enabled", "0", "0"),
        ("assistant_quiet_hours_allow_due", "1", "1"),
    ],
)
def test_valid_settings_are_saved_normalized_and_scoped_to_the_caller(
    env, key, value, stored
) -> None:
    response = env.call("PUT", f"/settings/{key}", json={"value": value})
    assert response.status_code == 200 and response.json() == {"key": key, "value": stored}
    assert env.settings.get_str(key, OWNER) == stored
    assert env.settings.get_str(key, SECOND) == DEFAULTS[key]  # another owner is untouched


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("assistant_quiet_hours", "banana"),
        ("assistant_quiet_hours", "22:00"),
        ("assistant_quiet_hours", "25:00-08:00"),
        ("assistant_digest_time", "9"),
        ("assistant_digest_time", "24:00"),
        ("assistant_daily_notification_cap", "0"),
        ("assistant_daily_notification_cap", "201"),
        ("assistant_daily_notification_cap", "-1"),
        ("assistant_followup_interval_min", "soon"),
        ("assistant_followup_max_attempts", "11"),
        ("assistant_backoff_factor", "6"),
        ("assistant_heartbeat_enabled", "yes"),
        ("assistant_heartbeat_enabled", "2"),
    ],
)
def test_invalid_setting_values_are_rejected_and_change_nothing(env, key, value) -> None:
    before = env.settings.get_str(key, OWNER)
    response = env.call("PUT", f"/settings/{key}", json={"value": value})
    assert response.status_code == 422 and env.settings.get_str(key, OWNER) == before


@pytest.mark.parametrize(
    "key",
    [
        "assistant_paused_until",  # has its own endpoint
        "assistant_blocked",
        "assistant_auto_paused",
        "assistant_ignored_streak",
        "assistant_last_digest_date",
        "assistant_active:100000001",
        "business_reply_mode",
        "llm_api_key",
        "no_such_key",
    ],
)
def test_only_whitelisted_settings_can_be_written(env, key) -> None:
    response = env.call("PUT", f"/settings/{key}", json={"value": "1"})
    assert response.status_code == 404
    assert env.db.settings.get_bot_setting(key) is None


def test_validate_setting_covers_every_whitelisted_key() -> None:
    samples = {"bool": "1", "int": "3", "time": "09:30", "range": "22:00-08:00"}
    for key, (kind, _low, _high) in SETTING_SPECS.items():
        assert validate_setting(key, samples[kind])


def test_pause_and_resume(env) -> None:
    response = env.call("POST", "/pause", json={"value": "2h"})
    assert response.status_code == 200
    assert response.json()["paused_until"] == "2026-09-26T13:00:00+00:00"  # 14:00 Minsk + 2 h
    status = env.call("GET", "/settings").json()["status"]
    assert status["paused_until"] == "2026-09-26T13:00:00+00:00"

    for bad in ("banana", "0m", "31d", "until 25:00", ""):
        assert env.call("POST", "/pause", json={"value": bad}).status_code == 422
    status = env.call("GET", "/settings").json()["status"]
    assert status["paused_until"] == "2026-09-26T13:00:00+00:00"  # bad input changed nothing

    env.settings.set("assistant_auto_paused", OWNER, "1")
    assert env.call("POST", "/resume").json() == {"ok": True}
    status = env.call("GET", "/settings").json()["status"]
    assert status["paused_until"] is None and status["auto_paused"] is False


def test_pause_is_per_owner(env) -> None:
    env.call("POST", "/pause", json={"value": "1d"})
    assert env.call("GET", "/settings", user=SECOND).json()["status"]["paused_until"] is None


# -- action log --------------------------------------------------------------------------


def test_activity_returns_only_the_callers_entries_newest_first_with_paging(env) -> None:
    task = env.create("с журналом")
    log = env.db.assistant_action_log
    for index in range(5):
        log.add(
            owner_id=OWNER,
            run_id=f"run{index}",
            kind="heartbeat",
            action_type="NotifyOwner",
            outcome="executed",
            now=NOW + timedelta(minutes=index),
            task_id=task["id"],
            payload={"kind": "due"},
        )
    log.add(
        owner_id=SECOND,
        run_id="other",
        kind="heartbeat",
        action_type="Defer",
        outcome="deferred:cap",
        now=NOW,
    )

    first = env.call("GET", "/activity?limit=2").json()
    assert [i["created_at"] for i in first["items"]] == [
        "2026-09-26T11:04:00+00:00",
        "2026-09-26T11:03:00+00:00",
    ]
    assert first["has_more"] is True
    head = first["items"][0]
    assert head["task_title"] == "с журналом" and head["payload"] == {"kind": "due"}

    last = env.call("GET", "/activity?limit=2&offset=4").json()
    assert len(last["items"]) == 1 and last["has_more"] is False
    everything = env.call("GET", "/activity?limit=200").json()["items"]
    assert all(item["action"] != "Defer" for item in everything)

    other = env.call("GET", "/activity", user=SECOND).json()
    assert [i["action"] for i in other["items"]] == ["Defer"]


def test_activity_page_size_is_bounded(env) -> None:
    assert env.call("GET", "/activity?limit=0").status_code == 422
    assert env.call("GET", "/activity?limit=201").status_code == 422
    assert env.call("GET", "/activity?offset=-1").status_code == 422


# -- Mini App page -----------------------------------------------------------------------


def test_the_mini_app_inline_script_is_valid_javascript(tmp_path) -> None:
    """Project rule for Mini App edits: `node --check` on the extracted inline script."""

    import re
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    html = (Path(__file__).resolve().parent.parent / "app" / "web" / "index.html").read_text(
        encoding="utf-8"
    )
    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
    assert scripts
    script_path = tmp_path / "inline.js"
    script_path.write_text(scripts[0], encoding="utf-8")
    result = subprocess.run([node, "--check", str(script_path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_the_tasks_tab_is_wired_into_the_page() -> None:
    html = (Path(__file__).resolve().parent.parent / "app" / "web" / "index.html").read_text(
        encoding="utf-8"
    )
    assert 'data-page="tasks"' in html and 'id="page-tasks"' in html
    assert "if (name === 'tasks')" in html and "/admin/assistant" in html
    # Dynamic text is escaped before it reaches innerHTML.
    assert "escHtml(t.title)" in html
