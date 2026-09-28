"""Offline eval sets for the personal assistant (WI-1.6).

Deterministic and network-free: the cases exercise the pure parts of the assistant (time
grammar, trigger and question recognition, the extraction pre-filter, validation of model
output, ``/pause`` grammar). The expectations are written by hand from
docs/assistant/DATE_CASES.md and from real failures, never copied from the code's output.

Each case is one JSON line::

    {"id": "...", "suite": "parse", "category": "silent-failure", "lang": "ru",
     "clock": "2026-09-26T14:00", "zone": "Europe/Minsk", "input": "...",
     "expect": {"status": "ok", "due": "2026-09-27T09:30", "title": "..."}}

Only the keys present in ``expect`` are compared. Times are local wall time in ``zone``
(``due``) or UTC (``due_utc``).

The memory-filter suites (WI-1.3) need no model either. ``memory_filter`` runs the deterministic
rules on ``input`` and, when they let the message through, validates the recorded ``model_output``
(what a good or a misbehaving evaluator might answer) with the same strict parser the bot uses.
``remember_trigger`` checks the explicit "запомни ..." parser. ``never-store`` is critical: a
secret, a task, chatter, a question or an invented fact must never be stored, whatever the model
says.

Categories in ``CRITICAL_CATEGORIES`` must pass 100%: they are the cases where a wrong answer
is silent (a confident wrong time) or where the bot must ask instead of guessing.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.services.assistant_memory_filter import extract_explicit
from app.services.assistant_memory_filter import parse_model_output as parse_memory_output
from app.services.assistant_memory_rules import skip_reason
from app.services.assistant_pause_service import parse_pause
from app.services.assistant_task_extractor import AssistantTaskExtractor, parse_model_output
from app.services.assistant_time_grammar import parse_task_text, strip_trigger, task_list_mode
from app.services.commitment_extractor import CommitmentExtractor
from app.services.commitment_extractor import parse_model_output as parse_commitment_output
from app.services.web_search_service import needs_search

CRITICAL_CATEGORIES = frozenset({"silent-failure", "never-guess", "never-store"})
LOCAL_FORMAT = "%Y-%m-%dT%H:%M"
UTC_FORMAT = "%Y-%m-%dT%H:%M:%S"


class EvalDataError(ValueError):
    """The dataset file is malformed."""


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    suite: str
    category: str
    lang: str
    input: str
    expect: dict[str, Any]
    clock: str = "2026-09-26T14:00"
    zone: str = "Europe/Minsk"
    default_time: str = "09:00"
    model_output: str | None = None
    note: str = ""


@dataclass(slots=True)
class Result:
    case: Case
    passed: bool
    actual: dict[str, Any]
    mismatches: list[str] = field(default_factory=list)


# -- running one case --------------------------------------------------------------------


def _now(case: Case) -> tuple[datetime, ZoneInfo]:
    zone = ZoneInfo(case.zone)
    return datetime.fromisoformat(case.clock).replace(tzinfo=zone).astimezone(UTC), zone


def _default_time(case: Case) -> time:
    hours, minutes = case.default_time.split(":")
    return time(int(hours), int(minutes))


def _local(moment: datetime | None, zone: ZoneInfo) -> str | None:
    return moment.astimezone(zone).strftime(LOCAL_FORMAT) if moment else None


def _run_parse(case: Case) -> dict[str, Any]:
    now, zone = _now(case)
    parsed = parse_task_text(case.input, now, zone, _default_time(case), use_fallback=False)
    return {
        "status": parsed.status,
        "title": parsed.title,
        "ask": parsed.ask,
        "recurrence": parsed.recurrence,
        "rolled": parsed.rolled_to_tomorrow,
        "due": _local(parsed.due, zone),
        "due_utc": parsed.due.astimezone(UTC).strftime(UTC_FORMAT) if parsed.due else None,
    }


def _run_trigger(case: Case) -> dict[str, Any]:
    matched, rest = strip_trigger(case.input)
    return {"matched": matched, "rest": rest}


def _run_list_query(case: Case) -> dict[str, Any]:
    return {"mode": task_list_mode(case.input)}


def _run_prefilter(case: Case) -> dict[str, Any]:
    now, zone = _now(case)
    verdict = AssistantTaskExtractor.classify(case.input, now, zone, _default_time(case))
    return {"candidate": verdict.is_candidate, "strong": verdict.strong}


def _run_model_output(case: Case) -> dict[str, Any]:
    parsed = parse_model_output(case.model_output or "", case.input)
    if parsed is None:
        return {"parsed": None}
    return {"parsed": {"is_task": parsed.is_task, "title": parsed.title, "when": parsed.when}}


def _run_pause(case: Case) -> dict[str, Any]:
    now, zone = _now(case)
    return {"until": _local(parse_pause(case.input, now, zone), zone)}


def _run_web_search_prefilter(case: Case) -> dict[str, Any]:
    return {"needs_search": needs_search(case.input)}


def _run_commitment_prefilter(case: Case) -> dict[str, Any]:
    return {"candidate": CommitmentExtractor.classify(case.input).is_candidate}


def _run_commitment_model_output(case: Case) -> dict[str, Any]:
    parsed = parse_commitment_output(case.model_output or "", case.input)
    if parsed is None:
        return {"parsed": None}
    return {
        "parsed": {
            "is_commitment": parsed.is_commitment,
            "title": parsed.title,
            "when": parsed.when,
        }
    }


def _run_memory_filter(case: Case) -> dict[str, Any]:
    reason = skip_reason(case.input)
    if reason is not None:
        return {"stored": False, "reason": reason}
    verdict = parse_memory_output(case.model_output or "", case.input)
    if not verdict.store:
        return {"stored": False, "reason": verdict.reason}
    return {
        "stored": True,
        "reason": "",
        "content": verdict.content,
        "category": verdict.category,
        "permanence": verdict.permanence,
    }


def _run_remember_trigger(case: Case) -> dict[str, Any]:
    return {"payload": extract_explicit(case.input)}


SUITES: dict[str, Callable[[Case], dict[str, Any]]] = {
    "parse": _run_parse,
    "trigger": _run_trigger,
    "list_query": _run_list_query,
    "prefilter": _run_prefilter,
    "model_output": _run_model_output,
    "pause": _run_pause,
    "web_search_prefilter": _run_web_search_prefilter,
    "memory_filter": _run_memory_filter,
    "remember_trigger": _run_remember_trigger,
    "commitment_prefilter": _run_commitment_prefilter,
    "commitment_model_output": _run_commitment_model_output,
}


def run_case(case: Case) -> Result:
    try:
        actual = SUITES[case.suite](case)
    except Exception as exc:  # a crash is a failed case, not a crashed run
        return Result(case, False, {"error": repr(exc)}, [f"raised {exc!r}"])
    mismatches = [
        f"{key}: expected {expected!r}, got {actual.get(key)!r}"
        for key, expected in case.expect.items()
        if actual.get(key) != expected
    ]
    return Result(case, not mismatches, actual, mismatches)


# -- dataset -----------------------------------------------------------------------------


def load_cases(path: Path) -> list[Case]:
    cases: list[Case] = []
    seen: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            case = Case(**json.loads(line))
        except (json.JSONDecodeError, TypeError) as exc:
            raise EvalDataError(f"{path.name}:{number}: {exc}") from None
        if case.suite not in SUITES:
            raise EvalDataError(f"{path.name}:{number}: unknown suite {case.suite!r}")
        if case.id in seen:
            raise EvalDataError(f"{path.name}:{number}: duplicate id {case.id!r}")
        if not case.expect:
            raise EvalDataError(f"{path.name}:{number}: {case.id} has no expectations")
        if case.suite in ("model_output", "commitment_model_output") and case.model_output is None:
            raise EvalDataError(f"{path.name}:{number}: {case.id} needs model_output")
        seen.add(case.id)
        cases.append(case)
    if not cases:
        raise EvalDataError(f"{path.name} has no cases")
    return cases


def load_all(paths: list[Path]) -> list[Case]:
    """Load several dataset files; ids must be unique across all of them."""

    cases: list[Case] = []
    seen: set[str] = set()
    for path in paths:
        for case in load_cases(path):
            if case.id in seen:
                raise EvalDataError(f"{path.name}: duplicate id {case.id!r} across datasets")
            seen.add(case.id)
            cases.append(case)
    return cases


def run_all(cases: list[Case]) -> list[Result]:
    return [run_case(case) for case in cases]


# -- reporting ---------------------------------------------------------------------------


def summarize(results: list[Result]) -> dict[str, Any]:
    by_suite: dict[str, list[bool]] = defaultdict(list)
    by_category: dict[str, list[bool]] = defaultdict(list)
    for result in results:
        by_suite[result.case.suite].append(result.passed)
        by_category[result.case.category].append(result.passed)

    def rate(values: list[bool]) -> dict[str, Any]:
        return {"cases": len(values), "passed": sum(values), "accuracy": sum(values) / len(values)}

    failures = [r for r in results if not r.passed]
    return {
        "cases": len(results),
        "passed": len(results) - len(failures),
        "accuracy": (len(results) - len(failures)) / len(results),
        "by_suite": {name: rate(values) for name, values in sorted(by_suite.items())},
        "by_category": {name: rate(values) for name, values in sorted(by_category.items())},
        "critical_failures": [
            r.case.id for r in failures if r.case.category in CRITICAL_CATEGORIES
        ],
        "failures": [
            {
                "id": r.case.id,
                "suite": r.case.suite,
                "category": r.case.category,
                "input": r.case.input,
                "mismatches": r.mismatches,
            }
            for r in failures
        ],
    }


def gate_passes(summary: dict[str, Any], min_accuracy: float) -> bool:
    """The CI gate: overall accuracy at least ``min_accuracy`` and no critical failure at all."""

    return summary["accuracy"] >= min_accuracy and not summary["critical_failures"]


def render_report(summary: dict[str, Any], min_accuracy: float) -> str:
    verdict = "PASS" if gate_passes(summary, min_accuracy) else "FAIL"
    lines = [
        "# HelloMate assistant eval",
        "",
        f"Cases: {summary['cases']} | passed: {summary['passed']} ({summary['accuracy']:.1%}) "
        f"| gate: {verdict} (min {min_accuracy:.0%}, critical categories must be 100%)",
        "",
        "| Suite | Cases | Passed | Accuracy |",
        "| --- | ---: | ---: | ---: |",
    ]
    for name, data in summary["by_suite"].items():
        lines.append(f"| {name} | {data['cases']} | {data['passed']} | {data['accuracy']:.1%} |")
    lines += ["", "| Category | Cases | Passed | Accuracy |", "| --- | ---: | ---: | ---: |"]
    for name, data in summary["by_category"].items():
        marker = " (critical)" if name in CRITICAL_CATEGORIES else ""
        lines.append(
            f"| {name}{marker} | {data['cases']} | {data['passed']} | {data['accuracy']:.1%} |"
        )
    if summary["failures"]:
        lines += ["", "## Failures", ""]
        for failure in summary["failures"]:
            head = f"{failure['suite']}/{failure['category']}"
            lines.append(f"- `{failure['id']}` ({head}): `{failure['input']}`")
            lines += [f"  - {mismatch}" for mismatch in failure["mismatches"]]
    return "\n".join(lines) + "\n"
