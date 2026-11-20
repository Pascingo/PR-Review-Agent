"""
Data models shared by the agent, the Github integration and the evaluation.

These models are the contract between team members:

- the agent produces a 'ReviewResult',
- the github integration turns it into a PR comment,
- the evaluation compares its findings with the planted bugs.
"""

from enum import StrEnum
from pydantic import BaseModel, Field

class Category(StrEnum):
    """ What kind of problem a finding describes."""
    BUG = "bug" # code that is likely wrong or broken
    RISK = "risk" # code that may break or is insecure
    STYLE = "style" # readability, naming, conventions, etc.


class Severity(StrEnum):
    """ How urgent a finding is."""
    LOW = "low"  # minor issue, cosmetic, or stylistic
    MEDIUM = "medium"  # code that may break or is insecure
    HIGH = "high"  # code that is likely wrong or broken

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

class Review(BaseModel):
   """ What the LLM must return: a summary and a list of findings."""

   summary: str = Field(min_length=1)
   findings: list[Finding] = Field(default_factory=list)

class ReviewResult(BaseModel):
    """The review plus information about how it was produced."""

    review: Review
    model: str = Field(description="Name of the LLM that produced the review.")
    steps: int = Field(ge=0, description="Number of agent loop iterations.")
    duration_s: float = Field(ge=0.0, description="Total runtime in seconds.")

    def count(self, category: Category) -> int:
        """Number of findings in the given category."""
        return sum(1 for f in self.review.findings if f.category == category)