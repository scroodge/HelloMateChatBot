"""Export and full wipe of the owner's assistant data (WI-3.10, task runs added in WI-3.12).

Export gathers everything the owner has built inside the assistant pillar — profiles, tasks,
memories, directives, the action log, recurring-task run history and each profile's own
conversation history — into one JSON document. Wipe deletes everything **except the profiles
themselves** (the personas survive; only their tasks, memories, directives, action log, task
runs and conversation history are cleared) — the spec's original five plus task runs, which did
not exist yet when that list was written.

Both are strictly scoped to one owner's own assistant rows. Conversation history is read and
cleared through the assistant-only guarded methods of ``MemoryService``
(:mod:`app.services.assistant_scope`), so this can never reach a contact's data; contact rows have
no code path here at all.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

EXPORT_MESSAGE_CAP = 5000
EXPORT_MEMORY_CAP = 5000
EXPORT_ACTION_LOG_CAP = 5000
EXPORT_TASK_RUN_CAP = 5000


@dataclass(frozen=True, slots=True)
class WipeSummary:
    """How much was removed, so the owner sees the wipe actually did something."""

    tasks: int
    memories: int
    directives: int
    action_log: int
    profiles_reset: int  # profiles whose conversation history was cleared
    task_runs: int = 0  # WI-3.12; defaults to 0 so an older caller's construction still works


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes):
        return None  # never export a raw embedding vector; it is not human data
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def to_json(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default).encode("utf-8")


class AssistantDataService:
    def __init__(
        self,
        *,
        assistant_service: Any,
        task_service: Any,
        memory_service_assistant: Any,
        conversation_memory_service: Any,
        directive_service: Any,
        action_log: Any,
        task_runs: Any | None = None,
    ) -> None:
        self.assistant_service = assistant_service
        self.task_service = task_service
        self.memory_service = memory_service_assistant
        self.conversation_memory_service = conversation_memory_service
        self.directive_service = directive_service
        self.action_log = action_log
        self.task_runs = task_runs

    def export(self, owner_id: int) -> dict[str, Any]:
        """Everything about this owner's assistant use, as one JSON-ready dict."""

        profiles = self.assistant_service.list_profiles(owner_id)
        history: dict[str, dict[str, Any]] = {}
        directives_by_profile: dict[str, list[dict[str, Any]]] = {}
        for profile in profiles:
            if profile.id is None:
                continue
            key = self.assistant_service.memory_key(profile.id)
            messages = self.conversation_memory_service.messages_slice(
                key, offset=0, limit=EXPORT_MESSAGE_CAP + 1
            )
            history[profile.name] = {
                "messages": [asdict(m) for m in messages[:EXPORT_MESSAGE_CAP]],
                "truncated": len(messages) > EXPORT_MESSAGE_CAP,
            }
            directives_by_profile[profile.name] = [
                asdict(d) for d in self.directive_service.list_for_profile(owner_id, profile.id)
            ]

        tasks = self.task_service.list_tasks(owner_id, include_closed=True)
        memories = self.memory_service.list_memories(owner_id, limit=EXPORT_MEMORY_CAP)
        log_entries = self.action_log.list_for_owner(owner_id, limit=EXPORT_ACTION_LOG_CAP)
        runs = (
            self.task_runs.list_for_owner(owner_id, limit=EXPORT_TASK_RUN_CAP)
            if self.task_runs is not None
            else []
        )

        return {
            "exported_at": datetime.now(UTC).isoformat(),
            "owner_id": owner_id,
            "profiles": [asdict(p) for p in profiles],
            "directives": directives_by_profile,
            "tasks": [asdict(t) for t in tasks],
            "memories": {
                "items": [asdict(m) for m in memories],
                "truncated": len(memories) >= EXPORT_MEMORY_CAP,
            },
            "action_log": {
                "items": [asdict(e) for e in log_entries],
                "truncated": len(log_entries) >= EXPORT_ACTION_LOG_CAP,
            },
            "task_runs": {
                "items": [asdict(r) for r in runs],
                "truncated": len(runs) >= EXPORT_TASK_RUN_CAP,
            },
            "conversation_history": history,
        }

    def wipe(self, owner_id: int) -> WipeSummary:
        """Clear tasks, memories, directives, the action log and every profile's history.

        The profiles themselves (name and persona) are kept; only their data is cleared.
        """

        profiles = self.assistant_service.list_profiles(owner_id)
        for profile in profiles:
            if profile.id is not None:
                key = self.assistant_service.memory_key(profile.id)
                self.conversation_memory_service.clear_assistant_history(key)

        return WipeSummary(
            tasks=self.task_service.repository.delete_all_for_owner(owner_id),
            memories=self.memory_service.forget_all(owner_id),
            directives=self.directive_service.delete_all_for_owner(owner_id),
            action_log=self.action_log.delete_for_owner(owner_id),
            profiles_reset=sum(1 for p in profiles if p.id is not None),
            task_runs=(
                self.task_runs.delete_all_for_owner(owner_id) if self.task_runs is not None else 0
            ),
        )
