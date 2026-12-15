"""Tests for scripts/review_pr.py (no GitHub, no LLM, nothing is posted)."""

import httpx2
import openai
import pytest

from pr_reviewer.backend.agent import ReviewError
from pr_reviewer.backend.llm_backend import LLMBackend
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
    monkeypatch.setattr(review_pr, "backend_from_env", lambda: LLMBackend("test", "url", "m"))
    monkeypatch.setattr(review_pr, "review", lambda *args: result)
    monkeypatch.setattr(review_pr, "post_review", fake_post)
    monkeypatch.setattr(review_pr, "notify_review", lambda *args: None)
    monkeypatch.setattr(review_pr, "notify_failure", lambda pr, reason: None)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return calls


@pytest.fixture
def failures(monkeypatch):
    """Record the Telegram failure messages instead of sending them."""
    reasons = []
    monkeypatch.setattr(
        review_pr, "notify_failure", lambda pr, reason: reasons.append((pr, reason))
    )
    return reasons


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
    with pytest.raises(SystemExit, match="Posting on GitHub failed: GitHub is down"):
        review_pr.main(["8", "--post"])
    output = capsys.readouterr().out
    assert "Looks fine." in output and "Review posted" not in output


async def github_down(*args):
    raise RuntimeError("GitHub is down")


def test_failed_posting_is_reported_on_telegram(posted, failures, monkeypatch):
    monkeypatch.setattr(review_pr, "post_review", github_down)
    with pytest.raises(SystemExit):
        review_pr.main(["8", "--post"])
    assert failures == [(8, "posting on GitHub failed")]


def test_failed_review_is_reported_on_telegram(posted, failures, monkeypatch):
    fail_first(monkeypatch, ReviewError("invalid JSON"))
    with pytest.raises(SystemExit, match="Review failed: invalid JSON"):
        review_pr.main(["8", "--post"])
    assert failures == [(8, "review failed")]


def test_no_telegram_message_without_post(posted, failures, monkeypatch):
    fail_first(monkeypatch, ReviewError("invalid JSON"))
    with pytest.raises(SystemExit):
        review_pr.main(["8"])
    assert failures == []


def test_failure_is_annotated_in_github_actions(posted, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(review_pr, "post_review", github_down)
    with pytest.raises(SystemExit):
        review_pr.main(["8", "--post"])
    output = capsys.readouterr().out
    assert "::error title=AI review not posted::Posting on GitHub failed: GitHub is down" in output


def test_no_annotation_outside_github_actions(posted, monkeypatch, capsys):
    monkeypatch.setattr(review_pr, "post_review", github_down)
    with pytest.raises(SystemExit):
        review_pr.main(["8", "--post"])
    assert "::error" not in capsys.readouterr().out


def test_annotation_stays_on_one_line():
    assert review_pr.annotation_text("50% done" + chr(10) + "next") == "50%25 done%0Anext"


def test_wrapped_errors_show_the_real_cause():
    inner = RuntimeError("pull_request_review_write failed: Something went wrong")
    inner.add_note("Could not delete the pending review: timeout")
    group = ExceptionGroup("unhandled errors in a TaskGroup", [inner])
    assert review_pr.describe(group) == (
        "pull_request_review_write failed: Something went wrong "
        "Could not delete the pending review: timeout"
    )


def llm_error(status: int, body=None) -> ReviewError:
    request = httpx2.Request("POST", "http://test")
    cause = openai.APIStatusError(
        f"Error code: {status}", response=httpx2.Response(status, request=request), body=body
    )
    error = ReviewError(f"LLM API call failed: {cause}")
    error.__cause__ = cause
    return error


@pytest.fixture
def waits(monkeypatch):
    """Replace time.sleep; return the list of waits in seconds."""
    seconds = []
    monkeypatch.setattr(review_pr.time, "sleep", seconds.append)
    return seconds


def fail_first(monkeypatch, *errors):
    """Let review() raise these errors, then succeed; return the backends it got."""
    remaining, backends, succeed = list(errors), [], review_pr.review

    def fake_review(diff, repo, backend, config):
        backends.append(backend)
        if remaining:
            raise remaining.pop(0)
        return succeed(diff, repo, backend, config)

    monkeypatch.setattr(review_pr, "review", fake_review)
    return backends


def test_busy_llm_is_tried_again_and_posted_once(posted, waits, monkeypatch):
    backends = fail_first(monkeypatch, llm_error(503), llm_error(429))
    review_pr.main(["8", "--post"])
    assert waits == [60, 120]
    assert len(posted) == 1
    assert all(b.max_retries == 1 for b in backends)


def test_gives_up_after_the_last_wait(posted, waits, monkeypatch):
    backends = fail_first(monkeypatch, *[llm_error(503)] * 4)
    with pytest.raises(SystemExit, match="503"):
        review_pr.main(["8", "--post"])
    assert waits == [60, 120, 240]
    assert len(backends) == 4 and posted == []


def test_connection_problem_is_tried_again(posted, waits, monkeypatch):
    error = ReviewError("no connection")
    error.__cause__ = openai.APIConnectionError(request=httpx2.Request("POST", "http://test"))
    fail_first(monkeypatch, error)
    review_pr.main(["8"])
    assert waits == [60]


@pytest.mark.parametrize("error", [llm_error(401), ReviewError("invalid JSON")])
def test_other_errors_are_not_tried_again(posted, waits, monkeypatch, error):
    fail_first(monkeypatch, error)
    with pytest.raises(SystemExit):
        review_pr.main(["8"])
    assert waits == []


def test_failed_posting_is_not_tried_again(posted, waits, monkeypatch):
    calls = []

    async def fail(*args):
        calls.append(args)
        raise RuntimeError("GitHub is down")

    monkeypatch.setattr(review_pr, "post_review", fail)
    with pytest.raises(SystemExit):
        review_pr.main(["8", "--post"])
    assert len(calls) == 1 and waits == []


@pytest.mark.parametrize(
    "body",
    [
        [{"error": {"message": "Quota reached"}}],
        {"error": {"message": "Quota reached"}},
        {"message": "Quota reached"},
        "Quota reached",
    ],
)
def test_error_shows_the_providers_message(body):
    assert "Quota reached" in review_pr.error_details(llm_error(429, body))


@pytest.mark.parametrize("body", [None, [], {}, "", [{"error": {}}]])
def test_error_without_details(body):
    assert review_pr.error_details(llm_error(503, body)).endswith("Error code: 503")


def test_telegram_message_links_to_the_pr(posted, monkeypatch):
    sent = []
    monkeypatch.setattr(review_pr, "notify_review", lambda *args: sent.append(args))
    review_pr.main(["8", "--post"])
    assert sent[0][2] == "https://github.com/HSLU-DLM03-DevOps-LLMs/DLM03-H26-Project-1/pull/8"
