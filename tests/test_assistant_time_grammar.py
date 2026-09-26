"""Time grammar tests: every row of docs/assistant/DATE_CASES.md plus the extra rule cases.

Fixed clock: Saturday 2026-09-26 14:00 local, owner zone Europe/Minsk (UTC+3, no DST).
"""

from __future__ import annotations

from datetime import UTC, datetime, time
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.services import assistant_time_grammar as grammar
from app.services.assistant_time_grammar import (
    ASK_INVALID,
    ASK_NIGHT,
    ASK_PAST,
    ASK_TITLE,
    ASK_VAGUE,
    ASK_WHEN,
    format_local,
    strip_trigger,
)

MINSK = ZoneInfo("Europe/Minsk")
BERLIN = ZoneInfo("Europe/Berlin")
DEFAULT = time(9, 0)


def local(y, mo, d, h, mi=0, zone=MINSK) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=zone).astimezone(UTC)


NOW = local(2026, 9, 26, 14, 0)


def parse(text, now=NOW, zone=MINSK, **kwargs):
    return grammar.parse_task_text(text, now, zone, DEFAULT, **kwargs)


# -- single phrases: expected moment ---------------------------------------------------

SINGLE = [
    ("завтра в 9:30", (2026, 9, 27, 9, 30)),
    ("сегодня в 18:00", (2026, 9, 26, 18, 0)),
    ("через 2 часа", (2026, 9, 26, 16, 0)),
    ("через полчаса", (2026, 9, 26, 14, 30)),
    ("через 15 минут", (2026, 9, 26, 14, 15)),
    ("в пятницу", (2026, 10, 2, 9, 0)),
    ("в пятницу в 10", (2026, 10, 2, 10, 0)),
    ("послезавтра", (2026, 9, 28, 9, 0)),
    ("завтра вечером", (2026, 9, 27, 19, 0)),
    ("18:00", (2026, 9, 26, 18, 0)),
    ("в 18", (2026, 9, 26, 18, 0)),
    ("через неделю", (2026, 10, 3, 14, 0)),
    ("1 октября в 12:00", (2026, 10, 1, 12, 0)),
    ("3 октября", (2026, 10, 3, 9, 0)),
    ("завтра в 9 утра", (2026, 9, 27, 9, 0)),
    ("в 9 вечера", (2026, 9, 26, 21, 0)),
    ("через 2 дня", (2026, 9, 28, 14, 0)),
    ("20 сентября", (2027, 9, 20, 9, 0)),
    ("tomorrow at 9:30", (2026, 9, 27, 9, 30)),
    ("in 2 hours", (2026, 9, 26, 16, 0)),
    ("next friday", (2026, 10, 2, 9, 0)),
    ("friday 10am", (2026, 10, 2, 10, 0)),
    ("at 6pm", (2026, 9, 26, 18, 0)),
    ("in half an hour", (2026, 9, 26, 14, 30)),
    ("tonight", (2026, 9, 26, 19, 0)),
    ("day after tomorrow", (2026, 9, 28, 9, 0)),
    ("on oct 3", (2026, 10, 3, 9, 0)),
]


@pytest.mark.parametrize(("phrase", "expected"), SINGLE)
def test_single_phrase_without_a_title_asks_for_one_but_resolves_the_time(phrase, expected) -> None:
    result = parse(phrase)
    assert result.due == local(*expected), phrase
    assert result.status == "ask" and result.ask == ASK_TITLE  # only a time was given


@pytest.mark.parametrize(("phrase", "expected"), SINGLE)
def test_single_phrase_with_a_title_is_ok(phrase, expected) -> None:
    result = parse(f"{phrase} позвонить")
    assert result.status == "ok", phrase
    assert result.due == local(*expected), phrase
    assert result.title == "позвонить", phrase


@pytest.mark.parametrize(
    ("phrase", "reason"),
    [
        ("в 25:00", ASK_INVALID),
        ("в конце месяца", ASK_VAGUE),
        ("после обеда", ASK_VAGUE),
        ("ночью", ASK_NIGHT),
        ("в 9:75", ASK_INVALID),
        ("31 сентября", ASK_INVALID),
    ],
)
def test_vague_or_invalid_phrases_ask_and_never_guess(phrase, reason) -> None:
    result = parse(f"{phrase} позвонить")
    assert result.status == "ask" and result.ask == reason and result.due is None


def test_text_without_a_time_asks_when() -> None:
    result = parse("купить хлеб")
    assert (result.status, result.ask, result.title) == ("none", ASK_WHEN, "купить хлеб")


