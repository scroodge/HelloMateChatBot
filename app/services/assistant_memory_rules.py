"""Deterministic first layer of the assistant memory write filter (WI-1.3).

Pure functions, no model and no I/O. They decide what must NEVER reach memory whatever the model
says: secrets, commands, tasks and reminders (they belong in Tasks), greetings and chatter, and
questions. ``looks_secret`` also guards explicit "remember ..." requests and the model's own
output, so a misbehaving evaluator cannot store a password.
"""

from __future__ import annotations

import re

MIN_WORDS = 3
MIN_CHARS = 12
MAX_MESSAGE_CHARS = 1000

_SECRET_WORDS = re.compile(
    r"(?<!\w)(?:парол\w*|password|passwd|(?:pin|пин)[\s-]?код\w*|pin\s+code|cvv|cvc|токен\w*|token"
    r"|api[\s_-]?key|секретн\w+\s+ключ\w*|secret\s+key|seed\s+phrase|сид[\s-]?фраз\w*"
    r"|private\s+key|приватн\w+\s+ключ\w*|одноразов\w+\s+код\w*|otp)(?!\w)",
    re.IGNORECASE,
)
_SECRET_SHAPES = (
    re.compile(r"(?<![\w-])(?:sk|pk|ghp|gho|xox[abp]|AKIA)[-_A-Za-z0-9]{16,}"),
    re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)"),  # a card-like run of 13-19 digits
    re.compile(r"(?<![\w/+=-])[A-Za-z0-9+/_=-]{32,}(?![\w/+=-])"),  # a long random-looking token
    re.compile(r"(?<![A-Z0-9])[A-Z]{2}\d{2}[A-Z0-9]{11,30}(?![A-Z0-9])"),  # an IBAN
)
_TASK_CUE = re.compile(
    r"(?<!\w)(?:напомн\w*|remind\w*|не\s+забыть|не\s+забудь|don'?t\s+forget|to-?do"
    r"|добавь\s+задач\w*|запиши\s+задач\w*|поставь\s+напоминан\w*)(?!\w)",
    re.IGNORECASE,
)
_GREETING = re.compile(
    r"^\W*(?:привет\w*|здравствуй\w*|здорово|добр\w+\s+(?:утро|день|вечер|ночи)|спасибо|благодарю"
    r"|пока|ок|окей|ладно|понятно|ясно|хорошо|отлично|круто|hi|hello|hey|thanks|thank\s+you"
    r"|ok|okay|bye|cool|great|got\s+it)\b",
    re.IGNORECASE,
)


def looks_secret(text: str) -> bool:
    """True for passwords, tokens, keys, card numbers and similar. Erring on the side of "yes"."""

    return _SECRET_WORDS.search(text) is not None or any(
        shape.search(text) for shape in _SECRET_SHAPES
    )


def is_task_like(text: str) -> bool:
    return _TASK_CUE.search(text) is not None


def is_question_only(text: str) -> bool:
    stripped = text.strip()
    return stripped.endswith("?") and not re.search(r"[.!]\s", stripped[:-1] + " ")


def skip_reason(message: str) -> str | None:
    """Why this message must not be considered for memory at all, or ``None`` to go on."""

    text = " ".join(message.split())
    if not text:
        return "empty"
    if text.startswith("/"):
        return "command"
    if len(text) > MAX_MESSAGE_CHARS:
        return "too_long"
    if looks_secret(text):
        return "secret"
    if is_task_like(text):
        return "task"
    if len(text) < MIN_CHARS or len(text.split()) < MIN_WORDS:
        return "too_short"
    if _GREETING.match(text) and len(text.split()) <= 4:
        return "chatter"
    if is_question_only(text):
        return "question"
    return None
