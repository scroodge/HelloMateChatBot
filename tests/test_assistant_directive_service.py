"""Assistant directives (WI-3.7): add/list/delete, limits, per-profile isolation."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.database.db import Database
from app.models.assistant_directive import AssistantDirective
from app.services.assistant_directive_service import (
    MAX_CONTENT_CHARS,
    MAX_DIRECTIVES_PER_PROFILE,
    AssistantDirectiveService,
    DirectiveError,
)
from tests.test_assistant_tasks import FakeClock

OWNER = 100000001
OTHER = 100000002
NOW = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)


@pytest.fixture()
def env(tmp_path):
    with Database(f"sqlite:///{tmp_path / 'directives.db'}") as db:
        clock = FakeClock(NOW)
        service = AssistantDirectiveService(repository=db.assistant_directives, clock=clock)
        yield service, clock, db


# -- add -----------------------------------------------------------------------------------


def test_add_stores_a_directive_for_this_profile(env) -> None:
    service, _, _ = env
    directive = service.add(OWNER, 7, "  Отвечай  кратко ")
    assert directive.owner_id == OWNER and directive.profile_id == 7
    assert directive.content == "Отвечай кратко"  # whitespace collapsed
    assert directive.priority == 0 and directive.created_at == NOW


def test_add_rejects_empty_content(env) -> None:
    service, _, _ = env
    with pytest.raises(DirectiveError):
        service.add(OWNER, 7, "   ")


def test_add_rejects_content_over_the_length_cap(env) -> None:
    service, _, _ = env
    with pytest.raises(DirectiveError):
        service.add(OWNER, 7, "x" * (MAX_CONTENT_CHARS + 1))
    service.add(OWNER, 7, "x" * MAX_CONTENT_CHARS)  # exactly at the cap is fine


def test_add_enforces_a_per_profile_cap(env) -> None:
    service, _, db = env
    for i in range(MAX_DIRECTIVES_PER_PROFILE):
        service.add(OWNER, 7, f"директива {i}")
    with pytest.raises(DirectiveError):
        service.add(OWNER, 7, "одна лишняя")
    assert db.assistant_directives.count_for_profile(OWNER, 7) == MAX_DIRECTIVES_PER_PROFILE


def test_the_cap_is_per_profile_not_per_owner(env) -> None:
    service, _, _ = env
    for i in range(MAX_DIRECTIVES_PER_PROFILE):
        service.add(OWNER, 7, f"директива {i}")
    assert service.add(OWNER, 8, "другой профиль").profile_id == 8  # a different profile: fine


# -- list / isolation ------------------------------------------------------------------------


def test_list_for_profile_orders_by_priority_then_insertion(env) -> None:
    service, _, _ = env
    low = service.add(OWNER, 7, "низкий приоритет", priority=0)
    high = service.add(OWNER, 7, "высокий приоритет", priority=5)
    assert [d.id for d in service.list_for_profile(OWNER, 7)] == [high.id, low.id]


def test_directives_never_cross_profiles_or_owners(env) -> None:
    service, _, _ = env
    service.add(OWNER, 7, "для профиля 7")
    service.add(OWNER, 8, "для профиля 8")
    service.add(OTHER, 7, "чужого владельца")  # same profile_id number, different owner
    assert [d.content for d in service.list_for_profile(OWNER, 7)] == ["для профиля 7"]
    assert [d.content for d in service.list_for_profile(OWNER, 8)] == ["для профиля 8"]
    assert [d.content for d in service.list_for_profile(OTHER, 7)] == ["чужого владельца"]


def test_list_for_an_unused_profile_is_empty(env) -> None:
    service, _, _ = env
    assert service.list_for_profile(OWNER, 999) == []


# -- delete ----------------------------------------------------------------------------------


def test_delete_removes_the_directive(env) -> None:
    service, _, _ = env
    directive = service.add(OWNER, 7, "временная")
    assert service.delete(OWNER, directive.id) is True
    assert service.list_for_profile(OWNER, 7) == []
    assert service.delete(OWNER, directive.id) is False  # already gone


def test_delete_respects_owner_isolation(env) -> None:
    service, _, _ = env
    directive = service.add(OWNER, 7, "моя")
    assert service.delete(OTHER, directive.id) is False
    assert [d.content for d in service.list_for_profile(OWNER, 7)] == ["моя"]


def test_delete_all_for_owner_clears_every_profile_but_not_other_owners(env) -> None:
    service, _, _ = env
    service.add(OWNER, 7, "профиль 7")
    service.add(OWNER, 8, "профиль 8")
    service.add(OTHER, 7, "чужая")
    assert service.delete_all_for_owner(OWNER) == 2
    assert service.list_for_profile(OWNER, 7) == [] and service.list_for_profile(OWNER, 8) == []
    assert [d.content for d in service.list_for_profile(OTHER, 7)] == ["чужая"]


# -- formatting --------------------------------------------------------------------------


def test_content_lines_returns_just_the_text() -> None:
    directives = [
        AssistantDirective(1, OWNER, 7, "первая", 0, NOW, NOW),
        AssistantDirective(2, OWNER, 7, "вторая", 0, NOW, NOW),
    ]
    assert AssistantDirectiveService.content_lines(directives) == ["первая", "вторая"]
