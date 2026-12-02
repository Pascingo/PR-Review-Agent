"""Tests for scripts/review_pr.py (no GitHub, no LLM, nothing is posted)."""

import pytest

from pr_reviewer.backend.agent import ReviewError
from pr_reviewer.backend.models import Review, ReviewResult
from scripts import review_pr


@pytest.fixture
def posted(monkeypatch):
    """Replace GitHub and the LLM; return the list of posted reviews."""
    calls = []

    async def fake_fetch(owner, repo, pr):
        return "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"

    async def fake_post(owner, repo, pr, draft):
        calls.append((owner, repo, pr, draft))

    result = ReviewResult(review=Review(summary="Looks fine."), model="m", steps=2, duration_s=1)
    monkeypatch.setattr(review_pr, "load_dotenv", lambda: None)
    monkeypatch.setattr(review_pr, "utf8_mode", lambda: True)
    monkeypatch.setattr(review_pr, "fetch_diff", fake_fetch)
    monkeypatch.setattr(review_pr, "checkout_pr", lambda pr, target: None)
    monkeypatch.setattr(review_pr, "backend_from_env", lambda: None)
    monkeypatch.setattr(review_pr, "review", lambda *args: result)
    monkeypatch.setattr(review_pr, "post_review", fake_post)
    return calls


def test_nothing_is_posted_by_default(posted, capsys):
    review_pr.main(["8"])
    output = capsys.readouterr().out
    assert posted == []
    assert "Looks fine." in output and "Nothing was posted" in output


def test_post_sends_exactly_what_was_shown(posted, capsys):
    review_pr.main(["8", "--post"])
    owner, repo, pr, draft = posted[0]
    assert len(posted) == 1
    assert (owner, repo, pr) == ("HSLU-DLM03-DevOps-LLMs", "DLM03-H26-Project-1", 8)
    assert draft.summary in capsys.readouterr().out


def test_failed_review_is_never_posted(posted, monkeypatch):
    def fail(*args):
        raise ReviewError("503")

    monkeypatch.setattr(review_pr, "review", fail)
    with pytest.raises(SystemExit, match="Review failed: 503"):
        review_pr.main(["8", "--post"])
    assert posted == []


def test_empty_diff_is_never_posted(posted, monkeypatch):
    async def empty(owner, repo, pr):
        return "\n"

    monkeypatch.setattr(review_pr, "fetch_diff", empty)
    with pytest.raises(SystemExit, match="no changes"):
        review_pr.main(["8", "--post"])
    assert posted == []


def test_review_is_shown_even_if_posting_fails(posted, monkeypatch, capsys):
    async def fail(*args):
        raise RuntimeError("GitHub is down")

    monkeypatch.setattr(review_pr, "post_review", fail)
    with pytest.raises(RuntimeError):
        review_pr.main(["8", "--post"])
    output = capsys.readouterr().out
    assert "Looks fine." in output and "Review posted" not in output
