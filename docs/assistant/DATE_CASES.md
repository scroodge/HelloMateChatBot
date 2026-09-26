# Date and time parsing: reference cases

Status: test specification for WI-3.2 (implementation) and WI-1.6 (eval set), 2026-09-26.
Decision and rationale: [ADR 0004](../adr/0004-date-parsing.md). All cases are synthetic.

Fixed clock for every case: **Saturday 2026-09-26 14:00** local time, owner timezone
`Europe/Minsk` (UTC+3, no DST). Expected values are local; storage converts to UTC
(`YYYY-MM-DDTHH:MM:SS+00:00`). DST behavior must additionally be tested with an injected
zone that has DST (for example `Europe/Berlin`), because Minsk has none.

## Defaults and ambiguity rules (own grammar; authoritative)

| # | Rule |
|---|---|
| R1 | "в N" / "at N" with N in 1–23 and no colon is an **hour**, never a day of month. Part-of-day words adjust it: вечера/дня/pm add 12 when N < 12; утра/am keep it. |
| R2 | A time that has already passed today moves to tomorrow; the confirmation shows the day explicitly. |
| R3 | Weekday: the first occurrence strictly after now (on Friday, "в пятницу" without a time means next Friday, with a time still ahead it means today). No time → default time. |
| R4 | Date only (weekday, "3 октября", "послезавтра") → default time `assistant_default_time` = 09:00. A date already past this year rolls to next year; the confirmation shows the year. |
| R5 | Parts of day without an hour: утром 09:00, днём 13:00, вечером 19:00 (also "tonight"); ночью → ask. |
| R6 | Invalid hours/minutes (25:00, 9:75) → reject and ask. |
| R7 | Unsupported or vague phrases ("в конце месяца", "после обеда") → ask, never guess. No time at all → ask "когда?" with a button "Без срока". |
| R8 | Title = text with the trigger phrase and the recognized time expression removed; empty title → ask for a title. |
| R9 | DST: a nonexistent local time (spring-forward gap) shifts forward; an ambiguous one (fall-back) uses the first occurrence. |
| R10 | The owner always sees the resolved result, for example "пятница, 2 октября, 10:00", and must confirm before anything is stored. |
| R11 | Relative offsets ("через 2 дня", "через неделю", "in 2 hours") keep the current clock time; the default time of R4 applies only to date-only absolute and weekday forms. Title stripping (R8) removes the leading trigger word and connectors: `напомни (мне)`, `remind me (to)`, and a leading `to` after the time expression is removed. |

## Single phrases

`dateparser` column = what `dateparser` 1.4.3 returned on its own with `RELATIVE_BASE`,
`PREFER_DATES_FROM=future` and `languages=["ru","en"]` (observed, for the record).

| Phrase | Expected (local) | `dateparser` alone |
|---|---|---|
| завтра в 9:30 | 2026-09-27 09:30 | ok |
| сегодня в 18:00 | 2026-09-26 18:00 | ok |
| через 2 часа | 2026-09-26 16:00 | ok |
| через полчаса | 2026-09-26 14:30 | ok |
| через 15 минут | 2026-09-26 14:15 | ok |
| в пятницу | 2026-10-02 09:00 | 2026-10-02 00:00 (time not defaulted) |
| в пятницу в 10 | 2026-10-02 10:00 | **wrong: 2026-09-10 00:00** |
| послезавтра | 2026-09-28 09:00 | 2026-09-28 14:00 (base time kept) |
| завтра вечером | 2026-09-27 19:00 | no result |
| 18:00 | 2026-09-26 18:00 | ok |
| в 18 | 2026-09-26 18:00 | **wrong: 2026-09-18** |
| через неделю | 2026-10-03 14:00 | ok |
| 1 октября в 12:00 | 2026-10-01 12:00 | ok |
| 3 октября | 2026-10-03 09:00 | 2026-10-03 00:00 (time not defaulted) |
| завтра в 9 утра | 2026-09-27 09:00 | no result |
| в 9 вечера | 2026-09-26 21:00 | no result |
| через 2 дня | 2026-09-28 14:00 | ok |
| 20 сентября | 2027-09-20 09:00 | 2027-09-20 00:00 |
| в 25:00 | reject, ask | none (ok) |
| в конце месяца | ask | none |
| после обеда | ask | none |
| купить хлеб | no time → ask "когда?" | none (ok) |
| tomorrow at 9:30 | 2026-09-27 09:30 | ok |
| in 2 hours | 2026-09-26 16:00 | ok |
| next friday | 2026-10-02 09:00 | no result |
| friday 10am | 2026-10-02 10:00 | ok |
| at 6pm | 2026-09-26 18:00 | ok |
| in half an hour | 2026-09-26 14:30 | no result |
| tonight | 2026-09-26 19:00 | no result |
| day after tomorrow | 2026-09-28 09:00 | 2026-09-28 14:00 |
| on oct 3 | 2026-10-03 09:00 | 2026-10-03 00:00 |

