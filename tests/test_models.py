"""Tests for the shared data models (pr_reviewer/backend/models.py).

These models are the contract between the agent, the GitHub integration and
the evaluation, so changes must stay backward compatible where possible.
"""

import pytest
from pydantic import ValidationError

from pr_reviewer.backend.models import (
    Category,
    Evidence,
    Finding,
    Review,
    ReviewResult,
    Severity,
)


def make_finding(**overrides: object) -> Finding:
    """A valid finding; pass keyword arguments to change single fields."""
    data: dict[str, object] = {
        "file": "calc.py",
        "line": 2,
        "category": "bug",
        "severity": "high",
        "message": "Returns a - b instead of a + b.",
        "confidence": 0.9,
    }
    return Finding.model_validate({**data, **overrides})


def test_finding_without_verification_fields_is_valid() -> None:
    # Answers in the old format (prompt version 1) must still be accepted.
    finding = make_finding()

    assert finding.check_id is None
    assert finding.verified is False
    assert finding.evidence is None


def test_finding_accepts_check_id_from_model() -> None:
    assert make_finding(check_id="check_1").check_id == "check_1"


def test_evidence_is_stored_on_finding() -> None:
    evidence = Evidence(test_code="def test_add():\n    assert add(1, 1) == 2", output="1 failed")
    finding = make_finding(verified=True, evidence=evidence)

    assert finding.evidence is not None
    assert "1 failed" in finding.evidence.output


@pytest.mark.parametrize(
    ("field", "value"),
    [("category", "typo"), ("severity", "urgent"), ("confidence", 1.5), ("line", 0)],
)
def test_invalid_values_are_rejected(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        make_finding(**{field: value})


def test_review_result_counts_and_filters() -> None:
    findings = [
        make_finding(verified=True),
        make_finding(),
        make_finding(category="risk", severity="medium"),
    ]
    result = ReviewResult(
        review=Review(summary="Two bugs, one risk.", findings=findings),
        model="fake-model",
        steps=4,
        duration_s=2.5,
    )

    assert result.count(Category.BUG) == 2
    assert result.count(Category.RISK) == 1
    assert len(result.verified_findings()) == 1
    assert result.review.findings[2].severity == Severity.MEDIUM
