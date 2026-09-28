"""Owner personal-assistant mode.

A separate, owner-only conversational mode in the bot's direct chat. Unlike
the Business companion (which drafts replies to contacts), this lets the owner
talk to the bot as a personal assistant under a chosen persona (e.g. an English
teacher).

Key isolation guarantee: each assistant profile keeps its conversation under a
dedicated negative memory key (``-(BASE + profile_id)``), so assistant chatter
never lands in any contact's memory, facts, style, or recall. Telegram user ids
are positive, so the negative namespace can never collide with a real contact.
"""

from __future__ import annotations

import logging
import re

from app.database.repositories.assistant import AssistantProfilesRepository
from app.models.assistant import AssistantProfile
from app.services.assistant_context import AssistantContextCompiler
from app.services.assistant_directive_service import AssistantDirectiveService
from app.services.assistant_history_service import AssistantHistoryService
from app.services.assistant_memory_service import AssistantMemoryService
from app.services.assistant_scope import ASSISTANT_KEY_BASE, assistant_key
from app.services.assistant_settings import Clock, SystemClock
from app.services.assistant_task_service import AssistantTaskService
from app.services.llm import LLMService, complete_text
from app.services.memory_service import MemoryService
from app.services.rag_service import RAGService
from app.services.reply_service import _sanitize_reply
from app.services.settings_service import SettingsService
from app.services.web_search_service import WebSearchService, needs_search

logger = logging.getLogger(__name__)

# Negative + large so assistant memory keys never collide with real (positive)
# Telegram user ids used for contacts.
_MEMORY_BASE = ASSISTANT_KEY_BASE

# Validation bounds for profile name / persona.
_NAME_RE = re.compile(r"^[a-zA-Zа-яёА-ЯЁ0-9 _-]{1,30}$")
MAX_PERSONA_CHARS = 2000
MIN_RECALL_WORDS = 2


def _active_key(owner_id: int) -> str:
    return f"assistant_active:{owner_id}"


