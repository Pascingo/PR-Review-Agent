"""Offline and live evaluation runner for the PR review agent."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from dotenv import load_dotenv

from pr_reviewer.backend.agent import AgentConfig, ReviewError, is_temporary, review
from pr_reviewer.backend.llm_backend import LLMBackend
from pr_reviewer.backend.models import Finding, ReviewResult

ROOT = Path(__file__).resolve().parent
DEFAULT_DATASET = ROOT / "dataset.json"

# Seconds to wait before retrying a case whose review failed temporarily
# (429 rate limit, 5xx busy, no connection). At most ~2 minutes per case: long
# enough for a per-minute quota to recover, short enough that an exhausted
# daily quota ends the run instead of hanging it. A case that still fails is
# recorded as an error and left out of the rates.
RETRY_WAITS_S = (15, 30, 60)
# Pause between cases, so a run spreads its requests over time instead of
# hitting the per-minute limit in bursts.
DEFAULT_DELAY_S = 2.0


class _CountingClient:
    """Count API attempts without relying on trace filenames."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.requests = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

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
    """Calculate aggregate evaluation metrics.

    Reviews that failed (e.g. still rate-limited after all retries) are left
    out of the quality rates: they say nothing about the agent, and counting
    them as misses would make results depend on how busy the API was. They
    are reported as "errors"; requests and runtime still include them.
    """
    all_rows = list(results)
    rows = [row for row in all_rows if not row.get("error")]
    located = sum(row["location_detected"] for row in rows)
    diagnosed = sum(row["reason_correct"] for row in rows)
    categorized = sum(row.get("category_correct", 0) for row in rows)
    expected = sum(row["expected"] for row in rows)
    false_positives = sum(row["false_positives"] for row in rows)
    incorrect_reasons = sum(row["incorrect_reasons"] for row in rows)
    requests = sum(row["requests"] for row in all_rows)
    runtime = sum(row["duration_s"] for row in all_rows)
    return {
        "cases": len(all_rows),
        "completed": len(rows),
        "errors": len(all_rows) - len(rows),
        "buggy_cases": sum(row["buggy"] for row in all_rows),
        "clean_cases": sum(not row["buggy"] for row in all_rows),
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
        "llm_requests_per_pr": round(requests / len(all_rows), 4) if all_rows else 0.0,
        "runtime_s": round(runtime, 2),
        "runtime_s_per_pr": round(runtime / len(all_rows), 2) if all_rows else 0.0,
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


def review_with_retries(
    run_review: Callable[[], ReviewResult],
    waits_s: Iterable[float] = RETRY_WAITS_S,
    sleep: Callable[[float], None] = time.sleep,
) -> ReviewResult:
    """Run one review; on a temporary API failure, wait and try again.

    Non-temporary errors (an unusable answer) are raised at once. After the
    last wait, the last error is raised.
    """
    for wait_s in [*waits_s, None]:
        try:
            return run_review()
        except ReviewError as error:
            if wait_s is None or not is_temporary(error):
                raise
            print(f"  temporary API error, retrying in {wait_s:.0f} s: {error}", flush=True)
            sleep(wait_s)
    raise AssertionError("unreachable")


def evaluate_dataset(
    dataset: list[dict[str, Any]],
    backend: LLMBackend,
    use_tools: bool,
    trace_dir: Path,
    delay_s: float = 0.0,
    retry_waits_s: Iterable[float] = RETRY_WAITS_S,
    security_scan: bool = True,
) -> dict[str, Any]:
    """Run all cases against one model/tools configuration.

    security_scan=False reviews without the bandit hints, to measure them.
    """
    rows: list[dict[str, Any]] = []
    # The agent client's own quick retries also count towards the rate
    # limit; our slower retries above replace them.
    backend = replace(backend, max_retries=1)

    for position, case in enumerate(dataset):
        if position and delay_s:
            time.sleep(delay_s)
        repo = materialize_repo(case["repo_files"])
        case_traces = trace_dir / case["id"]
        result: ReviewResult | None = None
        error: str | None = None
        counted_client = _CountingClient(backend.get_client())
        started = time.perf_counter()
        try:
            result = review_with_retries(
                partial(
                    review,
                    case["diff"],
                    Path(repo.name),
                    backend,
                    AgentConfig(
                        use_tools=use_tools, trace_dir=case_traces, security_scan=security_scan
                    ),
                    client=counted_client,
                ),
                retry_waits_s,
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
                "group": case_group(case),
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
            "security_scan": security_scan,
        }
    )
    return {"summary": summary, "cases": rows}


