"""Tests for turning a review into GitHub comments (no GitHub, no LLM)."""

import pytest

from pr_reviewer.backend.models import Evidence, Finding, Review, ReviewResult
from pr_reviewer.github.comments import build_review, commentable_lines

AGENT = "pr_reviewer/backend/agent.py"

# The diff of PR #8 (planted bug: "return step" was removed).
PR8_DIFF = "\n".join(
    [
        f"diff --git a/{AGENT} b/{AGENT}",
        "index 9ca24da..53a657d 100644",
        f"--- a/{AGENT}",
        f"+++ b/{AGENT}",
        "@@ -137,7 +137,7 @@ def tool_loop(self, max_steps: int) -> int:",
        "         for step in range(1, max_steps + 1):",
        "             message = self.chat()",
        "             if not message.tool_calls:",
        "-                return step  # text answer: the model is done",
        "+                ",
        "             for call in message.tool_calls:",
        "                 self.run_tool(call)",
        " ",
        "@@ -275,4 +275,4 @@ def main() -> None:",
        " ",
        " ",
        ' if __name__ == "__main__":',
        "-    main()",
        "\\ No newline at end of file",
        "+    main()",
        "",
    ]
)


def finding(**changes) -> Finding:
    values = {
        "file": AGENT,
        "line": 140,
        "category": "bug",
        "severity": "high",
        "message": "The removal of 'return step' creates an infinite loop.",
        "confidence": 1.0,
    }
    return Finding(**(values | changes))


def result(*findings: Finding) -> ReviewResult:
    review = Review(summary="The pull request introduces a bug.", findings=list(findings))
    return ReviewResult(review=review, model="gemma-4-31b-it", steps=1, duration_s=73.93)


def test_lines_of_pr8():
    assert commentable_lines(PR8_DIFF) == {AGENT: {*range(137, 144), *range(275, 279)}}


def test_windows_line_endings_give_the_same_lines():
    assert commentable_lines(PR8_DIFF.replace("\n", "\r\n")) == commentable_lines(PR8_DIFF)


def test_several_files_and_deleted_file():
    diff = (
        "--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n x\n+y\n"
        "--- a/gone.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-x\n-y\n"
        "--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,2 @@\n+x\n+y\n"
    )
    assert commentable_lines(diff) == {"a.py": {1, 2}, "new.py": {1, 2}}


def test_code_that_looks_like_a_header():
    diff = "--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n--- old\n+++ new\n x\n"
    assert commentable_lines(diff) == {"a.py": {1, 2}}


def test_pr8_finding_becomes_inline_comment():
    draft = build_review(result(finding()), PR8_DIFF)
    assert [(c.path, c.line) for c in draft.comments] == [(AGENT, 140)]
    assert "infinite loop" in draft.comments[0].body
    assert "not verified" in draft.comments[0].body
    assert "infinite loop" not in draft.summary


@pytest.mark.parametrize("path", [f"./{AGENT}", AGENT.replace("/", "\\")])
def test_path_variants_are_matched(path):
    assert build_review(result(finding(file=path)), PR8_DIFF).comments[0].path == AGENT


@pytest.mark.parametrize("changes", [{"line": 10}, {"line": None}, {"file": "other.py"}])
def test_findings_outside_the_diff_go_into_the_summary(changes):
    draft = build_review(result(finding(**changes)), PR8_DIFF)
    assert draft.comments == []
    assert "infinite loop" in draft.summary


def test_summary_reports_model_and_steps():
    summary = build_review(result(), PR8_DIFF).summary
    assert "No problems found." in summary
    assert "gemma-4-31b-it" in summary and "Steps used: 1" in summary


def test_model_text_cannot_mention_people():
    draft = build_review(result(finding(message="ask @someone")), PR8_DIFF)
    assert "@someone" not in draft.comments[0].body


def test_evidence_with_backticks_stays_in_its_block():
    evidence = Evidence(test_code="x = '```'", output="1 failed")
    draft = build_review(result(finding(verified=True, evidence=evidence)), PR8_DIFF)
    assert "````python\nx = '```'\n````" in draft.comments[0].body
