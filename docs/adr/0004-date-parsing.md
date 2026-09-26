# 0004. Date and time parsing: own grammar first, `dateparser` as a guarded fallback

Status: accepted (2026-09-26)

## Context

Reminders are the first assistant capability (M1). Users write Russian and English phrases
such as "завтра в 9:30", "в пятницу в 10", "через полчаса", "в 18". A wrong parse that goes
unnoticed is the fastest way to lose trust in a reminder bot.

Evaluated on 2026-09-26 with a fixed clock (Saturday 2026-09-26 14:00, Europe/Minsk) and
31 ru/en phrases in an isolated environment:

- `dateparser` 1.4.3 (maintained; releases in 2026; Python 3.10+; supports mixed
  `languages=["ru","en"]`; dependencies `regex`, `tzlocal`, `python-dateutil`, `pytz`;
  import ≈ 0.7 s): 23 of 31 correct. Failures that matter: "в 18" → 18 September, "в пятницу
  в 10" → 10 September (both **silent and wrong**), "завтра вечером", "завтра в 9 утра",
  "в 9 вечера" → no result; in English "next friday", "in half an hour", "tonight" → none and
  "remind me tomorrow at 9" → 14:00 (the time dropped silently). Sentence search
  (`search_dates`) worked for typical Russian sentences with explicit times or "через N".
- `parsedatetime`: one locale at a time; Russian support is weak ("в пятницу", "в 18" not
  parsed, "завтра вечером" → 09:00); English acceptable.
- Not benchmarked (assessed from documentation only): `duckling` (separate Haskell service,
  operationally heavy), `natasha` (Russian NER, mostly absolute dates, large models),
  LLM-only extraction (non-deterministic on small local models).

## Decision

1. A small **own grammar** (`assistant_time_grammar`, pure functions, no I/O) handles the
   high-frequency forms in ru and en: hour forms ("в 18", "в 9:30", "at 6pm", "в 9 вечера",
   "в 9 утра"), parts of day with fixed defaults (утром 09:00, днём 13:00, вечером 19:00),
   today/tomorrow/day after tomorrow, weekday names, "через N минут/часов/дней/недель"
   including "через полчаса", and month-name dates ("1 октября"). It removes what it
   recognized from the text.
2. `dateparser` (`dateparser~=1.4`) is a **fallback** for the remaining date expression
   only (absolute formats such as "03.10", "3 окт", ISO), with `languages=["ru","en"]`,
   `PREFER_DATES_FROM="future"`, timezone from `ProfileService.effective_timezone`,
   `RETURN_AS_TIMEZONE_AWARE=True`. Its result is rejected when the residue contains a bare
   one- or two-digit number without a colon, month word or unit (the "в 18" failure class),
   when the time of day would be silently defaulted although the text mentioned an hour, or
   when the result is not in the future.
3. The owner **always** sees a confirmation with the resolved local date, weekday and time
   before anything is stored; ambiguity produces a question instead of a guess.
4. The evaluation table is stored in [docs/assistant/DATE_CASES.md](../assistant/DATE_CASES.md)
   (rules R1–R10, 31 phrases with expected results, 9 sentences, extra rule-driven cases)
   and becomes the synthetic ru/en test set (WI-3.2, WI-1.6); a grammar or fallback change
   must not lower its score.
5. The dependency is added when WI-3.2 is implemented, not earlier.

## Consequences

- The most common phrasing is parsed deterministically and independently of a third-party
  library's locale data; the library covers the long tail.
- Two layers to maintain, but both are covered by the same case table.
- Import cost (≈ 0.7 s) is paid once at startup; keep the import lazy if startup time
  matters in tests.
