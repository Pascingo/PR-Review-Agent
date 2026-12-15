"""Tests for posting a review, using a fake GitHub (nothing is posted)."""

import asyncio
from types import SimpleNamespace

import pytest

from pr_reviewer.github.comments import InlineComment, ReviewDraft
from pr_reviewer.github.mcp_client import _server, submit_review

TARGET = {"owner": "o", "repo": "r", "pullNumber": 8}
DRAFT = ReviewDraft(
    summary="Summary",
    comments=[
        InlineComment(path="a.py", line=1, body="first"),
        InlineComment(path="b.py", line=2, body="second"),
    ],
)


class FakeGitHub:
    """Records every call; fails on the named steps."""

    def __init__(self, *fail_on: str, text: str = "text") -> None:
        self.fail_on = fail_on
        self.text = text
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, tool: str, arguments: dict):
        self.calls.append((tool, arguments))
        failed = self.steps()[-1] in self.fail_on
        return SimpleNamespace(content=[SimpleNamespace(text=self.text)], is_error=failed)

    def steps(self) -> list[str]:
        return [arguments.get("method", "comment") for _, arguments in self.calls]


def post(github: FakeGitHub, draft: ReviewDraft = DRAFT) -> None:
    asyncio.run(submit_review(github, "o", "r", 8, draft))


def test_pending_then_comments_then_submit():
    github = FakeGitHub()
    post(github)
    assert github.steps() == ["create", "comment", "comment", "submit_pending"]


def test_arguments_sent_to_github():
    github = FakeGitHub()
    post(github)
    review_tool = "pull_request_review_write"
    # No "event" here, otherwise GitHub would submit the review immediately.
    assert github.calls[0] == (review_tool, {"method": "create", **TARGET})
    assert github.calls[1] == (
        "add_comment_to_pending_review",
        {
            **TARGET,
            "path": "a.py",
            "line": 1,
            "side": "RIGHT",
            "subjectType": "LINE",
            "body": "first",
        },
    )
    assert github.calls[-1] == (
        review_tool,
        {"method": "submit_pending", "event": "COMMENT", "body": "Summary", **TARGET},
    )


def test_review_without_inline_comments():
    github = FakeGitHub()
    post(github, ReviewDraft(summary="No problems found."))
    assert github.steps() == ["create", "submit_pending"]


@pytest.mark.parametrize("step", ["comment", "submit_pending"])
def test_failure_removes_the_pending_review(step):
    github = FakeGitHub(step)
    with pytest.raises(RuntimeError):
        post(github)
    assert github.steps()[-2:] == [step, "delete_pending"]


def test_failed_create_does_not_delete_someone_elses_draft():
    github = FakeGitHub("create")
    with pytest.raises(RuntimeError):
        post(github)
    assert github.steps() == ["create"]


def test_failed_cleanup_keeps_the_original_error():
    github = FakeGitHub("comment", "delete_pending")
    with pytest.raises(RuntimeError, match="add_comment_to_pending_review"):
        post(github)


def test_fetching_is_read_only_by_default():
    assert "GITHUB_READ_ONLY=1" in _server().args
    assert "GITHUB_READ_ONLY=0" in _server(read_only=False).args


def test_login_request_instead_of_token_is_an_error():
    # What GitHub's MCP server answers when GITHUB_PERSONAL_ACCESS_TOKEN is missing.
    github = FakeGitHub(text="Visit https://github.com/login/device and enter the code 1234-ABCD")
    with pytest.raises(RuntimeError, match="GITHUB_PERSONAL_ACCESS_TOKEN"):
        post(github)
    assert github.steps() == ["create"]
