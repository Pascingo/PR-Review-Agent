"""Offline and live evaluation runner for the PR review agent."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from dotenv import load_dotenv

from pr_reviewer.backend.agent import AgentConfig, ReviewError, review
from pr_reviewer.backend.llm_backend import LLMBackend
from pr_reviewer.backend.models import Finding, ReviewResult

ROOT = Path(__file__).resolve().parent
DEFAULT_DATASET = ROOT / "dataset.json"


class _CountingClient:
    """Count API attempts without relying on trace filenames."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.requests = 0
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create)
        )

    def _create(self, **kwargs: Any) -> Any:
        self.requests += 1
        return self.client.chat.completions.create(**kwargs)


def finding_matches_location(finding: Finding, planted: dict[str, Any]) -> bool:
    """Return whether a finding points to the planted file and nearby line."""
    return (
        finding.file == planted["file"]
        and finding.line is not None
        and abs(finding.line - planted["line"]) <= 2
    )


def finding_matches_reason(finding: Finding, planted: dict[str, Any]) -> bool:
    """Return whether a finding's message names the planted bug.

    Only the message counts. Whether a bug is filed as "bug" or "risk" is often
    a matter of taste (a race condition is both), so the category is scored
    separately (finding_matches_category) and does not decide the diagnosis.
    """
    message = finding.message.lower()
    return any(signal.lower() in message for signal in planted["signals"])


def finding_matches_category(finding: Finding, planted: dict[str, Any]) -> bool:
    """Return whether a finding uses the planted bug's category."""
    return finding.category.value == planted["category"]


