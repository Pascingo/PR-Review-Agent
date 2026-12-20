"""Turn a ReviewResult into the texts for a GitHub review.

GitHub only accepts inline comments on lines that are part of the diff.
Findings on such lines become inline comments; all others go into the summary,
so no finding is lost. This module does not talk to GitHub.
"""

import re

from pydantic import BaseModel, Field

from pr_reviewer.backend.models import Finding, ReviewResult

HUNK_HEADER = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class InlineComment(BaseModel):
    """One comment on a line of the new version of a file."""

    path: str
    line: int
    body: str


class ReviewDraft(BaseModel):
    """Everything needed to post one review."""

    summary: str
    comments: list[InlineComment] = Field(default_factory=list)


def commentable_lines(diff: str) -> dict[str, set[int]]:
    """Return, per file, the new-file line numbers shown in the diff.

    These are added and unchanged context lines. Removed lines do not exist in
    the new file. Hunk lengths are counted, so code that merely looks like a
    diff header ("+++ x") is not mistaken for one.
    """
    lines: dict[str, set[int]] = {}
    path: str | None = None
    old_left = new_left = new_line = 0

    # Not splitlines(): that also splits on characters such as form feeds,
    # which can occur inside a line of code and would shift the numbering.
    for raw in diff.split("\n"):
        text = raw.removesuffix("\r")
        if old_left > 0 or new_left > 0:
            if text.startswith("\\"):  # "\ No newline at end of file"
                continue
            if text.startswith("-"):
                old_left -= 1
                continue
            if path is not None:
                lines[path].add(new_line)
            new_line += 1
            new_left -= 1
            if not text.startswith("+"):
                old_left -= 1
        elif text.startswith("+++ "):
            name = text[4:].split("\t")[0].strip('"')
            path = None if name == "/dev/null" else name.removeprefix("b/")
            if path is not None:
                lines.setdefault(path, set())
        elif match := HUNK_HEADER.match(text):
            old_left = int(match[1] or 1)
            new_line = int(match[2])
            new_left = int(match[3] or 1)
    return lines


def build_review(result: ReviewResult, diff: str) -> ReviewDraft:
    """Split the findings into inline comments and a summary."""
    lines = commentable_lines(diff)
    inline: list[InlineComment] = []
    rest: list[Finding] = []
    for finding in result.review.findings:
        path = _normalise(finding.file)
        if finding.line is not None and finding.line in lines.get(path, set()):
            inline.append(InlineComment(path=path, line=finding.line, body=_format(finding)))
        else:
            rest.append(finding)

    total = len(result.review.findings)
    parts = ["## AI review", _safe(result.review.summary)]
    parts.append(f"**Findings:** {total} ({len(inline)} inline)" if total else "No problems found.")
    if rest:
        parts.append("### Findings outside the changed lines")
        parts.extend(f"**{_location(f)}**\n\n{_format(f)}" for f in rest)
    tools = "Docker sandbox" if result.sandbox else "on the host"
    parts.append(
        f"---\nModel: {result.model} | Steps used: {result.steps} | "
        f"Duration: {result.duration_s} s | Tools ran: {tools}\n\n"
        "Written by an AI and may be wrong. A person decides whether to merge."
    )
    return ReviewDraft(summary="\n\n".join(parts), comments=inline)


def _normalise(path: str) -> str:
    """Models sometimes write './app.py' or use Windows backslashes."""
    return path.replace("\\", "/").removeprefix("./")


def _location(finding: Finding) -> str:
    path = _safe(_normalise(finding.file))
    return f"{path}, line {finding.line}" if finding.line is not None else path


def _format(finding: Finding) -> str:
    status = "verified by a failing test" if finding.verified else "not verified"
    text = (
        f"**{finding.category.value.upper()}, {finding.severity.value} severity** "
        f"(confidence {finding.confidence:.0%}, {status})\n\n{_safe(finding.message)}"
    )
    if finding.verified and finding.evidence:
        text += (
            f"\n\nTest:\n\n{_code_block(finding.evidence.test_code, 'python')}"
            f"\n\nOutput:\n\n{_code_block(finding.evidence.output)}"
        )
    return text


def _safe(text: str) -> str:
    """Stop model text from notifying people ('@name') on GitHub."""
    return text.replace("@", "@\u200b")


def _code_block(text: str, language: str = "") -> str:
    """Use a fence that is longer than any run of backticks in the text."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text}\n{fence}"