# -- full sentences ----------------------------------------------------------------------

SENTENCES = [
    ("позвонить маме завтра в 18:00", (2026, 9, 27, 18, 0), "позвонить маме"),
    ("напомни через 2 часа выпить воду", (2026, 9, 26, 16, 0), "выпить воду"),
    ("в пятницу отправить отчёт", (2026, 10, 2, 9, 0), "отправить отчёт"),
    ("в 18 позвонить в банк", (2026, 9, 26, 18, 0), "позвонить в банк"),
    ("Позвонить в банк в 10:00 завтра", (2026, 9, 27, 10, 0), "Позвонить в банк"),
    ("remind me tomorrow at 9 to call Anna", (2026, 9, 27, 9, 0), "call Anna"),
    ("оплатить счёт 1 октября", (2026, 10, 1, 9, 0), "оплатить счёт"),
    ("встреча с Аней в среду в 15:30", (2026, 9, 30, 15, 30), "встреча с Аней"),
]


@pytest.mark.parametrize(("text", "expected", "title"), SENTENCES)
def test_sentences_split_into_time_and_title(text, expected, title) -> None:
    result = parse(text)
    assert (result.status, result.due, result.title) == ("ok", local(*expected), title)


def test_remind_me_to_strips_the_connector() -> None:
    result = parse("remind me to call Anna tomorrow at 9")
    assert result.title == "call Anna" and result.due == local(2026, 9, 27, 9, 0)


# -- rule-driven extras ------------------------------------------------------------------


def test_r2_a_time_already_passed_today_moves_to_tomorrow_and_is_flagged() -> None:
    result = parse("в 18 позвонить", now=local(2026, 9, 26, 19, 0))
    assert result.due == local(2026, 9, 27, 18, 0) and result.rolled_to_tomorrow


def test_r3_weekday_on_the_same_day() -> None:
    friday = local(2026, 10, 2, 10, 0)
    assert parse("в пятницу позвонить", now=friday).due == local(2026, 10, 9, 9, 0)
    assert parse("в пятницу в 15 позвонить", now=friday).due == local(2026, 10, 2, 15, 0)
    # A time already gone today means next week, not a guess.
    assert parse("в пятницу в 8 позвонить", now=friday).due == local(2026, 10, 9, 8, 0)


def test_r1_bare_hour_is_never_a_day_of_month() -> None:
    assert parse("в 9 позвонить", now=local(2026, 9, 26, 8, 30)).due == local(2026, 9, 26, 9, 0)
    assert parse("в 9 позвонить", now=local(2026, 9, 26, 21, 0)).due == local(2026, 9, 27, 9, 0)


def test_r4_a_past_date_rolls_to_next_year_and_today_at_default_is_past() -> None:
    assert parse("20 сентября позвонить").due == local(2027, 9, 20, 9, 0)
    result = parse("26 сентября позвонить")  # today, default 09:00 already gone
    assert result.status == "ask" and result.ask == ASK_PAST


def test_a_bare_number_without_a_marker_is_not_a_time() -> None:
    result = parse("купить 18 яблок", use_fallback=False)
    assert result.status == "none"
    assert parse("в 5 минут пройти", use_fallback=False).status == "none"


def test_numeric_dates() -> None:
    assert parse("03.10 позвонить").due == local(2026, 10, 3, 9, 0)
    assert parse("3.10.2027 в 10:00 позвонить").due == local(2027, 10, 3, 10, 0)


def test_english_trigger_and_title_case_is_kept() -> None:
    result = parse("Task: Send Report friday 10am")
    assert result.title == "Send Report" and result.due == local(2026, 10, 2, 10, 0)


def test_duration_mixed_with_a_date_is_ambiguous() -> None:
    assert parse("через 2 часа завтра позвонить").ask == ASK_VAGUE


# -- DST (R9) ----------------------------------------------------------------------------


def test_r9_spring_forward_gap_moves_forward() -> None:
    now = local(2026, 3, 28, 12, 0, BERLIN)  # the gap is 2026-03-29 02:00-03:00
    result = grammar.parse_task_text("завтра в 2:30 позвонить", now, BERLIN, DEFAULT)
    assert result.due == datetime(2026, 3, 29, 1, 30, tzinfo=UTC)  # 03:30 CEST


