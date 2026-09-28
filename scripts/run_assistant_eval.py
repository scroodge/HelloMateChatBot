#!/usr/bin/env python3
"""Run HelloMate's offline assistant eval sets (tasks, extraction, /pause, memory filter).

No network and no model: safe for CI. Exits non-zero when overall accuracy is below
``--min-accuracy`` or when ANY case in a critical category fails (silent wrong answers and
"must ask instead of guessing" cases).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Support `python scripts/run_assistant_eval.py` without requiring a package install.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.evals.assistant_eval import (  # noqa: E402
    EvalDataError,
    gate_passes,
    load_all,
    render_report,
    run_all,
    summarize,
)

DEFAULT_DATASETS = [
    PROJECT_ROOT / "evals" / "assistant" / "task_parsing.jsonl",
    PROJECT_ROOT / "evals" / "assistant" / "memory_filter.jsonl",
    PROJECT_ROOT / "evals" / "assistant" / "web_search_prefilter.jsonl",
    PROJECT_ROOT / "evals" / "assistant" / "commitment_extraction.jsonl",
]


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, nargs="+", default=DEFAULT_DATASETS)
    parser.add_argument("--output-json", type=Path)
    parser.add_argument("--output-report", type=Path)
    parser.add_argument("--min-accuracy", type=float, default=1.0)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        cases = load_all(args.dataset)
    except (EvalDataError, OSError) as exc:
        print(f"Cannot load the dataset: {exc}", file=sys.stderr)
        return 2
    summary = summarize(run_all(cases))
    report = render_report(summary, args.min_accuracy)
    print(report)
    if args.output_json:
        args.output_json.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    if args.output_report:
        args.output_report.write_text(report, encoding="utf-8")
    return 0 if gate_passes(summary, args.min_accuracy) else 1


if __name__ == "__main__":
    raise SystemExit(main())
