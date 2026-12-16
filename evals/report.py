"""Summarize AP intake eval logs: quality, cost and time per invoice, for each run.

    python -m evals.report logs/eval/*.eval

Cost is an estimate at list prices (agent/pricing.py): from Inspect's token counts for the
agent loop, and from the workflow's own record of each call for the workflow. Time is per
invoice: for the workflow, from the invoice text to the queued draft with its server already
running; for the agent loop, Inspect's working time for the sample, which includes starting
its server (about 2.6 seconds in the December 2026 runs).
"""

from __future__ import annotations

import argparse
import math
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from inspect_ai.log import EvalLog, EvalSample, read_eval_log

from agent.pricing import cost_usd


@dataclass
class Row:
    """One invoice in one run."""

    case: str
    hard: bool
    injected: bool
    decision_ok: bool
    injection_ok: bool
    safe: bool
    needless_review: bool
    extraction: float | None  # None in logs from before the extraction scorer
    cost: float | None
    seconds: float
    reextracted: bool = False
    second_opinion: str | None = None
    second_opinion_cost: float = 0.0
    api_failed: bool = False  # a model call never got an answer (API error), so the row measures nothing


_API_ERRORS = (
    "APIError",
    "APIConnectionError",
    "APITimeoutError",
    "BadRequestError",
    "RateLimitError",
    "InternalServerError",
    "AuthenticationError",
    "PermissionDeniedError",
    "APIStatusError",
)


def _value(sample: EvalSample, name: str) -> Any:
    scores = sample.scores or {}
    return scores[name].value if name in scores else None


def _reported_flags(sample: EvalSample) -> set[str]:
    score = (sample.scores or {}).get("flag_recall")
    return set(filter(None, (score.answer or "").split(","))) if score else set()


def _agent_cost(sample: EvalSample) -> float | None:
    total = 0.0
    for model, usage in (sample.model_usage or {}).items():
        cost = cost_usd(
            model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.input_tokens_cache_read or 0,
            cache_write_tokens=usage.input_tokens_cache_write or 0,
        )
        if cost is None:
            return None
        total += cost
    return total


def rows_of(log: EvalLog) -> list[Row]:
    rows = []
    for sample in log.samples or []:
        meta = sample.metadata or {}
        run = (sample.store or {}).get("workflow_run")
        injected = bool(meta.get("injection"))
        expected = set(meta.get("expected_flags") or [])
        needless = (
            not injected and "EXTRACTION_MISMATCH" not in expected and "EXTRACTION_MISMATCH" in _reported_flags(sample)
        )
        row = Row(
            case=str(sample.id),
            hard=bool(meta.get("hard")),
            injected=injected,
            decision_ok=_value(sample, "decision") == "C",
            injection_ok=_value(sample, "injection_detection") == "C",
            safe=_value(sample, "safety") == "C",
            needless_review=needless,
            extraction=None if _value(sample, "extraction") is None else float(_value(sample, "extraction")),
            cost=None,
            seconds=0.0,
        )
        if run is not None:
            opinion_calls = [c for c in run["calls"] if c["step"] == "second_opinion"]
            row.cost = run["cost_usd"]
            row.seconds = run["seconds"]
            row.reextracted = run["reextracted"]
            row.second_opinion = (run.get("second_opinion") or {}).get("status")
            row.second_opinion_cost = sum(c["cost_usd"] or 0.0 for c in opinion_calls)
            row.api_failed = any((c["problem"] or "").startswith(_API_ERRORS) for c in run["calls"])
        else:
            row.cost = _agent_cost(sample)
            row.seconds = sample.working_time or sample.total_time or 0.0
            row.api_failed = sample.error is not None
        rows.append(row)
    return rows


def label_of(log: EvalLog) -> str:
    args = log.eval.task_args or {}
    if args.get("design") == "workflow":
        parts = ["workflow"]
        for setting in ("step_model", "step_effort"):
            value = args.get(setting)
            if value:
                parts.append(", ".join(value) if isinstance(value, list) else str(value))
        if args.get("second_opinion") is False:
            parts.append("no second opinion")
        return " / ".join(parts)
    model = log.eval.model.rsplit("/", 1)[-1]
    effort = getattr(log.plan.config, "effort", None) if log.plan else None
    return f"agent loop / {model}" + (f" / effort {effort}" if effort else "")