def test_r9_fall_back_uses_the_first_occurrence() -> None:
    now = local(2026, 10, 24, 12, 0, BERLIN)  # 2026-10-25 02:30 happens twice
    result = grammar.parse_task_text("завтра в 2:30 позвонить", now, BERLIN, DEFAULT)
    assert result.due == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)  # 02:30 CEST, the first


def test_default_time_and_relative_offsets_across_dst() -> None:
    now = local(2026, 3, 28, 12, 0, BERLIN)
    assert grammar.parse_task_text("завтра позвонить", now, BERLIN, DEFAULT).due == datetime(
        2026, 3, 29, 7, 0, tzinfo=UTC  # 09:00 CEST
    )
    # "через 2 дня" keeps the clock time (12:00 local) even though the offset changed.
    assert grammar.parse_task_text("через 2 дня позвонить", now, BERLIN, DEFAULT).due == datetime(
        2026, 3, 30, 10, 0, tzinfo=UTC
    )


# -- trigger and display -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "matched", "rest"),
    [
        ("напомни мне позвонить", True, "позвонить"),
        ("Напомнить: купить хлеб", True, "купить хлеб"),
        ("remind me to call", True, "call"),
        ("задача: отчёт", True, "отчёт"),
        ("task:report", True, "report"),
        ("задача отчёт", False, "задача отчёт"),  # needs the colon
        ("напоминание о встрече", False, "напоминание о встрече"),
        ("напомнит ли он", False, "напомнит ли он"),  # a longer word is not the trigger
        ("remind men", False, "remind men"),
    ],
)
def test_strip_trigger(text, matched, rest) -> None:
    assert strip_trigger(text) == (matched, rest)


def test_format_local_shows_weekday_date_and_year_only_when_needed() -> None:
    due = local(2026, 10, 2, 10, 0)
    assert format_local(due, MINSK, "ru", NOW) == "пятница, 2 октября, 10:00"
    assert format_local(due, MINSK, "en", NOW) == "Friday, 2 October, 10:00"
    assert (
        format_local(local(2027, 9, 20, 9, 0), MINSK, "ru", NOW)
        == "понедельник, 20 сентября 2027, 09:00"
    )


# -- silent failures found while probing (each used to produce a confident wrong answer) -----


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("оплатить 3-го октября", (2026, 10, 3, 9, 0)),
        ("оплатить 3 октября 2026", (2026, 10, 3, 9, 0)),
        ("pay Oct 3rd 2026", (2026, 10, 3, 9, 0)),
        ("pay oct 3, 2026 at 5pm", (2026, 10, 3, 17, 0)),
        ("оплатить 2026-10-03 10:00", (2026, 10, 3, 10, 0)),
        ("оплатить в следующий вторник", (2026, 9, 29, 9, 0)),
    ],
)
def test_forms_that_used_to_leave_a_stray_token_in_the_title(text, expected) -> None:
    result = parse(text, use_fallback=False)
    assert result.status == "ok" and result.due == local(*expected)
    assert result.title in ("оплатить", "pay")


def test_an_unread_date_next_to_a_readable_time_asks_instead_of_guessing() -> None:
    result = parse("оплатить 10/03 в 10:00", use_fallback=False)
    assert result.status == "ask" and result.ask == ASK_VAGUE and result.due is None


def test_a_decimal_number_after_cherez_is_not_a_date() -> None:
    result = parse("оплатить через 1.5 часа", use_fallback=False)
    assert result.status == "none"  # asks "when", never 1 May


def test_words_containing_a_keyword_are_not_matched() -> None:
    assert parse("оплатить послепослезавтра", use_fallback=False).status == "none"


# -- dateparser fallback guard (dateparser itself is replaced by a stub) -----------------


class FakeSearch:
    """Stands in for ``dateparser.search.search_dates``."""

    def __init__(self, result) -> None:
        self.result = result
        self.calls = 0

    def __call__(self, text, **kwargs):
        self.calls += 1
        return self.result


def with_fallback(result, text):
    stub = FakeSearch(result)
    with patch("dateparser.search.search_dates", stub):
        return parse(text), stub


def test_fallback_is_not_reached_when_the_grammar_understands_the_text() -> None:
    with patch.object(grammar, "_fallback", side_effect=AssertionError("fallback called")):
        for phrase, _ in SINGLE:
            parse(f"{phrase} позвонить")
        for text, _, _ in SENTENCES:
            parse(text)