def case_group(case: dict[str, Any]) -> str:
    """The case's group: "context" if finding the bug needs other files, else "diff"."""
    return case.get("group", "diff")


def group_rates(per_case: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Detection and diagnosis rate per case group, over all completed reviews.

    "context" cases have their bug in the diff, but its effect only shows in
    another file (a caller, an existing test). They show whether tools that
    look beyond the diff (read_file, run_tests) help.
    """
    groups: dict[str, dict[str, Any]] = {}
    for case in per_case:
        if not case["buggy"]:
            continue
        group = groups.setdefault(
            case["group"], {"bugs": 0, "reviews": 0, "located": 0, "diagnosed": 0}
        )
        group["bugs"] += 1
        group["reviews"] += case["runs"]
        group["located"] += case["located"]
        group["diagnosed"] += case["diagnosed"]
    for group in groups.values():
        reviews = group["reviews"]
        group["location_detection_rate"] = round(group["located"] / reviews, 4) if reviews else 0.0
        group["diagnosis_rate"] = round(group["diagnosed"] / reviews, 4) if reviews else 0.0
    return groups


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
    delay_s: float = DEFAULT_DELAY_S,
    security_scan: bool = True,
) -> dict[str, Any]:
    """Run the whole dataset `repeats` times and summarise the spread.

    LLM answers vary between runs, so one run cannot tell a real improvement
    from luck. The summary holds the mean of each metric (same keys as a
    single run, so existing reports keep working) plus its min/max under
    "spread"; "per_case" shows how often each case was located/diagnosed.
    """
    runs = [
        evaluate_dataset(
            dataset,
            backend,
            use_tools,
            trace_dir / f"run-{index + 1}",
            delay_s,
            security_scan=security_scan,
        )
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
    summary["errors"] = sum(run["summary"].get("errors", 0) for run in runs)
    summary["spread"] = spread

    per_case = []
    for index, case in enumerate(runs[0]["cases"]):
        rows = [run["cases"][index] for run in runs]
        completed = [row for row in rows if not row["error"]]
        per_case.append(
            {
                "id": case["id"],
                "group": case.get("group", "diff"),
                "buggy": case["buggy"],
                "located": sum(row["location_detected"] for row in completed),
                "diagnosed": sum(row["reason_correct"] for row in completed),
                "false_positives": sum(row["false_positives"] for row in completed),
                "errors": len(rows) - len(completed),
                # Out of how many completed reviews "located"/"diagnosed" count.
                "runs": len(completed),
            }
        )
    summary["by_group"] = group_rates(per_case)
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
    parser.add_argument(
        "--no-security-scan",
        dest="security_scan",
        action="store_false",
        help="review without the bandit hints (to measure whether they help)",
    )
    parser.add_argument("--trace-dir", type=Path, default=ROOT / "traces")
    parser.add_argument("--output", type=Path, default=ROOT / "results" / "latest.json")
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY_S,
        help=f"seconds to pause between cases (default {DEFAULT_DELAY_S:g})",
    )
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
        dataset,
        backend,
        args.use_tools,
        args.trace_dir,
        args.repeat,
        args.delay,
        security_scan=args.security_scan,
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
    if report["summary"]["errors"]:
        print(
            f"{report['summary']['errors']} review(s) failed even after retries "
            "and are left out of the rates (see 'error' per case)."
        )


if __name__ == "__main__":
    main()
