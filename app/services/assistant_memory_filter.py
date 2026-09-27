"""The write filter for assistant memory (WI-1.3): what is worth remembering, and what never is.

Three layers, cheapest first, and any doubt means "skip":

1. rules (``assistant_memory_rules``): secrets, commands, tasks, chatter, questions never reach
   the model;
2. a local-model evaluator that answers one JSON object; the answer is parsed strictly and checked
   again in code (no secret, no task, a plausible length, and the fact must be about words the
   owner actually wrote, so an invented fact is dropped);
3. similarity dedup, which lives in ``AssistantMemoryService.remember``.

Only the owner's own messages in the assistant chat are ever evaluated. Nothing here can raise
into the chat: an unreachable model or unreadable answer is a skip.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from app.models.assistant_memory import CATEGORIES, PERMANENCE
from app.services.assistant_memory_rules import is_task_like, looks_secret, skip_reason
from app.services.assistant_memory_service import AssistantMemoryService, RememberResult
from app.services.assistant_settings import AssistantSettings
from app.services.llm import complete_text

logger = logging.getLogger(__name__)

PURPOSE = "assistant_memory_filter"
MAX_FACT_CHARS = 200
STEM_LENGTH = 4

SYSTEM_PROMPT = (
    "You decide whether ONE message from the owner of a personal assistant contains a durable "
    "fact about the owner worth remembering for months: family and people close to them, "
    "preferences, habits, routines, goals, important personal facts. The message is Russian or "
    "English. "
    "Do NOT store: greetings, thanks, small talk, one-off events or moods, questions, requests "
    "for help, tasks or reminders (those belong in Tasks), bug reports, self-criticism or "
    "frustration, opinions about the assistant, passwords, keys, tokens, card or document "
    "numbers, and private details about other people that the owner did not need to share. "
    "Reply with ONLY one JSON object: "
    '{"store": true or false, "content": string, "category": string, "permanence": string}. '
    "`content` is one short self-contained sentence in the owner's language, about the owner, "
    "using only words and facts from the message. `category` is one of: "
    + ", ".join(CATEGORIES)
    + '. `permanence` is "permanent" for lasting facts (family, allergies, long-term '
    'preferences) and "transient" for things that may change. If you are not sure, set store to '
    "false."
)

_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_EXPLICIT = re.compile(
    r"^\s*(?:запомни(?:те)?|запиши\s+в\s+память|remember)(?!\w)(?!\s+to\b)"
    r"\s*[,:—-]?\s*(?:(?:что|that)\s+)?(?P<payload>.+)$",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class Verdict:
    store: bool
    content: str = ""
    category: str | None = None
    permanence: str = "transient"
    reason: str = ""


def extract_explicit(text: str) -> str | None:
    """The fact after an explicit "запомни ..." / "remember that ...", or ``None``.

    "remember to call mom" and "запомни" followed by a reminder are tasks, not facts.
    """

    match = _EXPLICIT.match(text)
    if match is None:
        return None
    payload = " ".join(match.group("payload").split()).strip(" .")
    if not payload or is_task_like(payload):
        return None
    return payload


def _stems(text: str) -> set[str]:
    return {
        word.casefold()[:STEM_LENGTH] for word in _WORD.findall(text) if len(word) >= STEM_LENGTH
    }


def parse_model_output(raw: str, message: str) -> Verdict:
    """Validate the evaluator's reply. Anything unreadable or unsafe is a skip, never a guess."""

    match = _JSON_OBJECT.search(raw or "")
    if match is None:
        return Verdict(False, reason="unclear")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return Verdict(False, reason="unclear")
    if not isinstance(data, dict) or not isinstance(data.get("store"), bool):
        return Verdict(False, reason="unclear")
    if not data["store"]:
        return Verdict(False, reason="model_skip")

    content, category = data.get("content"), data.get("category")
    permanence = data.get("permanence", "transient")
    if not isinstance(content, str) or not isinstance(permanence, str):
        return Verdict(False, reason="unclear")
    content = " ".join(content.split())
    if not 0 < len(content) <= MAX_FACT_CHARS:
        return Verdict(False, reason="bad_content")
    if looks_secret(content):
        return Verdict(False, reason="secret")
    if is_task_like(content):
        return Verdict(False, reason="task")
    if not _stems(content) & _stems(message):
        return Verdict(False, reason="not_grounded")  # a fact the owner never wrote
    if permanence not in PERMANENCE:
        permanence = "transient"
    return Verdict(
        True,
        content=content,
        category=category if isinstance(category, str) and category in CATEGORIES else None,
        permanence=permanence,
    )


class AssistantMemoryFilter:
    def __init__(self, llm_service: object) -> None:
        self.llm_service = llm_service

    async def evaluate(self, owner_id: int, message: str) -> Verdict:
        reason = skip_reason(message)
        if reason is not None:
            return Verdict(False, reason=reason)
        text = " ".join(message.split())
        try:
            raw = await complete_text(
                self.llm_service,
                [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": text},
                ],
                purpose=PURPOSE,
                contact_user_id=owner_id,
            )
        except Exception:
            logger.warning("Assistant memory filter: the model is unavailable", exc_info=True)
            return Verdict(False, reason="model_error")
        return parse_model_output(raw, text)


class AssistantMemoryCapture:
    """Automatic capture: filter, then write. Explicit "remember" writes go straight through."""

    def __init__(
        self,
        *,
        memory: AssistantMemoryService,
        memory_filter: AssistantMemoryFilter,
        settings: AssistantSettings,
    ) -> None:
        self.memory = memory
        self.filter = memory_filter
        self.settings = settings

    def capture_enabled(self, owner_id: int) -> bool:
        return self.settings.get_bool("assistant_memory_capture_enabled", owner_id)

    def notify_enabled(self, owner_id: int) -> bool:
        return self.settings.get_bool("assistant_memory_notify", owner_id)

    def set_capture(self, owner_id: int, enabled: bool) -> None:
        self.settings.set("assistant_memory_capture_enabled", owner_id, "1" if enabled else "0")

    async def auto_capture(self, owner_id: int, message: str) -> RememberResult | None:
        """The stored memory for a message worth keeping; ``None`` for everything else."""

        if not self.capture_enabled(owner_id):
            return None
        try:
            verdict = await self.filter.evaluate(owner_id, message)
            if not verdict.store:
                logger.debug("Assistant memory: skipped (%s)", verdict.reason)
                return None
            result = await self.memory.remember(
                owner_id,
                verdict.content,
                source="auto_captured",
                permanence=verdict.permanence,
                category=verdict.category,
            )
        except Exception:
            logger.exception("Assistant memory capture failed for owner %s", owner_id)
            return None
        return result if result.stored else None

    async def remember_explicit(self, owner_id: int, text: str) -> RememberResult:
        """An explicit request: permanent and user-confirmed, the strongest source."""

        return await self.memory.remember(
            owner_id, text, source="user_confirmed", permanence="permanent"
        )