def test_fallback_accepts_a_clean_result_and_applies_the_default_time() -> None:
    found = [("сорок пятого", datetime(2026, 10, 3, 0, 0, tzinfo=MINSK))]
    result, stub = with_fallback(
        [("3rd", datetime(2026, 10, 3, 0, 0, tzinfo=MINSK))], "оплатить 3rd"
    )
    assert stub.calls == 1
    assert (result.status, result.title) == ("ok", "оплатить")
    assert result.due == local(2026, 10, 3, 9, 0)  # date-only result gets the default time
    assert found  # keep the fixture explicit about the shape dateparser returns


def test_fallback_rejects_a_stray_number_in_the_residue() -> None:
    result, _ = with_fallback(
        [("2026", datetime(2026, 10, 3, 9, 0, tzinfo=MINSK))], "купить 2 билета 2026"
    )
    assert result.status == "none"


def test_fallback_rejects_a_fragment_without_digits_or_with_an_ambiguous_slash_date() -> None:
    moment = datetime(2026, 10, 3, 9, 0, tzinfo=MINSK)
    assert with_fallback([("монтаж", moment)], "оплатить монтаж")[0].status == "none"
    assert with_fallback([("10/03", moment)], "оплатить 10/03")[0].status == "none"


def test_fallback_rejects_a_result_that_silently_dropped_the_hour() -> None:
    midnight = datetime(2026, 10, 3, 0, 0, tzinfo=MINSK)
    text = "оплатить в 5 минут 3rd"  # the grammar treats "в 5 минут" as a duration unit
    assert with_fallback([("в 5 минут 3rd", midnight)], text)[0].status == "none"


def test_fallback_rejects_a_result_in_the_past() -> None:
    past = datetime(2026, 9, 1, 0, 0, tzinfo=MINSK)
    assert with_fallback([("3rd", past)], "оплатить 3rd")[0].status == "none"


def test_fallback_errors_and_empty_results_fall_through_to_ask_when() -> None:
    assert with_fallback(None, "купить хлеб")[0].ask == ASK_WHEN
    with patch("dateparser.search.search_dates", side_effect=ValueError("boom")):
        assert parse("купить хлеб").ask == ASK_WHEN


def test_fallback_is_really_wired_to_dateparser_for_unknown_forms() -> None:
    """One end-to-end check with the real library on a form the grammar does not know."""

    result = parse("pay the invoice on the 3rd of october at noon")
    assert result.status in ("ok", "none")  # the library may or may not read "noon"; never a crash


# -- the owner's own transcript (2026-09-26): "в 1200" was silently ignored -----------------


@pytest.mark.parametrize(
    ("text", "expected", "title"),
    [
        ("28 сентября позвонить маме в 1200", (2026, 9, 28, 12, 0), "позвонить маме"),
        ("28 сентября позвонить в 0930", (2026, 9, 28, 9, 30), "позвонить"),
        ("завтра в 12 часов позвонить", (2026, 9, 27, 12, 0), "позвонить"),
        ("завтра в 12.00 позвонить", (2026, 9, 27, 12, 0), "позвонить"),
        ("завтра в 12ч позвонить", (2026, 9, 27, 12, 0), "позвонить"),
        ("завтра время 12 позвонить", (2026, 9, 27, 12, 0), "позвонить"),
    ],
)
def test_compact_and_spelled_out_clock_forms(text, expected, title) -> None:
    result = parse(text, use_fallback=False)
    assert (result.status, result.due, result.title) == ("ok", local(*expected), title)


def test_an_unreadable_time_beside_a_readable_date_asks_instead_of_defaulting() -> None:
    result = parse("завтра позвонить в 12345", use_fallback=False)
    assert result.status == "ask" and result.ask == ASK_INVALID and result.due is None


def test_a_year_is_not_mistaken_for_a_time() -> None:
    assert parse("в 2026 году завтра позвонить", use_fallback=False).status == "ok"


def test_parse_reports_whether_a_day_was_named() -> None:
    assert parse("в 12 позвонить", use_fallback=False).date_given is False
    assert parse("завтра в 12 позвонить", use_fallback=False).date_given is True
    assert parse("в 12 позвонить", use_fallback=False).local_time == time(12, 0)


@pytest.mark.parametrize(
    ("answer", "prepared"),
    [
        ("нет время 12", "время 12"),
        ("Нет, в 15:30", "в 15:30"),
        ("12", "в 12"),
        ("1200", "в 1200"),
        ("9:30", "в 9:30"),
        ("новый заголовок", "новый заголовок"),
    ],
)
def test_prepare_answer(answer, prepared) -> None:
    assert grammar.prepare_answer(answer) == prepared


