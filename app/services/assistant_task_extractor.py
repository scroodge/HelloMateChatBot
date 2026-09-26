"""Find tasks in free-form assistant-chat messages with the model (WI-3.3b).

Used only inside an active assistant chat, for messages that carry no trigger phrase
("завтра в 9 отвезти Варю на анализы"). The model never computes dates: it decides *whether*
the message is a task and copies the title and the time expression verbatim. The resolved time
comes from the deterministic grammar, and the owner always confirms the draft.

Guards against a wrong or hostile model output:
- a cheap pre-filter (a time expression the grammar can read, or an intent cue) decides whether
  the model is asked at all, so ordinary chat costs no extra call;
- the output must be one JSON object of the expected shape, otherwise it is "unclear";
- the ``when`` text must literally occur in the owner's message, otherwise it is dropped and the
  bot asks for the time instead of trusting an invented one.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, time
from zoneinfo import ZoneInfo

from app.services.assistant_task_service import MAX_TITLE_CHARS
from app.services.assistant_time_grammar import parse_task_text
from app.services.llm import complete_text

logger = logging.getLogger(__name__)

PURPOSE = "assistant_task_parse"
MAX_MESSAGE_CHARS = 1000

_CUE = re.compile(
    r"(?<![\w])(?:надо|нужно|не\s+забыть|не\s+забудь|запиши|добавь\s+задач\w*|напомин\w*"
    r"|remind|reminder|to-?do|need\s+to|have\s+to|don'?t\s+forget)(?![\w])",
    re.IGNORECASE,
)
_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)

SYSTEM_PROMPT = (
    "You find reminders and tasks in one chat message. The user writes Russian or English. "
    "Decide whether the message asks to remember, remind about, or schedule something in the "
    "future (a task), or whether it is only conversation or a question. "
    'Reply with ONLY one JSON object: {"is_task": true or false, "title": string, '
    '"when": string or null}. '
    "`title` is the thing to do: short, in the user's language, without the time words. "
    "`when` is the time expression copied EXACTLY as written in the message "
    '(for example "завтра в 9 утра"), or null when the message has none. '
    "Never invent, convert or compute dates. If you are not sure, set is_task to false."
)


@dataclass(frozen=True, slots=True)
class Extraction:
    is_task: bool
    title: str
    when: str | None


@dataclass(frozen=True, slots=True)
class Candidate:
    """The pre-filter verdict. ``strong`` means the grammar already read a time expression."""

    is_candidate: bool
    strong: bool


def parse_model_output(raw: str, message: str) -> Extraction | None:
    """Validate the model's reply. ``None`` means malformed ("unclear"), never a guess."""

    match = _JSON_OBJECT.search(raw or "")
    if match is None:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("is_task"), bool):
        return None
    title, when = data.get("title", ""), data.get("when")
    if not isinstance(title, str) or not (when is None or isinstance(when, str)):
        return None
    title = " ".join(title.split())
    if data["is_task"] and not 0 < len(title) <= MAX_TITLE_CHARS:
        return None
    when = " ".join(when.split()) if isinstance(when, str) else None
    if when and when.lower() not in " ".join(message.split()).lower():
        when = None  # the model must copy the time from the message, not invent it
    return Extraction(data["is_task"], title, when or None)


class AssistantTaskExtractor:
    def __init__(self, llm_service: object) -> None:
        self.llm_service = llm_service

    @staticmethod
    def classify(text: str, now: datetime, zone: ZoneInfo, default_time: time) -> Candidate:
        """Cheap check before any model call."""

        parsed = parse_task_text(text, now, zone, default_time, use_fallback=False)
        strong = parsed.status != "none"
        return Candidate(strong or _CUE.search(text) is not None, strong)

    async def extract(self, owner_id: int, text: str) -> Extraction | None:
        """Ask the model. ``None`` for malformed output; transport errors propagate."""

        message = text.strip()[:MAX_MESSAGE_CHARS]
        raw = await complete_text(
            self.llm_service,
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": message},
            ],
            purpose=PURPOSE,
            contact_user_id=owner_id,
        )
        extraction = parse_model_output(raw, message)
        if extraction is None:
            logger.info("Task extraction returned unreadable output for an owner message")
        return extraction
