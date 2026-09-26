"""Time expressions for owner tasks: own ru/en grammar first, guarded ``dateparser`` fallback.

Pure functions, no I/O (ADR 0004, reference cases in docs/assistant/DATE_CASES.md). The grammar
finds the time expression anywhere in the text, removes what it recognized, and the remainder
is the title. It never guesses: vague or invalid input returns ``status="ask"``.

Local wall time is converted with ``zoneinfo`` (a nonexistent time in a DST gap moves forward,
an ambiguous one uses the first occurrence). Results are aware UTC datetimes.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

Status = Literal["ok", "ask", "none"]

# Why the grammar wants to ask instead of guessing.
ASK_WHEN = "when"  # no time expression at all
ASK_INVALID = "invalid_time"  # 25:00, 9:75, 31 September
ASK_VAGUE = "vague"  # "в конце месяца", "после обеда"
ASK_NIGHT = "night"  # "ночью" without an hour
ASK_PAST = "past"  # the resolved moment is not in the future
ASK_TITLE = "title"  # time found but nothing left for a title


@dataclass(frozen=True, slots=True)
class TimeParse:
    """Outcome of :func:`parse_task_text`."""

    status: Status
    title: str
    due: datetime | None = None  # aware UTC
    ask: str | None = None
    rolled_to_tomorrow: bool = False  # R2: the time had passed today
    date_given: bool = False  # the text named a day (not just a clock time)
    local_time: time | None = None  # the clock time or part of day named in the text
    recurrence: str | None = None  # daily | weekdays | weekly:MON ("каждый день" and the like)


def local_to_utc(day: date, at: time, zone: ZoneInfo) -> datetime:
    """Convert a local wall time to UTC. A time inside a DST gap moves forward, not back."""

    return datetime.combine(day, at, tzinfo=zone).astimezone(UTC)


# -- vocabulary ------------------------------------------------------------------------

_WEEKDAYS = {
    "понедельник": 0,
    "вторник": 1,
    "среду": 2,
    "среда": 2,
    "четверг": 3,
    "пятницу": 4,
    "пятница": 4,
    "субботу": 5,
    "суббота": 5,
    "воскресенье": 6,
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}

_MONTHS = {
    1: r"январ[яь]|янв|january|jan",
    2: r"феврал[яь]|фев|february|feb",
    3: r"марта?|мар|march|mar",
    4: r"апрел[яь]|апр|april|apr",
    5: r"ма[йя]|may",
    6: r"июн[яь]|июн|june|jun",
    7: r"июл[яь]|июл|july|jul",
    8: r"августа?|авг|august|aug",
    9: r"сентябр[яь]|сент|сен|september|sept|sep",
    10: r"октябр[яь]|окт|october|oct",
    11: r"ноябр[яь]|нояб|ноя|november|nov",
    12: r"декабр[яь]|дек|december|dec",
}
_MONTH_RES = {number: re.compile(rf"(?:{words})") for number, words in _MONTHS.items()}
_MONTH = "(?:" + "|".join(sorted(_MONTHS.values(), key=len, reverse=True)) + ")"

_NUMBER_WORDS = {
    "один": 1,
    "одну": 1,
    "два": 2,
    "две": 2,
    "три": 3,
    "четыре": 4,
    "пять": 5,
    "шесть": 6,
    "семь": 7,
    "восемь": 8,
    "девять": 9,
    "десять": 10,
    "пятнадцать": 15,
    "двадцать": 20,
    "тридцать": 30,
}

# R5: parts of day without an hour.
_PART_OF_DAY = {"утром": time(9), "днём": time(13), "днем": time(13), "вечером": time(19)}
_EN_PART_OF_DAY = {"morning": time(9), "afternoon": time(13), "evening": time(19)}

_RU_MONTH_NAMES = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]  # fmt: skip
_RU_WEEKDAY_NAMES = [
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
]  # fmt: skip
_EN_MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]  # fmt: skip
_EN_WEEKDAY_NAMES = [
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
]  # fmt: skip

# -- patterns (applied to the lower-cased text) ---------------------------------------------

_VAGUE = re.compile(
    r"в\s+конце\s+(?:месяца|недели|дня|года)|после\s+обеда|до\s+обеда|на\s+выходных"
    r"|на\s+(?:следующей|этой)\s+неделе|через\s+(?:месяц|год)|на\s+днях|когда-нибудь"
    r"|\bскоро\b|\bпотом\b|\bпозже\b"
    r"|end\s+of\s+(?:the\s+)?(?:month|week|day)|after\s+lunch|before\s+lunch"
    r"|(?:this|on\s+the)\s+weekend|next\s+(?:week|month)|in\s+a\s+(?:month|year)"
    r"|\bsoon\b|\blater\b|\bsometime\b"
)

_RECURRENCE = re.compile(
    r"(?<![\w])(?:"
    r"(?P<daily>каждый\s+день|ежедневно|every\s+day)"
    r"|(?P<morning>каждое\s+утро|every\s+morning)"
    r"|(?P<evening>каждый\s+вечер|every\s+evening)"
    r"|(?P<weekdays>по\s+будням|в\s+будни|каждый\s+будний\s+день|every\s+weekday|on\s+weekdays)"
    r"|(?P<weekly>каждую\s+неделю|еженедельно|every\s+week)"
    r"|(?:кажд(?:ый|ую|ое)|every)\s+(?P<weekday>" + "|".join(_WEEKDAYS) + r")"
    r")(?![\w])"
)

_DURATION_RU = re.compile(
    r"через\s+(?:(\d+|" + "|".join(_NUMBER_WORDS) + r")\s*)?"
    r"(полчаса|пол\s?часа|минут\w*|мин\b|час\w*|дн\w*|день|недел\w*)"
)
_DURATION_EN = re.compile(
    r"\bin\s+(?:(half\s+an?|an?|\d+)\s+)?(minutes?|mins?|hours?|hrs?|days?|weeks?)\b"
)

_AFTER_TOMORROW = re.compile(r"(?:на\s+)?\bпослезавтра\b|\bday\s+after\s+tomorrow\b")
_DAY_WORD = re.compile(r"(?:на\s+)?\b(сегодня|завтра|today|tomorrow)\b")
_WEEKDAY = re.compile(
    r"(?:(?:в|во|на|on|next|next\s+on)\s+)?(?:следующ\w+\s+)?\b("
    + "|".join(_WEEKDAYS)
    + r")(?![а-яёa-z])"
)

_NUMERIC_DATE = re.compile(
    r"(?:(?:on|на)\s+)?(?<![\d.:/-])(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?(?![\d:]|[./]\d)"
)
_DAY_MONTH = re.compile(
    rf"(?:(?:on|on\s+the)\s+)?(?<![\d.:/])(\d{{1,2}})(?:-?го|st|nd|rd|th)?\s+(?:of\s+)?"
    rf"({_MONTH})\b\.?(?![а-яёa-z])(?:\s+(\d{{4}})(?!\d))?"
)
_MONTH_DAY = re.compile(
    rf"(?:on\s+)?\b({_MONTH})\b\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?![\d:.]|[а-яёa-z])"
    rf"(?:,?\s+(\d{{4}})(?!\d))?"
)

_ISO_DATE = re.compile(r"(?<![\d.:/-])(\d{4})-(\d{2})-(\d{2})(?![\d:]|[./-]\d)")
# Date-like text the grammar did not understand: never leave it silently in the title.
_TIME_LEFTOVER = re.compile(r"\b(?:в|во|at|к)\s+\d{3,}\b(?!\s*(?:году|год|г\b))")
_DATE_LEFTOVER = re.compile(
    r"(?<![\d:])(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)(?![\d:])|\bчерез\b|\bin\s+\d"
)

_CLOCK = re.compile(
    r"(?<![\w:./-])(?:(в|во|к|at|by|время|time)\s+)?"
    r"(?:(\d{1,2})[:.](\d{2})|(\d{3,4})|(\d{1,2}))\s*"
    r"(a\.m\.|p\.m\.|am|pm|утра|утром|дня|днём|днем|вечера|вечером|ночи|ночью)?"
    r"(?:\s*(?:часов|часа|час|ч|h)(?![\w]))?(?![\w:])"
)
_UNIT_AFTER = re.compile(r"\s*(?:минут|мин\b|дн|недел|раз\b|шт|кг|руб|%|месяц|лет\b|год)")

_PART_OF_DAY_RE = re.compile(
    r"(?<![\w])(утром|днём|днем|вечером|ночью|tonight|this\s+(?:morning|afternoon|evening)"
    r"|in\s+the\s+(?:morning|afternoon|evening))(?![\w])"
)
_EN_BARE_PART = re.compile(r"(?<![\w])(morning|afternoon|evening)(?![\w])")

_TRIGGER = re.compile(
    r"^\s*(?:напомни(?:ть)?(?:\s+мне)?(?!\w)|remind\s+me(?:\s+to\b)?(?!\w)|задача\s*:|task\s*:)"
    r"\s*[,:]?\s*",
    re.IGNORECASE,
)
_LEADING_CONNECTOR = re.compile(r"^(?:мне|to)\b\s*", re.IGNORECASE)
_EDGE_PUNCTUATION = " \t\n,;:-–—"


_LIST_QUERY = re.compile(
    r"^(?:какие\s+(?:у\s+меня\s+)?(?:есть\s+)?задачи|что\s+у\s+меня\s+(?:по|в)\s+задач\w+"
    r"|мои\s+задачи|покажи\s+(?:мои\s+)?задачи|список\s+задач"
    r"|what\s+are\s+my\s+tasks|what\s+tasks\s+do\s+i\s+have|my\s+tasks"
    r"|show\s+(?:me\s+)?(?:my\s+)?tasks|list\s+(?:my\s+)?tasks)"
    r"(?:\s+(?:на\s+сегодня|сегодня|for\s+today|today))?$"
)
_LIST_TODAY = re.compile(r"(?:на\s+сегодня|сегодня|for\s+today|today)$")


def task_list_mode(text: str) -> str | None:
    """Recognize "какие у меня задачи?" style questions. Returns ``""`` (all open) or ``"today"``.

    The whole message must be the question (a trailing ``?``/``!``/``.`` is ignored), so an
    ordinary sentence that merely mentions tasks is never taken as a command.
    """

    normalized = " ".join(text.lower().strip().rstrip("?!. ").split())
    if _LIST_QUERY.match(normalized) is None:
        return None
    return "today" if _LIST_TODAY.search(normalized) else ""


def strip_trigger(text: str) -> tuple[bool, str]:
    """Remove a leading trigger phrase (``напомни``, ``remind me``, ``задача:``, ``task:``)."""

    match = _TRIGGER.match(text)
    if match is None:
        return False, text.strip()
    return True, text[match.end() :].strip()


_FILLER = re.compile(r"^\s*(?:нет|не так|неа|no|nope)\b[\s,.!:;-]*", re.IGNORECASE)
_BARE_TIME_ANSWER = re.compile(r"^\d{1,2}(?:[:.]\d{2})?$|^\d{3,4}$")


def prepare_answer(text: str) -> str:
    """Normalize an owner's answer to "when?" or "edit": drop "нет,", read "12" as "в 12"."""

    text = _FILLER.sub("", text).strip()
    if _BARE_TIME_ANSWER.match(text):
        return f"в {text}"
    return text