# -- recurrence phrases ("каждый день в 9") ----------------------------------------------
# The fixed clock is Saturday 2026-09-26 14:00 Minsk.

RECURRING = [
    ("каждый день в 9 зарядка", (2026, 9, 27, 9, 0), "зарядка", "daily"),
    ("зарядка каждый день", (2026, 9, 27, 9, 0), "зарядка", "daily"),
    ("ежедневно в 8:30 таблетки", (2026, 9, 27, 8, 30), "таблетки", "daily"),
    ("каждое утро пить воду", (2026, 9, 27, 9, 0), "пить воду", "daily"),
    ("каждый вечер в 21:00 читать", (2026, 9, 26, 21, 0), "читать", "daily"),  # still ahead today
    ("каждый вечер читать", (2026, 9, 26, 19, 0), "читать", "daily"),
    ("по будням в 10 стендап", (2026, 9, 28, 10, 0), "стендап", "weekdays"),  # Saturday -> Monday
    ("каждый будний день в 10 стендап", (2026, 9, 28, 10, 0), "стендап", "weekdays"),
    ("каждый понедельник в 8:30 планёрка", (2026, 9, 28, 8, 30), "планёрка", "weekly:MON"),
    ("каждую пятницу в 18 отчёт", (2026, 10, 2, 18, 0), "отчёт", "weekly:FRI"),
    ("каждую среду в 19 йога", (2026, 9, 30, 19, 0), "йога", "weekly:WED"),
    ("каждое воскресенье в 10 звонок", (2026, 9, 27, 10, 0), "звонок", "weekly:SUN"),
    ("каждую неделю в 10 звонок", (2026, 9, 27, 10, 0), "звонок", "weekly:SUN"),
    ("every day at 7pm read", (2026, 9, 26, 19, 0), "read", "daily"),
    ("every weekday at 9 standup", (2026, 9, 28, 9, 0), "standup", "weekdays"),
    ("every monday at 9 standup", (2026, 9, 28, 9, 0), "standup", "weekly:MON"),
    ("every morning run", (2026, 9, 27, 9, 0), "run", "daily"),
]


@pytest.mark.parametrize(("text", "expected", "title", "rule"), RECURRING)
def test_recurrence_phrases(text, expected, title, rule) -> None:
    result = parse(text, use_fallback=False)
    assert (result.status, result.due, result.title, result.recurrence) == (
        "ok",
        local(*expected),
        title,
        rule,
    ), text


def test_a_series_needs_a_clear_first_time() -> None:
    result = parse("каждый день через 2 часа пить воду", use_fallback=False)
    assert result.status == "ask" and result.ask == ASK_VAGUE and result.recurrence is None


def test_a_series_can_start_on_a_named_date() -> None:
    result = parse("каждый день 25 октября в 10 зарядка", use_fallback=False)
    assert (result.due, result.recurrence) == (local(2026, 10, 25, 10, 0), "daily")


def test_a_weekday_series_never_starts_on_the_weekend() -> None:
    result = parse("по будням в субботу в 10 зарядка", use_fallback=False)
    assert result.due == local(2026, 10, 5, 10, 0) and result.recurrence == "weekdays"  # Monday


def test_plain_phrases_are_not_recurring() -> None:
    for text in ("в среду в 10 позвонить", "завтра в 9 зарядка", "позвонить в каждый банк в 10"):
        assert parse(text, use_fallback=False).recurrence is None, text


def test_the_dst_wall_time_of_a_series_start_is_kept() -> None:
    now = local(2026, 3, 28, 12, 0, BERLIN)
    result = grammar.parse_task_text("каждый день в 2:30 позвонить", now, BERLIN, DEFAULT)
    assert result.due == datetime(2026, 3, 29, 1, 30, tzinfo=UTC)  # the gap moves forward
    assert result.recurrence == "daily"


@pytest.mark.parametrize(
    ("rule", "ru", "en"),
    [
        ("daily", "каждый день", "every day"),
        ("weekdays", "по будням", "on weekdays"),
        ("weekly:MON", "каждый понедельник", "every Monday"),
        ("weekly:FRI", "каждую пятницу", "every Friday"),
        ("weekly:SUN", "каждое воскресенье", "every Sunday"),
    ],
)
def test_format_recurrence(rule, ru, en) -> None:
    assert grammar.format_recurrence(rule, "ru") == ru
    assert grammar.format_recurrence(rule, "en") == en
