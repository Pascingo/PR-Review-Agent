"""Data models shared by the agent, the GitHub integration and the evaluation.

These models are the contract between team members:

- the agent produces a `ReviewResult`,
- the GitHub integration turns it into PR comments,
- the evaluation compares its findings with the planted bugs.

Verified findings
-----------------
The agent can prove a suspected bug by writing a small test and running it.
If the test fails, the bug is demonstrated, not just suspected.

Who sets what matters here:
- The LLM only *refers* to a test it ran, via `Finding.check_id`.
- The agent sets `verified` and `evidence` itself, from its own record of the
  tests that really ran and really failed. Values for these two fields in the
  model's answer are ignored. Otherwise the model could simply claim that a
  finding is verified, which is exactly what verification should rule out.
"""

from enum import StrEnum

from pydantic import BaseModel, Field


class Category(StrEnum):
    """What kind of problem a finding describes."""

    BUG = "bug"  # code that is likely wrong or broken
    RISK = "risk"  # code that may break or is insecure
    STYLE = "style"  # readability, naming, conventions, etc.


class Severity(StrEnum):
    """How urgent a finding is."""

    LOW = "low"  # nice to fix, but harmless if merged as is
    MEDIUM = "medium"  # should be fixed before merging
    HIGH = "high"  # must be fixed: breaks behaviour or creates a security hole


class Evidence(BaseModel):
    """A test that demonstrates a bug: the code and its failing output."""

    test_code: str = Field(description="The pytest test the agent wrote.")
    output: str = Field(description="pytest output showing the failure.")


class Finding(BaseModel):
    """One issue the agent found in the pull request."""

    file: str = Field(description="Path of the file, relative to the repository root.")
    # `int | None` is required: the model may send "line": null when it cannot
    # tell the exact line, and the prompt explicitly allows that.
    line: int | None = Field(
        default=None, ge=1, description="Line number in the new file, if known. None if unknown."
    )
    category: Category
    severity: Severity
    message: str = Field(min_length=1, description="Short explanation for the author.")
    confidence: float = Field(ge=0.0, le=1.0, description="How confident the model is (0 to 1).")

    # Set by the model: which test run (if any) backs this finding.
    check_id: str | None = Field(
        default=None, description="ID of the verification test run, e.g. 'check_1'."
    )
    # Set by the agent only (see module docstring), never trusted from the model.
    verified: bool = Field(default=False, description="True if a failing test demonstrates it.")
    evidence: Evidence | None = Field(default=None, description="The failing test, if verified.")


class Review(BaseModel):
    """What the LLM must return: a summary and a list of findings."""

    summary: str = Field(min_length=1)
    findings: list[Finding] = Field(default_factory=list)


class ReviewResult(BaseModel):
    """The review plus information about how it was produced."""

    review: Review
    model: str = Field(description="Name of the LLM that produced the review.")
    steps: int = Field(ge=0, description="Number of agent loop iterations.")
    duration_s: float = Field(ge=0.0, description="Total runtime in seconds.")
    sandbox: str | None = Field(
        default=None,
        description="Where the tools' commands ran, e.g. 'docker (image)'; None = on the host.",
    )
    security_hints: int = Field(
        default=0, ge=0, description="Number of bandit hints given to the model."
    )

    def count(self, category: Category) -> int:
        """Number of findings in the given category."""
        return sum(1 for f in self.review.findings if f.category == category)

    def verified_findings(self) -> list[Finding]:
        """Findings demonstrated by a failing test."""
        return [f for f in self.review.findings if f.verified]