# -- parsing ---------------------------------------------------------------------------


class _Spans:
    """Character mask of the text consumed by recognized expressions."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.used = [False] * len(text)

    def free(self, start: int, end: int) -> bool:
        return not any(self.used[start:end])

    def take(self, start: int, end: int) -> None:
        for index in range(start, end):
            self.used[index] = True

    def find(self, pattern: re.Pattern[str], visit: Callable[[re.Match[str]], bool]) -> None:
        """Call ``visit`` for each free match; it returns True to consume the match."""

        for match in pattern.finditer(self.text):
            if self.free(match.start(), match.end()) and visit(match):
                self.take(match.start(), match.end())

    def rest(self, original: str) -> str:
        return "".join(ch for ch, used in zip(original, self.used, strict=True) if not used)


@dataclass
class _Parts:
    """What the expressions in one text add up to."""

    vague: bool = False
    invalid: bool = False
    night: bool = False
    duration: timedelta | None = None
    duration_days: int | None = None  # "через 2 дня": keeps the current clock time (R11)
    day_offset: int | None = None
    weekday: int | None = None
    month_day: tuple[int, int, int | None] | None = None  # (month, day, year)
    clock: time | None = None
    part_of_day: time | None = None
    recurrence: str | None = None  # daily | weekdays | weekly (the weekday is filled in later)


def _number(word: str | None) -> int | None:
    if word is None:
        return 1
    if word.isdigit():
        return int(word)
    return _NUMBER_WORDS.get(word)


def _month_of(word: str) -> int | None:
    for number, pattern in _MONTH_RES.items():
        if pattern.fullmatch(word):
            return number
    return None


def _apply_suffix(hour: int, suffix: str | None) -> int | None:
    """R1: part-of-day words adjust an hour. Returns None when the combination is invalid."""

    if suffix is None:
        return hour if hour <= 23 else None
    suffix = suffix.replace(".", "")
    if suffix in ("pm", "вечера", "вечером", "дня", "днём", "днем"):
        if not 1 <= hour <= 12:
            return None
        return hour + 12 if hour < 12 else 12
    if suffix in ("am", "утра", "утром"):
        if not 1 <= hour <= 12:
            return None
        return 0 if hour == 12 else hour
    if suffix in ("ночи", "ночью"):
        if hour == 12:
            return 0
        if 1 <= hour <= 5:
            return hour
        if 9 <= hour <= 11:
            return hour + 12
    return None


def _collect(low: str) -> tuple[_Parts, _Spans]:
    parts = _Parts()
    spans = _Spans(low)

    def vague(_match: re.Match[str]) -> bool:
        parts.vague = True
        return True

    spans.find(_VAGUE, vague)

    def recurrence(match: re.Match[str]) -> bool:
        group = match.lastgroup
        if group in ("daily", "morning", "evening"):
            parts.recurrence = "daily"
            if group == "morning":
                parts.part_of_day = _PART_OF_DAY["утром"]
            elif group == "evening":
                parts.part_of_day = _PART_OF_DAY["вечером"]
        elif group == "weekdays":
            parts.recurrence = "weekdays"
        elif group == "weekly":
            parts.recurrence = "weekly"
        else:
            parts.recurrence = "weekly"
            parts.weekday = _WEEKDAYS[match.group("weekday")]
        return True

    spans.find(_RECURRENCE, recurrence)

    def duration_ru(match: re.Match[str]) -> bool:
        count, unit = _number(match.group(1)), match.group(2)
        if count is None:
            return False
        if unit.startswith("пол"):
            parts.duration = timedelta(minutes=30)
        elif unit.startswith("мин"):
            parts.duration = timedelta(minutes=count)
        elif unit.startswith("час"):
            parts.duration = timedelta(hours=count)
        elif unit.startswith(("дн", "день")):
            parts.duration_days = count
        else:
            parts.duration_days = count * 7
        return True

    spans.find(_DURATION_RU, duration_ru)

    def duration_en(match: re.Match[str]) -> bool:
        amount, unit = match.group(1), match.group(2)
        if amount is None or amount in ("a", "an"):
            count = 1.0
        elif amount.startswith("half"):
            count = 0.5
        else:
            count = float(amount)
        if unit.startswith("min"):
            parts.duration = timedelta(minutes=count)
        elif unit.startswith(("hour", "hr")):
            parts.duration = timedelta(hours=count)
        elif unit.startswith("day"):
            parts.duration_days = int(count)
        else:
            parts.duration_days = int(count) * 7
        return True

    spans.find(_DURATION_EN, duration_en)

    def after_tomorrow(_match: re.Match[str]) -> bool:
        parts.day_offset = 2
        return True

    spans.find(_AFTER_TOMORROW, after_tomorrow)

    def day_word(match: re.Match[str]) -> bool:
        parts.day_offset = {"сегодня": 0, "today": 0, "завтра": 1, "tomorrow": 1}[match.group(1)]
        return True

    spans.find(_DAY_WORD, day_word)

    def numeric_date(match: re.Match[str]) -> bool:
        day, month = int(match.group(1)), int(match.group(2))
        year = int(match.group(3)) if match.group(3) else None
        if not (1 <= month <= 12 and 1 <= day <= 31):
            return False
        if _UNIT_AFTER.match(low, match.end()) or low[: match.start()].rstrip().endswith(
            ("через", "in")
        ):
            return False  # "через 1.5 часа" is a duration, not 1 May
        parts.month_day = (month, day, year)
        return True

    spans.find(_NUMERIC_DATE, numeric_date)

    def iso_date(match: re.Match[str]) -> bool:
        year, month, day = (int(group) for group in match.groups())
        if not (1 <= month <= 12 and 1 <= day <= 31):
            return False
        parts.month_day = (month, day, year)
        return True

    spans.find(_ISO_DATE, iso_date)

    def day_month(match: re.Match[str]) -> bool:
        month = _month_of(match.group(2))
        if month is None:
            return False
        parts.month_day = (
            month,
            int(match.group(1)),
            int(match.group(3)) if match.group(3) else None,
        )
        return True

    spans.find(_DAY_MONTH, day_month)

    def month_day(match: re.Match[str]) -> bool:
        month = _month_of(match.group(1))
        if month is None:
            return False
        parts.month_day = (
            month,
            int(match.group(2)),
            int(match.group(3)) if match.group(3) else None,
        )
        return True

    spans.find(_MONTH_DAY, month_day)

    def weekday(match: re.Match[str]) -> bool:
        parts.weekday = _WEEKDAYS[match.group(1)]
        return True

    spans.find(_WEEKDAY, weekday)

    def clock(match: re.Match[str]) -> bool:
        preposition, hour_text, minute_text, compact, bare, suffix = match.groups()
        separator = low[match.start(2) + len(hour_text)] if hour_text else ""
        if compact:  # "1200", "930": hours and minutes without a separator
            hour_text, minute_text = compact[:-2], compact[-2:]
        elif bare:
            hour_text = bare
        # A bare number is not a time: it needs "в"/"at", a colon or a part-of-day word.
        # "12.00" needs a preposition too (it may be a date), and so does "1200".
        if preposition is None and suffix is None and (compact or minute_text is None):
            if not (minute_text is not None and separator == ":"):
                return False
        if separator == "." and preposition is None:
            return False
        if _UNIT_AFTER.match(low, match.end()):
            return False
        hour = int(hour_text)
        minute = int(minute_text) if minute_text else 0
        resolved = _apply_suffix(hour, suffix) if minute <= 59 else None
        if resolved is None:
            if suffix in ("ночи", "ночью") and minute <= 59:
                parts.night = True  # "в 7 ночи": ambiguous, ask
            else:
                parts.invalid = True
            return True
        parts.clock = time(resolved, minute)
        return True

    spans.find(_CLOCK, clock)

    def part_of_day(match: re.Match[str]) -> bool:
        word = match.group(1)
        if word == "ночью":
            parts.night = True
        elif word in _PART_OF_DAY:
            parts.part_of_day = _PART_OF_DAY[word]
        elif word == "tonight" or word.endswith("evening"):
            parts.part_of_day = _EN_PART_OF_DAY["evening"]
        else:
            parts.part_of_day = _EN_PART_OF_DAY[word.split()[-1]]
        return True

    spans.find(_PART_OF_DAY_RE, part_of_day)

    if parts.day_offset is not None:

        def bare_part(match: re.Match[str]) -> bool:
            parts.part_of_day = _EN_PART_OF_DAY[match.group(1)]
            return True

        spans.find(_EN_BARE_PART, bare_part)

    return parts, spans


def _clean_title(text: str) -> str:
    title = " ".join(text.split()).strip(_EDGE_PUNCTUATION)
    return _LEADING_CONNECTOR.sub("", title).strip(_EDGE_PUNCTUATION)


def _has_expression(parts: _Parts) -> bool:
    return any(
        value is not None
        for value in (
            parts.duration,
            parts.duration_days,
            parts.day_offset,
            parts.weekday,
            parts.month_day,
            parts.clock,
            parts.part_of_day,
            parts.recurrence,
        )
    )


def parse_task_text(
    text: str,
    now: datetime,
    zone: ZoneInfo,
    default_time: time,
    *,
    use_fallback: bool = True,
) -> TimeParse:
    """Split a task phrase into a resolved moment and a title.

    ``now`` is aware; ``default_time`` is ``assistant_default_time`` (R4). The trigger phrase
    (``напомни``, ``remind me``) is stripped first (R8, R11).
    """

    _, body = strip_trigger(text)
    low = body.lower()
    if len(low) != len(body):  # a case change that shifts indexes: use the raw text
        low = body
    parts, spans = _collect(low)
    title = _clean_title(spans.rest(body))

    if parts.vague:
        return TimeParse("ask", title, ask=ASK_VAGUE)
    if parts.invalid:
        return TimeParse("ask", title, ask=ASK_INVALID)
    if parts.night and parts.clock is None:
        return TimeParse("ask", title, ask=ASK_NIGHT)
    if not _has_expression(parts):
        if use_fallback:
            fallback = _fallback(body, now, zone, default_time)
            if fallback is not None:
                return fallback
        return TimeParse("none", title, ask=ASK_WHEN)

    if _DATE_LEFTOVER.search(title.lower()):
        return TimeParse("ask", title, ask=ASK_VAGUE)  # an unread date beside a readable time
    if _TIME_LEFTOVER.search(title.lower()):
        return TimeParse("ask", title, ask=ASK_INVALID)  # an unread time beside a readable date

    resolved = _resolve(parts, now, zone, default_time)
    if isinstance(resolved, str):
        return TimeParse("ask", title, ask=resolved)
    due, rolled = resolved
    rule = _recurrence_rule(parts, due, zone)
    if parts.recurrence == "weekdays":
        due = _skip_weekend(due, zone)
    date_given = any(
        value is not None
        for value in (
            parts.duration,
            parts.duration_days,
            parts.day_offset,
            parts.weekday,
            parts.month_day,
        )
    )
    found = {
        "due": due,
        "rolled_to_tomorrow": rolled,
        "date_given": date_given,
        "local_time": parts.clock or parts.part_of_day,
        "recurrence": rule,
    }
    if not title:
        return TimeParse("ask", "", ask=ASK_TITLE, **found)
    return TimeParse("ok", title, **found)


def _resolve(
    parts: _Parts, now: datetime, zone: ZoneInfo, default_time: time
) -> tuple[datetime, bool] | str:
    """Combine the recognized parts into a UTC moment, or return an ``ASK_*`` reason."""

    now_local = now.astimezone(zone)
    today = now_local.date()
    explicit = parts.clock or parts.part_of_day

    if parts.duration is not None and parts.recurrence:
        return ASK_VAGUE  # a series with "через 2 часа" has no clear first time

    if parts.duration is not None:
        others = (parts.day_offset, parts.weekday, parts.month_day, parts.clock, parts.part_of_day)
        if parts.duration_days is not None or any(part is not None for part in others):
            return ASK_VAGUE
        return (now + parts.duration).replace(second=0, microsecond=0), False

    if parts.duration_days is not None:
        at = explicit or time(now_local.hour, now_local.minute)  # R11: keep the clock time
        return local_to_utc(today + timedelta(days=parts.duration_days), at, zone), False

    if parts.month_day is not None:
        month, day, year = parts.month_day
        at = explicit or default_time
        try:
            candidate = local_to_utc(date(year or today.year, month, day), at, zone)
            if year is None and candidate <= now and date(today.year, month, day) < today:
                # R4: a date already past this year means next year.
                candidate = local_to_utc(date(today.year + 1, month, day), at, zone)
        except ValueError:
            return ASK_INVALID
        return (candidate, False) if candidate > now else ASK_PAST

    if parts.weekday is not None:
        delta = (parts.weekday - today.weekday()) % 7
        at = explicit or default_time
        if delta == 0 and not (explicit and local_to_utc(today, at, zone) > now):
            delta = 7  # R3: strictly after now unless a time later today was given
        return local_to_utc(today + timedelta(days=delta), at, zone), False

    if parts.day_offset is not None:
        at = explicit or default_time
        candidate = local_to_utc(today + timedelta(days=parts.day_offset), at, zone)
        return (candidate, False) if candidate > now else ASK_PAST

    # A time with no date: today, or tomorrow when it has passed (R2). A recurrence phrase
    # without a time uses the default time.
    if explicit is None and parts.recurrence:
        explicit = default_time
    assert explicit is not None
    candidate = local_to_utc(today, explicit, zone)
    if candidate > now:
        return candidate, False
    return local_to_utc(today + timedelta(days=1), explicit, zone), True


# -- guarded dateparser fallback (ADR 0004, decision 2) ------------------------------------

_BARE_NUMBER = re.compile(r"(?<![\d:./-])\d{1,2}(?![\d:./-])")
_AMBIGUOUS_NUMERIC = re.compile(r"\b\d{1,2}[/-]\d{1,2}\b(?![/-]\d)")
_MENTIONS_HOUR = re.compile(r"\d\s*(?::\d{2}|am|pm|утра|вечера|дня|ночи)|\b(?:в|at)\s+\d")


def _fallback(text: str, now: datetime, zone: ZoneInfo, default_time: time) -> TimeParse | None:
    """Try ``dateparser`` for what the grammar does not know; reject anything doubtful."""

    from dateparser.search import search_dates  # lazy: about 1 s to import

    settings = {
        "PREFER_DATES_FROM": "future",
        "RETURN_AS_TIMEZONE_AWARE": True,
        "TIMEZONE": zone.key,
        "RELATIVE_BASE": now.astimezone(zone).replace(tzinfo=None),
    }
    try:
        found = search_dates(text, languages=["ru", "en"], settings=settings)
    except Exception:  # dateparser raises assorted errors on odd input
        return None
    if not found:
        return None
    fragment, moment = found[0]
    if not any(ch.isdigit() for ch in fragment) or _AMBIGUOUS_NUMERIC.search(fragment):
        return None
    residue = text.replace(fragment, " ", 1)
    if _BARE_NUMBER.search(residue):
        return None  # the "в 18" failure class: a stray number may be an hour
    if _MENTIONS_HOUR.search(text) and (moment.hour, moment.minute) == (0, 0):
        return None  # the hour was dropped silently
    local = moment.astimezone(zone)
    if (local.hour, local.minute) == (0, 0):
        local = datetime.combine(local.date(), default_time, tzinfo=zone)
    due = local.astimezone(UTC)
    if due <= now:
        return None
    title = _clean_title(residue)
    if not title:
        return TimeParse("ask", "", due=due, ask=ASK_TITLE)
    return TimeParse("ok", title, due=due)


_WEEKDAY_CODES = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")


def _recurrence_rule(parts: _Parts, due: datetime, zone: ZoneInfo) -> str | None:
    """The canonical rule (``daily``, ``weekdays``, ``weekly:MON``) for a recurrence phrase."""

    if parts.recurrence == "weekly":
        return f"weekly:{_WEEKDAY_CODES[due.astimezone(zone).weekday()]}"
    return parts.recurrence


def _skip_weekend(due: datetime, zone: ZoneInfo) -> datetime:
    """A weekday series starts on a weekday: Saturday and Sunday move to Monday, same time."""

    local = due.astimezone(zone)
    days = {5: 2, 6: 1}.get(local.weekday(), 0)
    if not days:
        return due
    at = local.timetz().replace(tzinfo=None)
    return local_to_utc(local.date() + timedelta(days=days), at, zone)


_RU_RECURRENCE = {
    "daily": "каждый день",
    "weekdays": "по будням",
    "MON": "каждый понедельник",
    "TUE": "каждый вторник",
    "WED": "каждую среду",
    "THU": "каждый четверг",
    "FRI": "каждую пятницу",
    "SAT": "каждую субботу",
    "SUN": "каждое воскресенье",
}


def format_recurrence(rule: str, lang: str) -> str:
    """Wording of a rule for the confirmation draft: ``каждую пятницу``, ``every Friday``."""

    if lang == "en":
        if rule == "daily":
            return "every day"
        if rule == "weekdays":
            return "on weekdays"
        return f"every {_EN_WEEKDAY_NAMES[_WEEKDAY_CODES.index(rule.split(':')[1])]}"
    key = rule if rule in ("daily", "weekdays") else rule.split(":")[1]
    return _RU_RECURRENCE[key]


# -- display ---------------------------------------------------------------------------


def format_local(due: datetime, zone: ZoneInfo, lang: str, now: datetime) -> str:
    """Return e.g. ``пятница, 2 октября, 10:00`` (R10); the year shows when it is not this one."""

    local = due.astimezone(zone)
    if lang == "en":
        weekday, month = _EN_WEEKDAY_NAMES[local.weekday()], _EN_MONTH_NAMES[local.month - 1]
    else:
        weekday, month = _RU_WEEKDAY_NAMES[local.weekday()], _RU_MONTH_NAMES[local.month - 1]
    day = f"{weekday}, {local.day} {month}"
    if local.year != now.astimezone(zone).year:
        day += f" {local.year}"
    return f"{day}, {local:%H:%M}"
