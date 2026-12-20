"""Tests for Task D's evaluation logic."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx2
import openai
import pytest
from pytest import approx

from evaluation import evaluate
from evaluation.evaluate import (
    _CountingClient,
    aggregate,
    combine_runs,
    finding_matches_category,
    finding_matches_location,
    finding_matches_reason,
    materialize_repo,
    review_with_retries,
)
from pr_reviewer.backend.agent import ReviewError, _added_lines, _changed_python_files
from pr_reviewer.backend.models import Category, Finding, Review, ReviewResult, Severity
from pr_reviewer.backend.tools import Toolbox


def finding(
    file: str, line: int | None, message: str, category: Category = Category.BUG
) -> Finding:
    return Finding(
        file=file,
        line=line,
        category=category,
        severity=Severity.HIGH,
        message=message,
        confidence=0.9,
    )


def test_finding_location_matches_nearby_line() -> None:
    planted = {"file": "calc.py", "line": 3}
    assert finding_matches_location(finding("calc.py", 4, "Could divide by zero"), planted)


def test_finding_reason_depends_on_signal_not_category() -> None:
    planted = {"category": "bug", "signals": ["indentationerror", "syntax error"]}
    assert finding_matches_reason(
        finding("step_loop.py", 3, "IndentationError: expected an indented block"), planted
    )
    assert not finding_matches_reason(
        finding("step_loop.py", 3, "The loop may continue too long"), planted
    )
    # A right reason filed under another category is still the right reason;
    # the category is scored on its own.
    risk = finding("step_loop.py", 3, "Syntax error", Category.RISK)
    assert finding_matches_reason(risk, planted)
    assert not finding_matches_category(risk, planted)


def test_finding_location_in_wrong_file_does_not_match() -> None:
    planted = {"file": "calc.py", "line": 3}
    assert not finding_matches_location(finding("other.py", 3, "Division by zero"), planted)


def test_aggregate_calculates_detection_and_noise() -> None:
    rows = [
        {
            "location_detected": 1,
            "reason_correct": 0,
            "expected": 1,
            "false_positives": 1,
            "incorrect_reasons": 1,
            "requests": 2,
            "duration_s": 3.0,
            "buggy": True,
        },
        {
            "location_detected": 0,
            "reason_correct": 0,
            "expected": 1,
            "false_positives": 0,
            "incorrect_reasons": 0,
            "requests": 1,
            "duration_s": 1.0,
            "buggy": True,
        },
        {
            "location_detected": 0,
            "reason_correct": 0,
            "expected": 0,
            "false_positives": 2,
            "incorrect_reasons": 0,
            "requests": 1,
            "duration_s": 2.0,
            "buggy": False,
        },
    ]
    summary = aggregate(rows)
    assert summary["location_detection_rate"] == 0.5
    assert summary["diagnosis_rate"] == 0.0
    assert summary["incorrect_reasons"] == 1
    assert summary["false_positives_per_pr"] == 1.0
    assert summary["llm_requests_per_pr"] == approx(4 / 3, abs=0.0001)


def test_counting_client_counts_failed_request_attempts() -> None:
    def create(**kwargs: object) -> None:
        raise RuntimeError("request failed")

    client = _CountingClient(
        SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    )
    with pytest.raises(RuntimeError, match="request failed"):
        client.chat.completions.create()

    assert client.requests == 1


def load_dataset() -> list[dict]:
    return json.loads((Path(__file__).parent / "dataset.json").read_text(encoding="utf-8"))


def test_dataset_contains_buggy_and_clean_cases() -> None:
    dataset = load_dataset()
    buggy = [case for case in dataset if case["bug"] is not None]
    clean = [case for case in dataset if case["bug"] is None]
    assert len(dataset) == 27
    assert len(buggy) == 18
    assert len(clean) == 9
    assert sum(case.get("group") == "context" for case in dataset) == 6
    assert len({case["id"] for case in dataset}) == len(dataset)


@pytest.mark.parametrize("case", load_dataset(), ids=lambda case: case["id"])
def test_dataset_case_is_consistent(case: dict) -> None:
    # Every added line of the diff must exist in the materialized file, and
    # the planted line must point into that file.
    added = [
        line[1:]
        for line in case["diff"].splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]
    content = "\n".join(case["repo_files"].values())
    for line in added:
        assert line in content
    if case["bug"] is not None:
        lines = case["repo_files"][case["bug"]["file"]].splitlines()
        assert 1 <= case["bug"]["line"] <= len(lines)
        assert case["bug"]["signals"]


def test_combine_runs_reports_mean_spread_and_per_case_stability() -> None:
    def run(diagnosed: int, rate: float) -> dict:
        summary = {
            "location_detection_rate": 1.0,
            "diagnosis_rate": rate,
            "category_rate": rate,
            "false_positives_per_pr": 0.0,
            "llm_requests_per_pr": 2.0,
            "runtime_s_per_pr": 10.0,
        }
        case = {
            "id": "a",
            "group": "context",
            "buggy": True,
            "location_detected": 1,
            "reason_correct": diagnosed,
            "false_positives": 0,
            "error": None,
        }
        return {"summary": summary, "cases": [case]}

    report = combine_runs([run(1, 1.0), run(0, 0.0), run(1, 1.0)])

    assert report["summary"]["diagnosis_rate"] == approx(2 / 3, abs=0.0001)
    assert report["summary"]["spread"]["diagnosis_rate"] == {"min": 0.0, "max": 1.0}
    assert report["summary"]["repeats"] == 3
    assert report["per_case"] == [
        {
            "id": "a",
            "group": "context",
            "buggy": True,
            "located": 3,
            "diagnosed": 2,
            "false_positives": 0,
            "errors": 0,
            "runs": 3,
        }
    ]
    context = report["summary"]["by_group"]["context"]
    assert context["diagnosis_rate"] == approx(2 / 3, abs=0.0001)
    assert context["bugs"] == 1


def test_syntax_error_case_materializes_invalid_python() -> None:
    dataset = load_dataset()
    case = next(case for case in dataset if case["id"] == "empty-if-suite")
    repo = materialize_repo(case["repo_files"])
    try:
        source = (Path(repo.name) / "step_loop.py").read_text()
        with pytest.raises(IndentationError):
            compile(source, "step_loop.py", "exec")
    finally:
        repo.cleanup()


def test_materialized_repo_contains_expected_file() -> None:
    repo = materialize_repo({"src/app.py": "print('ok')\n"})
    try:
        assert (Path(repo.name) / "src" / "app.py").read_text() == "print('ok')\n"
    finally:
        repo.cleanup()


def api_error(status: int) -> ReviewError:
    request = httpx2.Request("POST", "http://test")
    cause = openai.APIStatusError(
        f"Error code: {status}", response=httpx2.Response(status, request=request), body=None
    )
    error = ReviewError(f"LLM API call failed: {cause}")
    error.__cause__ = cause
    return error


def flaky(*outcomes):
    """A review function that raises or returns the given outcomes in turn."""
    remaining = list(outcomes)

    def run():
        outcome = remaining.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return run


def test_rate_limited_review_is_retried_after_waiting() -> None:
    waits: list[float] = []
    result = review_with_retries(
        flaky(api_error(429), api_error(503), "review"), (15, 30, 60), waits.append
    )

    assert result == "review"
    assert waits == [15, 30]


def test_retries_stop_after_the_last_wait() -> None:
    waits: list[float] = []
    with pytest.raises(ReviewError, match="429"):
        review_with_retries(flaky(*[api_error(429)] * 3), (15, 30), waits.append)
    assert waits == [15, 30]


def test_unusable_answer_is_not_retried() -> None:
    waits: list[float] = []
    with pytest.raises(ReviewError):
        review_with_retries(flaky(ReviewError("no valid review"), "review"), (15,), waits.append)
    assert waits == []


def test_failed_reviews_are_left_out_of_the_rates() -> None:
    def row(diagnosed: int, error: str | None = None) -> dict:
        return {
            "location_detected": diagnosed,
            "reason_correct": diagnosed,
            "expected": 1,
            "false_positives": 0,
            "incorrect_reasons": 0,
            "requests": 1,
            "duration_s": 1.0,
            "buggy": True,
            "error": error,
        }

    summary = aggregate([row(1), row(0), row(0, error="Error code: 429")])

    assert summary["diagnosis_rate"] == 0.5  # 1 of 2 completed, not 1 of 3
    assert summary["errors"] == 1
    assert summary["completed"] == 2
    assert summary["cases"] == 3
    assert summary["llm_requests"] == 3  # failed attempts still cost requests


# ----------------------------------------------------- security dataset

SECURITY_DATASET = Path(__file__).parent / "security_dataset.json"


def load_security_dataset() -> list[dict]:
    return json.loads(SECURITY_DATASET.read_text(encoding="utf-8"))


def test_security_dataset_has_bugs_and_look_alikes() -> None:
    dataset = load_security_dataset()
    assert len(dataset) == 10
    assert sum(case["bug"] is not None for case in dataset) == 6
    assert {case["group"] for case in dataset} == {"security"}
    assert len({case["id"] for case in dataset}) == len(dataset)
    assert {case["bug"]["category"] for case in dataset if case["bug"]} == {"risk"}


@pytest.mark.parametrize("case", load_security_dataset(), ids=lambda case: case["id"])
def test_security_case_is_consistent(case: dict) -> None:
    test_dataset_case_is_consistent(case)


@pytest.mark.parametrize("case", load_security_dataset(), ids=lambda case: case["id"])
def test_bandit_hints_of_each_security_case(case: dict) -> None:
    """What the model gets from bandit is fixed, so a result can be explained.

    Every planted bug gets one hint on its line. Three clean cases get a
    false alarm (a weak hash used as a cache key or ETag, binding to all
    interfaces inside a container); the fixed shell command is only low
    severity and gets none.
    """
    repo = materialize_repo(case["repo_files"])
    try:
        toolbox = Toolbox(Path(repo.name))
        hints = toolbox.security_hints(
            _changed_python_files(case["diff"]), _added_lines(case["diff"])
        )
    finally:
        repo.cleanup()
    lines = [hint.line for hint in hints]
    if case["bug"] is not None:
        assert lines == [case["bug"]["line"]]
    elif case["id"] == "sec-clean-shell-constant":
        assert lines == []
    else:
        assert len(lines) == 1


@pytest.mark.parametrize("security_scan", [True, False])
def test_security_scan_option_reaches_the_agent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, security_scan: bool
) -> None:
    configs = []

    def fake_review(diff, repo, backend, config, client=None):
        configs.append(config)
        return ReviewResult(
            review=Review(summary="ok", findings=[]), model="m", steps=1, duration_s=0
        )

    monkeypatch.setattr(evaluate, "review", fake_review)
    backend = SimpleNamespace(name="fake", model_name="m", get_client=lambda: None)
    monkeypatch.setattr(evaluate, "replace", lambda backend, **changes: backend)
    report = evaluate.evaluate_dataset(
        load_security_dataset()[:1], backend, True, tmp_path, security_scan=security_scan
    )
    assert configs[0].security_scan is security_scan
    assert report["summary"]["security_scan"] is security_scan