## Full sentences (time + title)

| Input | Expected time (local) | Expected title |
|---|---|---|
| позвонить маме завтра в 18:00 | 2026-09-27 18:00 | позвонить маме |
| напомни через 2 часа выпить воду | 2026-09-26 16:00 | выпить воду |
| в пятницу отправить отчёт | 2026-10-02 09:00 | отправить отчёт |
| в 18 позвонить в банк | 2026-09-26 18:00 | позвонить в банк |
| Позвонить в банк в 10:00 завтра | 2026-09-27 10:00 | Позвонить в банк |
| remind me tomorrow at 9 to call Anna | 2026-09-27 09:00 | call Anna (`dateparser` alone returned 14:00) |
| оплатить счёт 1 октября | 2026-10-01 09:00 | оплатить счёт |
| встреча с Аней в среду в 15:30 | 2026-09-30 15:30 | встреча с Аней |
| купить хлеб | none → ask | купить хлеб |

## Additional rule-driven cases to add when implementing

- Clock 19:00, "в 18" → tomorrow 18:00 with the day shown (R2).
- Friday 10:00, "в пятницу" → next Friday 09:00; "в пятницу в 15" → today 15:00 (R3).
- Clock 08:30, "в 9" → today 09:00; clock 21:00, "в 9" → tomorrow 09:00 (R1, R2).
- Fallback guard: residue "1" or "18" without colon, month word or unit is rejected (ADR 0004).
- Spring-forward and fall-back days with an injected DST zone (R9).

## Silent failures found while implementing WI-3.2 (all covered by tests)

Each of these first produced a confident wrong answer and now resolves correctly or asks:

- "3 октября 2026" left "2026" in the title; the year is now part of the date (also "Oct 3rd 2026").
- "2026-10-03 10:00" took only the time (tomorrow 10:00) and left the date in the title; ISO dates are
  now read, and any unread date-like token (`10/03`, `2026-10-03`) beside a readable time asks
  instead of guessing.
- "через 1.5 часа" was read as 1 May; a numeric date after "через"/"in" or before a unit is rejected.
- "послепослезавтра" matched "послезавтра" inside the word; keywords need word boundaries.
- `remind me tomorrow` lost "to" from "tomorrow" (trigger regex needs a word boundary).
- "в следующий вторник" left "в следующий" in the title.
- Numeric dates `дд.мм` and `дд.мм.гггг` are read by the grammar (day first); `dateparser` cannot read
  `03.10` and reads `10/03` month-first, so slash dates are always asked about.

## Found by the owner in the test bot (2026-09-26), fixed and covered

- "28 сентября позвонить маме в 1200": "в 1200" was ignored, the time silently became 09:00 and
  "в 1200" stayed in the title. Now `в 1200`, `в 0930`, `в 12.00`, `в 12 часов`, `в 12ч` and
  `время 12` are times; an unreadable `в <3+ digits>` beside a readable date asks instead of
  defaulting (a year such as "в 2026 году" is exempt).
- Editing with "нет время 12" replaced the whole title. Answers to "when?" and "edit" now drop a
  leading "нет,", read a bare number as an hour ("12" means "в 12"), and a time-only answer keeps
  the day of the draft. If that moment is already past the bot asks again instead of moving it.

## Recurrence phrases (added after M1)

Clock for these cases: Saturday 2026-09-26 14:00 Minsk. The result is the **first** occurrence plus a
rule (`daily`, `weekdays`, `weekly:MON`); the task service rolls it forward after that.

| Phrase | First occurrence | Rule |
|---|---|---|
| каждый день в 9 зарядка | 2026-09-27 09:00 (today's 09:00 has passed) | daily |
| каждое утро пить воду | 2026-09-27 09:00 | daily |
| каждый вечер читать | 2026-09-26 19:00 (still ahead) | daily |
| по будням в 10 стендап | 2026-09-28 10:00 (Saturday moves to Monday) | weekdays |
| каждый понедельник в 8:30 планёрка | 2026-09-28 08:30 | weekly:MON |
| каждую пятницу в 18 отчёт | 2026-10-02 18:00 | weekly:FRI |
| каждую неделю в 10 звонок | 2026-09-27 10:00 (the weekday of the first occurrence) | weekly:SUN |
| every monday at 9 standup | 2026-09-28 09:00 | weekly:MON |
| каждый день через 2 часа … | ask (no clear first time) | none |

Rules: a phrase without a time uses the default time; "каждый день 25 октября в 10" starts on that
date; a weekday series never starts on a weekend; the confirmation draft shows "🔁 Повторяется: …".
Editing a draft: a bare time keeps the series, a named day makes a one-off task, a new series
replaces the old one. Not supported yet (they stay in the title, visible in the draft): "каждые
2 часа", "каждый второй вторник", "раз в месяц", "каждое 1-е число".
