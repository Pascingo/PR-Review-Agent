"""Tests for Task D's evaluation logic."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pytest import approx

from evaluation.evaluate import _CountingClient, aggregate, finding_matches, materialize_repo
from pr_reviewer.backend.models import Category, Finding, Severity


def finding(file: str, line: int | None, message: str) -> Finding:
    return Finding(
        file=file,
        line=line,
        category=Category.BUG,
        severity=Severity.HIGH,
        message=message,
        confidence=0.9,
    )


def test_finding_matches_by_nearby_line() -> None:
    planted = {"file": "calc.py", "line": 3, "signals": ["zero", "division"]}
    assert finding_matches(finding("calc.py", 4, "Could divide by zero"), planted)


def test_finding_matches_by_message_signal_when_line_unknown() -> None:
    planted = {"file": "database.py", "line": 2, "signals": ["sql", "injection"]}
    assert finding_matches(finding("database.py", None, "Possible SQL injection"), planted)


def test_finding_in_wrong_file_does_not_match() -> None:
    planted = {"file": "calc.py", "line": 3, "signals": ["zero", "division"]}
    assert not finding_matches(finding("other.py", 3, "Division by zero"), planted)


def test_aggregate_calculates_detection_and_noise() -> None:
    rows = [
        {"detected": 1, "expected": 1, "false_positives": 1, "requests": 2, "duration_s": 3.0, "buggy": True},
        {"detected": 0, "expected": 1, "false_positives": 0, "requests": 1, "duration_s": 1.0, "buggy": True},
        {"detected": 0, "expected": 0, "false_positives": 2, "requests": 1, "duration_s": 2.0, "buggy": False},
    ]
    summary = aggregate(rows)
    assert summary["detection_rate"] == 0.5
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


def test_dataset_contains_buggy_and_clean_cases() -> None:
    dataset = json.loads((Path(__file__).parent / "dataset.json").read_text())
    buggy = [case for case in dataset if case["bug"] is not None]
    clean = [case for case in dataset if case["bug"] is None]
    assert len(dataset) == 15
    assert len(buggy) == 12
    assert len(clean) == 3


def test_materialized_repo_contains_expected_file() -> None:
    repo = materialize_repo({"src/app.py": "print('ok')\n"})
    try:
        assert (Path(repo.name) / "src" / "app.py").read_text() == "print('ok')\n"
    finally:
        repo.cleanup()
