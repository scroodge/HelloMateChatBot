"""Find commitments the owner made to a contact, in the owner's own messages (WI-3.8).

The bridge between the pillars (ARCHITECTURE.md §7). A contact-side service — already allowed
to read the conversation — looks only at owner-authored text (never a contact's own words; that
boundary is enforced entirely by the caller, which only ever passes an ``authored_by="owner"``
message here) for a promise made to the contact ("I'll call you back tomorrow"), and turns it
into a *proposal* for the owner to review. The assistant only ever receives an approved task
(``source="proposal"``); contact-authored text can never create a task, directly or indirectly.

Off by default (``assistant_commitment_extraction_enabled``, per owner).

Mirrors ``AssistantTaskExtractor`` (WI-3.3b) closely: a cheap pre-filter avoids a model call for
ordinary chat; the model never computes dates, only copies the time expression verbatim from the
message; the deterministic grammar resolves it; nothing is ever created without the owner
approving the resulting proposal.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from app.services.assistant_task_service import MAX_TITLE_CHARS
from app.services.assistant_time_grammar import parse_task_text
from app.services.contact_access import contact_write, work_is_current
from app.services.llm import complete_text

logger = logging.getLogger(__name__)

PURPOSE = "commitment_extraction"
MAX_MESSAGE_CHARS = 1000

_CUE = re.compile(
    r"(?<![\w])(?:перезвон\w*|позвон\w*|созвон\w*|отправл\w*|пришл\w*|напишу|напомню|занесу|"
    r"забер\w*|привезу|принесу|зайду|заеду|встрет\w*|сделаю|подготовлю|скину|обязательно"
    r"|i'?ll\s+\w+|i\s+will\s+\w+|call\s+you\s+back|get\s+back\s+to\s+you|send\s+you"
    r"|see\s+you)(?![\w])",
    re.IGNORECASE,
)
_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)

SYSTEM_PROMPT = (
    "You find a promise the account owner made to their chat correspondent, in ONE message "
    "the owner wrote. Russian or English. Decide whether the message commits the owner to do "
    "something for or with the correspondent in the future (e.g. \"I'll call you back "
    'tomorrow", "I\'ll send the file tonight"), or whether it is only conversation. '
    'Reply with ONLY one JSON object: {"is_commitment": true or false, "title": string, '
    '"when": string or null}. '
    "`title` is the thing promised: short, in the owner's language, phrased as a task for the "
    'owner (for example "send the document", not "I will send"), without the time words. '
    "`when` is the time expression copied EXACTLY as written in the message, or null when the "
    "message has none. Never invent, convert or compute dates. If unsure, set is_commitment to "
    "false."
)


@dataclass(frozen=True, slots=True)
class Commitment:
    is_commitment: bool
    title: str
    when: str | None


@dataclass(frozen=True, slots=True)
class Candidate:
    is_candidate: bool


def parse_model_output(raw: str, message: str) -> Commitment | None:
    """Validate the model's reply. ``None`` means malformed ("unclear"), never a guess."""

    match = _JSON_OBJECT.search(raw or "")
    if match is None:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("is_commitment"), bool):
        return None
    title, when = data.get("title", ""), data.get("when")
    if not isinstance(title, str) or not (when is None or isinstance(when, str)):
        return None
    title = " ".join(title.split())
    if data["is_commitment"] and not 0 < len(title) <= MAX_TITLE_CHARS:
        return None
    when = " ".join(when.split()) if isinstance(when, str) else None
    if when and when.lower() not in " ".join(message.split()).lower():
        when = None  # the model must copy the time from the message, not invent it
    return Commitment(data["is_commitment"], title, when or None)


class CommitmentExtractor:
    def __init__(self, llm_service: object) -> None:
        self.llm_service = llm_service
        self._tasks: set[asyncio.Task[None]] = set()

    @staticmethod
    def classify(text: str) -> Candidate:
        """Cheap check before any model call."""

        return Candidate(_CUE.search(text) is not None)

    async def extract(self, contact_user_id: int, text: str) -> Commitment | None:
        """Ask the model. ``None`` for malformed output; transport errors propagate."""

        message = text.strip()[:MAX_MESSAGE_CHARS]
        raw = await complete_text(
            self.llm_service,
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": message},
            ],
            purpose=PURPOSE,
            contact_user_id=contact_user_id,
        )
        commitment = parse_model_output(raw, message)
        if commitment is None:
            logger.info("Commitment extraction returned unreadable output")
        return commitment

    def schedule_proposal(
        self,
        *,
        owner_id: int,
        contact_user_id: int,
        contact_display_name: str | None,
        text: str,
        now: datetime,
        zone: ZoneInfo,
        default_time: time,
        proposals_service: Any,
    ) -> None:
        """Fire-and-forget: extract, and if found, create a review proposal. Never raises."""

        if not self.classify(text).is_candidate:
            return
        try:
            task = asyncio.create_task(
                self._propose(
                    owner_id=owner_id,
                    contact_user_id=contact_user_id,
                    contact_display_name=contact_display_name,
                    text=text,
                    now=now,
                    zone=zone,
                    default_time=default_time,
                    proposals_service=proposals_service,
                )
            )
        except RuntimeError:
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _propose(
        self,
        *,
        owner_id: int,
        contact_user_id: int,
        contact_display_name: str | None,
        text: str,
        now: datetime,
        zone: ZoneInfo,
        default_time: time,
        proposals_service: Any,
    ) -> None:
        if not work_is_current():
            return
        try:
            commitment = await self.extract(contact_user_id, text)
        except Exception:
            logger.exception("Commitment extraction failed for contact %s", contact_user_id)
            return
        if commitment is None or not commitment.is_commitment:
            return
        due = None
        if commitment.when:
            # The grammar wants a task-shaped phrase, not a bare time fragment (the same
            # combination app/handlers/tasks.py uses for AssistantTaskExtractor's `when`).
            phrase = f"{commitment.when} {commitment.title}"
            parsed = parse_task_text(phrase, now, zone, default_time, use_fallback=False)
            due = parsed.due if parsed.status == "ok" else None
        try:
            with contact_write() as allowed:
                if not allowed:
                    return
                proposals_service.propose_commitment(
                    owner_id=owner_id,
                    contact_user_id=contact_user_id,
                    contact_display_name=contact_display_name or str(contact_user_id),
                    title=commitment.title,
                    due=due,
                    owner_message=text,
                )
        except ValueError:
            logger.info(
                "Commitment proposal rejected by validation for contact %s", contact_user_id
            )
