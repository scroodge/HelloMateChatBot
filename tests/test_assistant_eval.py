"""The assistant eval sets (WI-1.6): the gate passes today and drops visibly on a regression."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

from app.evals import assistant_eval
from app.evals.assistant_eval import (
    CRITICAL_CATEGORIES,
    Case,
    EvalDataError,
    gate_passes,
    load_all,
    load_cases,
    render_report,
    run_all,
    run_case,
    summarize,
)
from app.services import assistant_time_grammar as grammar

ROOT = Path(__file__).resolve().parent.parent
DATASETS = [
    ROOT / "evals" / "assistant" / "task_parsing.jsonl",
    ROOT / "evals" / "assistant" / "memory_filter.jsonl",
    ROOT / "evals" / "assistant" / "web_search_prefilter.jsonl",
    ROOT / "evals" / "assistant" / "commitment_extraction.jsonl",
]
DATE_CASES = ROOT / "docs" / "assistant" / "DATE_CASES.md"

sys.path.insert(0, str(ROOT / "scripts"))
import run_assistant_eval  # noqa: E402


@pytest.fixture(scope="module")
def cases() -> list[Case]:
    return load_all(DATASETS)


# -- the dataset today -------------------------------------------------------------------


def test_the_gate_passes_on_the_current_code(cases) -> None:
    summary = summarize(run_all(cases))
    assert summary["failures"] == [], render_report(summary, 1.0)
    assert summary["accuracy"] == 1.0 and gate_passes(summary, 1.0)


def test_the_dataset_is_big_and_covers_every_suite_and_the_critical_categories(cases) -> None:
    assert len(cases) >= 150
    assert {c.suite for c in cases} == set(assistant_eval.SUITES)
    assert CRITICAL_CATEGORIES <= {c.category for c in cases}
    assert {c.lang for c in cases} == {"ru", "en"}


def test_the_ids_are_unique_and_every_case_states_an_expectation(cases) -> None:
    assert len({c.id for c in cases}) == len(cases)
    assert all(c.expect for c in cases)


def test_every_phrase_of_date_cases_md_is_in_the_dataset(cases) -> None:
    """The document and the eval set must not drift apart."""

    text = DATE_CASES.read_text(encoding="utf-8")
    phrases: set[str] = set()
    for section in ("## Single phrases", "## Full sentences (time + title)"):
        block = text.split(section, 1)[1].split("\n## ", 1)[0]
        for row in block.splitlines():
            match = re.match(r"^\| ([^|]+?) \|", row)
            if match and not match.group(1).startswith(("Phrase", "Input", "---")):
                phrases.add(match.group(1).strip())
    assert len(phrases) >= 35
    inputs = {c.input for c in cases if c.suite == "parse"}
    assert sorted(p for p in phrases if p not in inputs) == []


# -- a regression must be visible --------------------------------------------------------


def test_breaking_the_evening_rule_drops_the_score_and_names_the_cases(cases, monkeypatch) -> None:
    real = grammar._apply_suffix

    def broken(hour, suffix):
        if suffix in ("вечера", "вечером", "pm"):
            return hour  # "в 9 вечера" would silently become 09:00
        return real(hour, suffix)

    monkeypatch.setattr(grammar, "_apply_suffix", broken)
    summary = summarize(run_all(cases))
    assert summary["accuracy"] < 1.0 and not gate_passes(summary, 1.0)
    failed = {f["input"] for f in summary["failures"]}
    assert "в 9 вечера" in failed and "at 6pm" in failed
    report = render_report(summary, 1.0)
    assert "gate: FAIL" in report and "в 9 вечера" in report


def test_a_wrong_silent_answer_fails_the_gate_even_at_a_low_threshold(cases, monkeypatch) -> None:
    """A critical category (a confident wrong time) can never be traded for overall accuracy."""

    monkeypatch.setattr(grammar, "_TIME_LEFTOVER", re.compile("(?!x)x"))  # never matches
    summary = summarize(run_all(cases))
    assert summary["critical_failures"]  # "завтра позвонить в 12345" now guesses a time
    assert summary["accuracy"] > 0.9
    assert not gate_passes(summary, 0.5)  # 50% overall would otherwise be plenty


def test_breaking_the_weekday_rule_is_caught_in_the_recurrence_category(cases, monkeypatch) -> None:
    monkeypatch.setattr(grammar, "_skip_weekend", lambda due, zone: due)
    summary = summarize(run_all(cases))
    assert "recurrence" in {f["category"] for f in summary["failures"]}


def test_a_crashing_case_is_a_failed_case_not_a_crashed_run() -> None:
    case = Case("x", "parse", "single", "ru", "текст", {"status": "ok"}, zone="Nowhere/Land")
    result = run_case(case)
    assert not result.passed and "raised" in result.mismatches[0]


def test_only_the_keys_named_in_expect_are_compared() -> None:
    right = Case(
        "x", "parse", "single", "ru", "завтра в 9:30 позвонить", {"due": "2026-09-27T09:30"}
    )
    assert run_case(right).passed
    wrong = Case(
        "y", "parse", "single", "ru", "завтра в 9:30 позвонить", {"due": "2026-09-27T09:31"}
    )
    result = run_case(wrong)
    assert not result.passed and "due" in result.mismatches[0]


# -- loading and the command line --------------------------------------------------------


def line(**overrides) -> str:
    data = {
        "id": "a",
        "suite": "parse",
        "category": "single",
        "lang": "ru",
        "input": "завтра в 9",
        "expect": {"due": "2026-09-27T09:00"},
    }
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json",
        line(suite="nope"),
        line(expect={}),
        line(unknown_field=1),
        line() + "\n" + line(),  # duplicate id
        line(suite="model_output"),  # needs model_output
    ],
)
def test_a_malformed_dataset_is_rejected(tmp_path, content) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(EvalDataError):
        load_cases(path)


def test_the_cli_writes_reports_and_returns_zero_when_the_gate_passes(tmp_path, capsys) -> None:
    out_json, out_md = tmp_path / "r.json", tmp_path / "r.md"
    code = run_assistant_eval.main(["--output-json", str(out_json), "--output-report", str(out_md)])
    assert code == 0
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["accuracy"] == 1.0 and data["failures"] == []
    assert "gate: PASS" in out_md.read_text(encoding="utf-8")
    assert "assistant eval" in capsys.readouterr().out


def test_the_cli_returns_one_on_a_regression_and_two_on_a_bad_dataset(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(grammar, "_recurrence_rule", lambda parts, due, zone: None)
    assert run_assistant_eval.main(["--min-accuracy", "0.99"]) == 1  # series lose their rule

    missing = tmp_path / "missing.jsonl"
    assert run_assistant_eval.main(["--dataset", str(missing)]) == 2


# -- the memory filter suites (WI-1.3) -----------------------------------------------------


def test_never_store_is_a_critical_category_with_real_coverage(cases) -> None:
    assert "never-store" in CRITICAL_CATEGORIES
    never = [c for c in cases if c.category == "never-store"]
    assert len(never) >= 30
    assert {c.lang for c in never} == {"ru", "en"}
    reasons = {c.expect["reason"] for c in never}
    assert {
        "secret",
        "task",
        "chatter",
        "question",
        "command",
        "unclear",
        "not_grounded",
    } <= reasons


def test_a_secret_the_rules_miss_fails_the_critical_gate(cases, monkeypatch) -> None:
    from app.services import assistant_memory_rules

    monkeypatch.setattr(assistant_memory_rules, "looks_secret", lambda text: False)
    summary = summarize(run_all([c for c in cases if c.suite == "memory_filter"]))
    assert summary["critical_failures"], "disabling the secret rule must trip the gate"
    assert not gate_passes(summary, 0.0)


def test_a_model_that_stores_a_password_is_stopped_by_the_code_guard(cases) -> None:
    case = next(c for c in cases if c.id == "mem-guard-001")
    assert run_case(case).passed
    assert "store" in (case.model_output or "")  # the recorded model answer says: store it


def test_the_scripts_default_runs_every_dataset() -> None:
    assert run_assistant_eval.DEFAULT_DATASETS == DATASETS
    assert run_assistant_eval.main([]) == 0
