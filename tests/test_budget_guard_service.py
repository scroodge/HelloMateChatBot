"""Per-pillar cloud LLM budget guard and usage view (WI-2.3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.database.db import Database
from app.services.budget_guard_service import (
    BUDGET_SETTING,
    NOTIFIED_SETTING,
    BudgetGuardService,
    pillar_of,
)
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock

NOW = datetime(2026, 9, 15, 12, 0, tzinfo=UTC)


def _seed(
    db: Database,
    *,
    purpose: str,
    provider: str,
    input_tokens: int,
    output_tokens: int,
    when: datetime,
    trace_id: str,
) -> None:
    db.feedback.add_generation_run(
        {
            "trace_id": trace_id,
            "user_id": 555000001,
            "suggestion_id": None,
            "purpose": purpose,
            "provider": provider,
            "model": "some-model",
            "prompt_version": "v1",
            "context_policy_version": "v1",
            "response_id": None,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_tokens": None,
            "latency_ms": 100,
            "finish_reason": "stop",
            "error_code": None,
            "fallback_chain": None,
            "created_at": when.isoformat(),
        }
    )


@pytest.fixture()
def env(tmp_path):
    with Database(f"sqlite:///{tmp_path / 'budget.db'}") as db:
        settings_service = SettingsService(db.settings, "ru", 9)
        clock = FakeClock(NOW)
        service = BudgetGuardService(
            feedback_repository=db.feedback, settings_service=settings_service, clock=clock
        )
        yield service, settings_service, clock, db


def test_pillar_of_classifies_by_purpose_prefix() -> None:
    assert pillar_of("assistant") == "assistant"
    assert pillar_of("assistant_memory_filter") == "assistant"
    assert pillar_of("assistant_task_parse") == "assistant"
    assert pillar_of("reply") == "contacts"
    assert pillar_of("facts") == "contacts"
    assert pillar_of("summary") == "contacts"


def test_usage_with_no_generation_runs_is_zero(env) -> None:
    service, *_ = env
    usage = service.usage_this_month("contacts")
    assert usage.cloud_input_tokens == 0
    assert usage.cloud_output_tokens == 0
    assert usage.cloud_calls == 0
    assert usage.budget_tokens is None
    assert usage.over_budget is False


def test_local_provider_tokens_never_count_toward_usage(env) -> None:
    service, _, _, db = env
    _seed(
        db,
        purpose="reply",
        provider="ollama",
        input_tokens=10_000,
        output_tokens=5_000,
        when=NOW,
        trace_id="t1",
    )
    usage = service.usage_this_month("contacts")
    assert usage.total_tokens == 0


def test_cloud_provider_tokens_count_by_pillar(env) -> None:
    service, _, _, db = env
    _seed(
        db,
        purpose="reply",
        provider="openai",
        input_tokens=100,
        output_tokens=50,
        when=NOW,
        trace_id="t1",
    )
    _seed(
        db,
        purpose="assistant",
        provider="anthropic",
        input_tokens=200,
        output_tokens=80,
        when=NOW,
        trace_id="t2",
    )
    contacts = service.usage_this_month("contacts")
    assistant = service.usage_this_month("assistant")
    assert (contacts.cloud_input_tokens, contacts.cloud_output_tokens, contacts.cloud_calls) == (
        100,
        50,
        1,
    )
    assert (assistant.cloud_input_tokens, assistant.cloud_output_tokens, assistant.cloud_calls) == (
        200,
        80,
        1,
    )


def test_usage_excludes_runs_from_before_this_month(env) -> None:
    service, _, _, db = env
    _seed(
        db,
        purpose="reply",
        provider="openai",
        input_tokens=1000,
        output_tokens=1000,
        when=NOW - timedelta(days=40),
        trace_id="old",
    )
    _seed(
        db,
        purpose="reply",
        provider="openai",
        input_tokens=100,
        output_tokens=100,
        when=NOW,
        trace_id="new",
    )
    usage = service.usage_this_month("contacts")
    assert usage.total_tokens == 200


def test_no_budget_configured_is_never_over_budget(env) -> None:
    service, _, _, db = env
    _seed(
        db,
        purpose="reply",
        provider="openai",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        when=NOW,
        trace_id="t1",
    )
    usage = service.usage_this_month("contacts")
    assert usage.budget_tokens is None
    assert usage.over_budget is False


def test_a_configured_budget_flags_over_budget_once_reached(env) -> None:
    service, settings_service, _, db = env
    settings_service.set_bot_setting(BUDGET_SETTING["contacts"], "100")
    _seed(
        db,
        purpose="reply",
        provider="openai",
        input_tokens=60,
        output_tokens=39,
        when=NOW,
        trace_id="t1",
    )
    assert service.usage_this_month("contacts").over_budget is False

    _seed(
        db,
        purpose="reply",
        provider="openai",
        input_tokens=1,
        output_tokens=0,
        when=NOW,
        trace_id="t2",
    )
    assert service.usage_this_month("contacts").over_budget is True


@pytest.mark.parametrize("bad", ["not a number", "0", "-5"])
def test_an_invalid_or_non_positive_budget_setting_means_unlimited(env, bad) -> None:
    service, settings_service, _, db = env
    settings_service.set_bot_setting(BUDGET_SETTING["contacts"], bad)
    _seed(
        db,
        purpose="reply",
        provider="openai",
        input_tokens=1_000_000,
        output_tokens=0,
        when=NOW,
        trace_id="t1",
    )
    usage = service.usage_this_month("contacts")
    assert usage.budget_tokens is None
    assert usage.over_budget is False


def test_pillars_have_independent_budgets(env) -> None:
    service, settings_service, _, db = env
    settings_service.set_bot_setting(BUDGET_SETTING["contacts"], "100")
    _seed(
        db,
        purpose="assistant",
        provider="openai",
        input_tokens=1_000_000,
        output_tokens=0,
        when=NOW,
        trace_id="t1",
    )
    assert service.usage_this_month("contacts").over_budget is False
    assert service.usage_this_month("assistant").over_budget is False  # no cap set for assistant


def test_usage_summary_returns_both_pillars(env) -> None:
    service, *_ = env
    summary = service.usage_summary()
    assert set(summary.keys()) == {"contacts", "assistant"}


# -- check_and_get_first_crossing: one owner notification per crossing per month -----------


def test_first_crossing_returns_usage_and_marks_the_month_notified(env) -> None:
    service, settings_service, _, db = env
    settings_service.set_bot_setting(BUDGET_SETTING["contacts"], "50")
    _seed(
        db,
        purpose="reply",
        provider="openai",
        input_tokens=60,
        output_tokens=0,
        when=NOW,
        trace_id="t1",
    )

    usage = service.check_and_get_first_crossing("contacts")

    assert usage is not None
    assert usage.over_budget is True
    assert settings_service.get_bot_setting(NOTIFIED_SETTING["contacts"]) == "2026-09"


def test_a_second_check_the_same_month_does_not_re_notify(env) -> None:
    service, settings_service, _, db = env
    settings_service.set_bot_setting(BUDGET_SETTING["contacts"], "50")
    _seed(
        db,
        purpose="reply",
        provider="openai",
        input_tokens=60,
        output_tokens=0,
        when=NOW,
        trace_id="t1",
    )

    assert service.check_and_get_first_crossing("contacts") is not None
    assert service.check_and_get_first_crossing("contacts") is None


def test_under_budget_never_notifies(env) -> None:
    service, settings_service, _, db = env
    settings_service.set_bot_setting(BUDGET_SETTING["contacts"], "1000")
    _seed(
        db,
        purpose="reply",
        provider="openai",
        input_tokens=10,
        output_tokens=0,
        when=NOW,
        trace_id="t1",
    )

    assert service.check_and_get_first_crossing("contacts") is None


def test_a_new_month_notifies_again_after_crossing_again(env) -> None:
    service, settings_service, clock, db = env
    settings_service.set_bot_setting(BUDGET_SETTING["contacts"], "50")
    _seed(
        db,
        purpose="reply",
        provider="openai",
        input_tokens=60,
        output_tokens=0,
        when=NOW,
        trace_id="t1",
    )
    assert service.check_and_get_first_crossing("contacts") is not None

    next_month = NOW.replace(month=10)
    clock.set(next_month)
    _seed(
        db,
        purpose="reply",
        provider="openai",
        input_tokens=60,
        output_tokens=0,
        when=next_month,
        trace_id="t2",
    )
    assert service.check_and_get_first_crossing("contacts") is not None
