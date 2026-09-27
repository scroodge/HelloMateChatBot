"""Standing instructions for one assistant profile (WI-3.7): add, list, delete.

A directive is scoped to a single profile (unlike memory, which is shared across all of the
owner's profiles): an "English teacher" persona and a "brainstorm" persona reasonably want
different standing instructions. Limits: a content-length cap and a per-profile count cap, both
enforced here so a runaway "add" loop cannot blow up the context budget.
"""

from __future__ import annotations

from typing import Any

from app.models.assistant_directive import AssistantDirective
from app.services.assistant_settings import Clock, SystemClock

MAX_CONTENT_CHARS = 200
MAX_DIRECTIVES_PER_PROFILE = 10


class DirectiveError(ValueError):
    """A directive could not be added (too long, or the profile is already full)."""


def _normalize(text: str) -> str:
    return " ".join(text.split())


class AssistantDirectiveService:
    def __init__(
        self,
        *,
        repository: Any,
        clock: Clock | None = None,
        max_content_chars: int = MAX_CONTENT_CHARS,
        max_per_profile: int = MAX_DIRECTIVES_PER_PROFILE,
    ) -> None:
        self.repository = repository
        self.clock = clock or SystemClock()
        self.max_content_chars = max_content_chars
        self.max_per_profile = max_per_profile

    def add(
        self, owner_id: int, profile_id: int, content: str, *, priority: int = 0
    ) -> AssistantDirective:
        text = _normalize(content)
        if not text:
            raise DirectiveError("Директива не может быть пустой.")
        if len(text) > self.max_content_chars:
            raise DirectiveError(f"Директива длиннее {self.max_content_chars} символов.")
        if self.repository.count_for_profile(owner_id, profile_id) >= self.max_per_profile:
            raise DirectiveError(
                f"У этого профиля уже {self.max_per_profile} директив — сначала удалите одну."
            )
        now = self.clock.now()
        directive_id = self.repository.insert(
            owner_id=owner_id, profile_id=profile_id, content=text, priority=priority, now=now
        )
        directive = self.repository.get(owner_id, directive_id)
        assert directive is not None  # just inserted under the same connection semantics
        return directive

    def list_for_profile(self, owner_id: int, profile_id: int) -> list[AssistantDirective]:
        return self.repository.list_for_profile(owner_id, profile_id)

    def delete(self, owner_id: int, directive_id: int) -> bool:
        return bool(self.repository.delete(owner_id, directive_id))

    def delete_all_for_owner(self, owner_id: int) -> int:
        """Every directive across every profile of this owner (WI-3.10 wipe)."""

        return self.repository.delete_for_owner(owner_id)

    @staticmethod
    def content_lines(directives: list[AssistantDirective]) -> list[str]:
        return [d.content for d in directives]