class AssistantService:
    """Manage owner assistant profiles, active state, and reply generation."""

    def __init__(
        self,
        *,
        repository: AssistantProfilesRepository,
        memory_service: MemoryService,
        llm_service: LLMService,
        settings_service: SettingsService,
        enabled: bool = True,
    ) -> None:
        self.repository = repository
        self.memory_service = memory_service
        self.llm_service = llm_service
        self.settings_service = settings_service
        self.enabled = enabled
        self.context_compiler: AssistantContextCompiler | None = None
        self.task_service: AssistantTaskService | None = None
        self.clock: Clock = SystemClock()
        self.memory: AssistantMemoryService | None = None
        self.history: AssistantHistoryService | None = None
        self.search: WebSearchService | None = None
        self.directives: AssistantDirectiveService | None = None
        self.notes: RAGService | None = None

    def attach_memory(self, memory: AssistantMemoryService) -> None:
        """Give replies the owner's remembered facts (WI-1.3); needs ``attach_context`` too."""

        self.memory = memory

    def attach_history(self, history: AssistantHistoryService) -> None:
        """Index each turn for later search (WI-1.4, ``/history search|expand``)."""

        self.history = history

    def attach_search(self, search: WebSearchService) -> None:
        """Give replies fresh web facts for a direct lookup (WI-3.16, ADR 0006)."""

        self.search = search

    def attach_directives(self, directives: AssistantDirectiveService) -> None:
        """Compile the active profile's standing instructions into every reply (WI-3.7)."""

        self.directives = directives

    def attach_notes(self, notes: RAGService) -> None:
        """Give replies the owner's own /remember notes (WI-3.13, the same store the contact
        pillar already reads: a note is saved under the owner's own Telegram id).
        """

        self.notes = notes

    def attach_context(
        self,
        compiler: AssistantContextCompiler,
        task_service: AssistantTaskService,
        clock: Clock | None = None,
    ) -> None:
        """Turn on compiled context (time, rules, open tasks, later memory).

        Without it the assistant keeps sending only the persona and the recent window.
        """

        self.context_compiler = compiler
        self.task_service = task_service
        self.clock = clock or self.clock

    # ------------------------------------------------------------------
    # Memory key
    # ------------------------------------------------------------------

    @staticmethod
    def memory_key(profile_id: int) -> int:
        return assistant_key(profile_id)

    # ------------------------------------------------------------------
    # Profiles
    # ------------------------------------------------------------------

    def list_profiles(self, owner_id: int) -> list[AssistantProfile]:
        return self.repository.list_profiles(owner_id)

    def create_or_update(self, owner_id: int, name: str, persona: str) -> AssistantProfile:
        name = name.strip()
        persona = persona.strip()
        if not _NAME_RE.match(name):
            raise ValueError("Имя профиля: буквы/цифры/пробел/_/-, до 30 символов.")
        if not persona:
            raise ValueError("Опиши персону (системный промпт).")
        if len(persona) > MAX_PERSONA_CHARS:
            raise ValueError(f"Персона должна быть ≤ {MAX_PERSONA_CHARS} символов.")
        return self.repository.upsert(owner_id, name, persona)

    def delete(self, owner_id: int, name: str) -> bool:
        profile = self.repository.get_by_name(owner_id, name.strip())
        if profile is None:
            return False
        # If the deleted profile was active, turn the assistant off.
        active = self.active_profile(owner_id)
        if active is not None and active.id == profile.id:
            self.set_active(owner_id, None)
        if profile.id is not None:
            self.memory_service.clear_messages(self.memory_key(profile.id))
        self.repository.delete(owner_id, name.strip())
        return True

    # ------------------------------------------------------------------
    # Active state
    # ------------------------------------------------------------------

    def active_profile(self, owner_id: int) -> AssistantProfile | None:
        raw = self.settings_service.get_bot_setting(_active_key(owner_id), "")
        if not raw:
            return None
        try:
            profile_id = int(raw)
        except ValueError:
            return None
        return self.repository.get_by_id(profile_id)

    def is_active(self, owner_id: int) -> bool:
        return self.enabled and self.active_profile(owner_id) is not None

    def set_active(self, owner_id: int, profile_id: int | None) -> None:
        self.settings_service.set_bot_setting(
            _active_key(owner_id), "" if profile_id is None else str(profile_id)
        )

    def activate_by_name(self, owner_id: int, name: str) -> AssistantProfile | None:
        profile = self.repository.get_by_name(owner_id, name.strip())
        if profile is None or profile.id is None:
            return None
        self.set_active(owner_id, profile.id)
        return profile

    def reset_history(self, owner_id: int) -> bool:
        profile = self.active_profile(owner_id)
        if profile is None or profile.id is None:
            return False
        self.memory_service.clear_messages(self.memory_key(profile.id))
        return True

    # ------------------------------------------------------------------
    # Reply
    # ------------------------------------------------------------------

    async def _memory_lines(self, owner_id: int, user_message: str) -> list[str]:
        """Remembered facts for this message. Never raises: memory must not break the chat."""

        if self.memory is None:
            return []
        # One word is too little to search by meaning: the permanent facts still come back.
        query = user_message if len(user_message.split()) >= MIN_RECALL_WORDS else ""
        try:
            return self.memory.context_lines(await self.memory.recall(owner_id, query))
        except Exception:
            logger.exception("Assistant memory recall failed for owner %s", owner_id)
            return []

    async def _search_lines(self, owner_id: int, user_message: str) -> list[str]:
        """Fresh web facts, only when the owner directly asked to look something up.

        Never raises: an unconfigured, filtered-out or failed search is simply empty.
        """

        if self.search is None or not self.search.enabled or not needs_search(user_message):
            return []
        try:
            return self.search.context_lines(await self.search.search(user_message))
        except Exception:
            logger.exception("Assistant web search failed for owner %s", owner_id)
            return []

    async def _notes_lines(self, owner_id: int, user_message: str) -> list[str]:
        """Matching /remember notes, split into one bullet per chunk. Never raises."""

        if self.notes is None or len(user_message.split()) < MIN_RECALL_WORDS:
            return []
        try:
            text = await self.notes.retrieve_context(owner_id, user_message)
        except Exception:
            logger.exception("Assistant notes lookup failed for owner %s", owner_id)
            return []
        return [line for line in text.split("\n") if line.strip()]

    def _directive_lines(self, owner_id: int, profile_id: int) -> list[str]:
        """This profile's own standing instructions. Never raises."""

        if self.directives is None:
            return []
        try:
            return self.directives.content_lines(
                self.directives.list_for_profile(owner_id, profile_id)
            )
        except Exception:
            logger.exception("Assistant directives lookup failed for owner %s", owner_id)
            return []

    def _system_messages(
        self,
        owner_id: int,
        persona: str,
        history: list[dict[str, str]],
        memories: list[str] | None = None,
        search_results: list[str] | None = None,
        directives: list[str] | None = None,
        notes: list[str] | None = None,
    ) -> tuple[list[dict[str, str]], dict[str, str]]:
        """The system messages for one reply, plus the prompt versions to record in the trace."""

        if self.context_compiler is None or self.task_service is None:
            return [{"role": "system", "content": persona}], {}
        try:
            zone = self.task_service.owner_zone(owner_id)
            context = self.context_compiler.compile(
                persona=persona,
                now=self.clock.now(),
                zone=zone,
                open_tasks=self.task_service.list_tasks(owner_id),
                memories=memories or (),
                search_results=search_results or (),
                directives=directives or (),
                notes=notes or (),
                live_messages=history,
            )
        except Exception:  # never let context assembly break the chat: fall back to the persona
            logger.exception("Assistant context compilation failed for owner %s", owner_id)
            return [{"role": "system", "content": persona}], {}
        return list(context.system_messages), {
            "prompt_version": context.prompt_version,
            "context_policy_version": context.context_policy_version,
        }

    async def reply(self, owner_id: int, user_message: str) -> str | None:
        """Generate an assistant reply for the active profile, or None.

        Records both the user message and the reply into the profile's isolated
        memory so the conversation persists across turns.
        """
        if not self.enabled:
            return None
        profile = self.active_profile(owner_id)
        if profile is None or profile.id is None:
            return None

        key = self.memory_key(profile.id)
        history = self.memory_service.as_chat_messages(key)
        memories = await self._memory_lines(owner_id, user_message)
        search_results = await self._search_lines(owner_id, user_message)
        directives = self._directive_lines(owner_id, profile.id)
        notes = await self._notes_lines(owner_id, user_message)
        system_messages, versions = self._system_messages(
            owner_id, profile.persona, history, memories, search_results, directives, notes
        )
        messages = [*system_messages, *history, {"role": "user", "content": user_message}]
        try:
            reply = _sanitize_reply(
                await complete_text(
                    self.llm_service,
                    messages,
                    purpose="assistant",
                    contact_user_id=owner_id,
                    **versions,
                )
            )
        except Exception:
            logger.exception("Assistant reply failed for owner %s", owner_id)
            return None

        # Persist the exchange (user then assistant) into the isolated thread.
        self.memory_service.record_user_message(key, user_message)
        self.memory_service.record_assistant_message(key, reply, authored_by="bot")
        if self.history is not None:
            try:
                self.history.schedule_index(key)
            except Exception:  # indexing is a background nicety, never worth failing the reply
                logger.exception(
                    "Could not schedule assistant history indexing for owner %s", owner_id
                )
        return reply