def aggregate(results: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Calculate aggregate evaluation metrics."""
    rows = list(results)
    located = sum(row["location_detected"] for row in rows)
    diagnosed = sum(row["reason_correct"] for row in rows)
    categorized = sum(row.get("category_correct", 0) for row in rows)
    expected = sum(row["expected"] for row in rows)
    false_positives = sum(row["false_positives"] for row in rows)
    incorrect_reasons = sum(row["incorrect_reasons"] for row in rows)
    requests = sum(row["requests"] for row in rows)
    runtime = sum(row["duration_s"] for row in rows)
    return {
        "cases": len(rows),
        "buggy_cases": sum(row["buggy"] for row in rows),
        "clean_cases": sum(not row["buggy"] for row in rows),
        "bugs_located": located,
        "bugs_diagnosed": diagnosed,
        "bugs_expected": expected,
        "location_detection_rate": round(located / expected, 4) if expected else 0.0,
        "diagnosis_rate": round(diagnosed / expected, 4) if expected else 0.0,
        "category_rate": round(categorized / expected, 4) if expected else 0.0,
        "false_positives": false_positives,
        "false_positives_per_pr": round(false_positives / len(rows), 4) if rows else 0.0,
        "incorrect_reasons": incorrect_reasons,
        "llm_requests": requests,
        "llm_requests_per_pr": round(requests / len(rows), 4) if rows else 0.0,
        "runtime_s": round(runtime, 2),
        "runtime_s_per_pr": round(runtime / len(rows), 2) if rows else 0.0,
    }


def materialize_repo(repo_files: dict[str, str]) -> tempfile.TemporaryDirectory[str]:
    """Create a temporary repository containing one dataset PR state."""
    temp = tempfile.TemporaryDirectory()
    repo = Path(temp.name)
    for name, content in repo_files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return temp


def evaluate_dataset(
    dataset: list[dict[str, Any]],
    backend: LLMBackend,
    use_tools: bool,
    trace_dir: Path,
) -> dict[str, Any]:
    """Run all cases against one model/tools configuration."""
    rows: list[dict[str, Any]] = []

    for case in dataset:
        repo = materialize_repo(case["repo_files"])
        case_traces = trace_dir / case["id"]
        result: ReviewResult | None = None
        error: str | None = None
        counted_client = _CountingClient(backend.get_client())
        started = time.perf_counter()
        try:
            result = review(
                case["diff"],
                Path(repo.name),
                backend,
                AgentConfig(use_tools=use_tools, trace_dir=case_traces),
                client=counted_client,
            )
        except ReviewError as exc:
            error = str(exc)
        requests = counted_client.requests
        elapsed = round(time.perf_counter() - started, 2)

        findings = result.review.findings if result is not None else []
        planted = case["bug"]
        location_findings = (
            [finding for finding in findings if finding_matches_location(finding, planted)]
            if planted is not None
            else []
        )
        location_detected = bool(location_findings)
        diagnosed_findings = [
            finding for finding in location_findings if finding_matches_reason(finding, planted)
        ]
        reason_correct = bool(diagnosed_findings)
        category_correct = any(
            finding_matches_category(finding, planted) for finding in diagnosed_findings
        )
        false_positives = (
            sum(not finding_matches_location(finding, planted) for finding in findings)
            if planted is not None
            else len(findings)
        )
        incorrect_reasons = sum(
            not finding_matches_reason(finding, planted) for finding in location_findings
        )

        rows.append(
            {
                "id": case["id"],
                "name": case["name"],
                "buggy": planted is not None,
                "location_detected": int(location_detected),
                "reason_correct": int(reason_correct),
                "category_correct": int(category_correct),
                "expected": int(planted is not None),
                "false_positives": false_positives,
                "incorrect_reasons": incorrect_reasons,
                "findings": len(findings),
                "requests": requests,
                "duration_s": result.duration_s if result is not None else elapsed,
                "steps": result.steps if result is not None else 0,
                "error": error,
            }
        )
        repo.cleanup()

    summary = aggregate(rows)
    summary.update(
        {
            "provider": backend.name,
            "model": backend.model_name,
            "tools": use_tools,
        }
    )
    return {"summary": summary, "cases": rows}


# Metrics compared across repeated runs (mean, min and max are reported).
REPEATED_METRICS = (
    "location_detection_rate",
    "diagnosis_rate",
    "category_rate",
    "false_positives_per_pr",
    "llm_requests_per_pr",
    "runtime_s_per_pr",
)


def evaluate_repeated(
    dataset: list[dict[str, Any]],
    backend: LLMBackend,
    use_tools: bool,
    trace_dir: Path,
    repeats: int,
) -> dict[str, Any]:
    """Run the whole dataset `repeats` times and summarise the spread.

    LLM answers vary between runs, so one run cannot tell a real improvement
    from luck. The summary holds the mean of each metric (same keys as a
    single run, so existing reports keep working) plus its min/max under
    "spread"; "per_case" shows how often each case was located/diagnosed.
    """
    runs = [
        evaluate_dataset(dataset, backend, use_tools, trace_dir / f"run-{index + 1}")
        for index in range(repeats)
    ]
    return combine_runs(runs)


def combine_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge single-run reports into one report with means and spread."""
    summary = dict(runs[0]["summary"])
    spread: dict[str, dict[str, float]] = {}
    for metric in REPEATED_METRICS:
        values = [run["summary"][metric] for run in runs]
        summary[metric] = round(sum(values) / len(values), 4)
        spread[metric] = {"min": min(values), "max": max(values)}
    summary["repeats"] = len(runs)
    summary["spread"] = spread

    per_case = []
    for index, case in enumerate(runs[0]["cases"]):
        rows = [run["cases"][index] for run in runs]
        per_case.append(
            {
                "id": case["id"],
                "buggy": case["buggy"],
                "located": sum(row["location_detected"] for row in rows),
                "diagnosed": sum(row["reason_correct"] for row in rows),
                "false_positives": sum(row["false_positives"] for row in rows),
                "errors": sum(row["error"] is not None for row in rows),
                "runs": len(rows),
            }
        )
    return {"summary": summary, "per_case": per_case, "runs": runs}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate PR review configurations.")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--provider", default=os.environ.get("LLM_PROVIDER", "gemini"))
    parser.add_argument("--model", default=os.environ.get("LLM_MODEL"))
    parser.add_argument("--base-url", default=os.environ.get("LLM_BASE_URL"))
    parser.add_argument("--api-key-env", default=None)
    parser.add_argument("--tools", dest="use_tools", action="store_true")
    parser.add_argument("--no-tools", dest="use_tools", action="store_false")
    parser.set_defaults(use_tools=True)
    parser.add_argument("--trace-dir", type=Path, default=ROOT / "traces")
    parser.add_argument("--output", type=Path, default=ROOT / "results" / "latest.json")
    parser.add_argument(
        "--repeat",
        type=int,
        default=3,
        help="how often to run the whole dataset (default 3; results vary between runs)",
    )
    return parser.parse_args()


def main() -> None:
    load_dotenv()
    args = parse_args()
    if not args.model:
        raise SystemExit("Set --model or LLM_MODEL.")

    from pr_reviewer.backend.llm_backend import PROVIDERS

    if args.provider not in PROVIDERS:
        raise SystemExit(f"Unknown provider: {args.provider}")
    default_url, provider_key_env = PROVIDERS[args.provider]
    key_env = args.api_key_env or provider_key_env
    api_key = os.environ.get(key_env) if key_env else None
    if key_env and not api_key:
        raise SystemExit(f"{key_env} is not set.")

    backend = LLMBackend(
        name=args.provider,
        base_url=args.base_url or default_url,
        model_name=args.model,
        api_key=api_key,
    )
    dataset = json.loads(args.dataset.read_text(encoding="utf-8"))
    if args.repeat < 1:
        raise SystemExit("--repeat must be at least 1.")
    report = evaluate_repeated(
        dataset, backend, args.use_tools, args.trace_dir, args.repeat
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report["summary"], indent=2))
    unstable = [
        case["id"]
        for case in report["per_case"]
        if case["buggy"] and 0 < case["diagnosed"] < case["runs"]
    ]
    if unstable:
        print(f"Diagnosed in some runs but not all: {', '.join(unstable)}")


if __name__ == "__main__":
    main()