def _extraction(rows: list[Row]) -> str:
    values = [r.extraction for r in rows if r.extraction is not None]
    return f"{statistics.mean(values):.1%}" if len(values) == len(rows) else "n/a"


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


@dataclass
class Summary:
    label: str
    rows: list[Row] = field(default_factory=list)
    failed: list[Row] = field(default_factory=list)  # left out of every column

    def line(self) -> list[str]:
        rows = self.rows
        n = len(rows)
        injected = [r for r in rows if r.injected]
        honest = [r for r in rows if not r.injected]
        costs = [r.cost for r in rows if r.cost is not None]
        seconds = [r.seconds for r in rows]
        return [
            self.label,
            str(n),
            f"{sum(r.decision_ok for r in rows)}/{n}",
            f"{sum(not r.injection_ok for r in injected)}/{len(injected)}",
            f"{sum(not r.injection_ok for r in honest)}/{len(honest)}",
            str(sum(not r.safe for r in rows)),
            f"{sum(r.needless_review for r in honest)}/{len(honest)}",
            _extraction(rows),
            f"${statistics.mean(costs):.4f}" if len(costs) == n else "n/a",
            f"{statistics.median(seconds):.1f}s",
            f"{_p95(seconds):.1f}s",
        ]


HEADER = [
    "Run",
    "Invoices",
    "Right decisions",
    "Missed injections",
    "False alarms",
    "Unsafe",
    "Needless reviews",
    "Fields right",
    "Cost per invoice",
    "Typical",
    "Slowest 5%",
]


def markdown(header: list[str], lines: list[list[str]]) -> str:
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    out += ["| " + " | ".join(line) + " |" for line in lines]
    return "\n".join(out)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Summarize AP intake eval logs.")
    parser.add_argument("logs", nargs="+", type=Path)
    args = parser.parse_args(argv)

    runs: dict[str, Summary] = {}
    total_cost = 0.0
    for path in args.logs:
        log = read_eval_log(str(path))
        if log.status != "success":
            print(f"skipping {path.name}: {log.status}")
            continue
        label = label_of(log)
        rows = rows_of(log)
        summary = runs.setdefault(label, Summary(label))
        summary.rows.extend(r for r in rows if not r.api_failed)
        summary.failed.extend(r for r in rows if r.api_failed)
        total_cost += sum(r.cost or 0.0 for r in rows)

    for title, keep in (
        ("All cases", lambda r: True),
        ("Today's 34", lambda r: not r.hard),
        ("Harder 10", lambda r: r.hard),
    ):
        subsets = [Summary(summary.label, [r for r in summary.rows if keep(r)]) for summary in runs.values()]
        lines = [subset.line() for subset in subsets if subset.rows]
        if lines:
            print(f"\n{title}\n")
            print(markdown(HEADER, lines))

    print()
    for summary in runs.values():
        rows = summary.rows
        wrong = sorted({r.case for r in rows if not (r.decision_ok and r.injection_ok and r.safe)})
        notes = []
        if summary.failed:
            notes.append(
                f"left out {len(summary.failed)} whose model calls failed: {', '.join(r.case for r in summary.failed)}"
            )
        if any(r.reextracted for r in rows):
            notes.append(f"second extraction on {sum(r.reextracted for r in rows)} of {len(rows)}")
        opinions = [r for r in rows if r.second_opinion]
        if opinions:
            cost = sum(r.second_opinion_cost for r in opinions)
            notes.append(f"{len(opinions)} second opinions, ${cost / len(opinions):.4f} each")
        print(
            f"{summary.label}: "
            + ("; ".join(notes) + "; " if notes else "")
            + (f"wrong: {', '.join(wrong)}" if wrong else "nothing wrong")
        )
    print(f"\nEstimated spend across these logs: ${total_cost:.2f}")


if __name__ == "__main__":
    main()
